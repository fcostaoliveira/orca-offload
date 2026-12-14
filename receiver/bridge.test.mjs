import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { createHash } from 'node:crypto'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { acquireAdmission, createReceiver, cleanEnvironment, validateCall, write, sourceDigest, processIdentity, READY_UPLOAD, MAX_UPLOAD, MAX_RESULT, BLOCK } from './bridge.mjs'
import { runJob, trustedHelper } from './runner.mjs'

const id = n => n.toString(16).padStart(32, '0')
const hash = data => createHash('sha256').update(data).digest('hex')
function fixture(t, options = {}) {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'offload-receiver-'))
  t.after(() => fs.rmSync(home, { recursive: true, force: true }))
  const launches = []
  const launch = (...args) => { launches.push(args); return { on() {}, unref() {} } }
  const settings = { home, maxResult: 1024, launch, ...options }
  const rpc = createReceiver(settings)
  const request = (op, n, extra = {}) => rpc({ protocol: 1, op, id: id(n), ...extra })
  const root = path.join(home, '.orca-offload/paired')
  const job = n => path.join(root, 'jobs', id(n))
  const upload = (n, data = 'harmless fixture') => {
    request('begin', n, { size: Buffer.byteLength(data), sha256: hash(data) })
    if (data) request('chunk', n, { offset: 0, hex: Buffer.from(data).toString('hex') })
    request('seal', n)
    return id(n)
  }
  const done = (n, stdout = 'fixture') => write(path.join(job(n), 'result.json'), { ok: true, stdout })
  return { home, root, job, upload, done, request, launches, settings }
}

test('environment has an exact explicit key set and keeps destination installations', () => {
  const allowed = { HOME: '/trusted/home', PATH: '/trusted/custom/bin:/usr/bin', USER: 'fixture', LOGNAME: 'fixture',
    TMPDIR: '/trusted/tmp', LANG: 'C', LC_ALL: 'C', LC_CTYPE: 'C', TZ: 'UTC', XDG_CONFIG_HOME: '/trusted/config',
    XDG_DATA_HOME: '/trusted/data', XDG_RUNTIME_DIR: '/trusted/runtime', SSH_AUTH_SOCK: '/trusted/socket',
    CODEX_HOME: '/trusted/codex', CLAUDE_CONFIG_DIR: '/trusted/claude',
    ORCA_CLI_COMMAND: '/trusted/nonstandard/orca', ORCA_USER_DATA_PATH: '/trusted/profile' }
  const excluded = Object.fromEntries(['ORCA_ENVIRONMENT', 'ORCA_ENVIRONMENT_ID', 'ORCA_PAIRING_CODE', 'ORCA_REMOTE_PAIRING',
    'ORCA_AGENT_SESSION_ID', 'ORCA_AGENT_LAUNCH_TOKEN', 'ORCA_TERMINAL_HANDLE', 'ORCA_OFFLOAD_RPC_TIMEOUT_SECONDS',
    'ORCA_UNKNOWN', 'NODE_OPTIONS', 'NODE_PATH', 'NODE_REPL_EXTERNAL_MODULE', 'ORCA_NODE_OPTIONS',
    'LD_PRELOAD', 'LD_LIBRARY_PATH', 'DYLD_INSERT_LIBRARIES', 'DYLD_LIBRARY_PATH', 'GIT_DIR',
    'GIT_CONFIG_COUNT', 'GIT_CONFIG_GLOBAL', 'GIT_SSH_COMMAND', 'SSH_ASKPASS', 'BASH_ENV', 'ENV',
    'PYTHONPATH', 'ELECTRON_RUN_AS_NODE'].map(key => [key, 'fixture']))
  assert.deepEqual(cleanEnvironment({ ...allowed, ...excluded, ORCA_BIN: '/ignored' }),
    { ...allowed, ORCA_BIN: allowed.ORCA_CLI_COMMAND })
  assert.deepEqual(cleanEnvironment({ ORCA_BIN: '/trusted/bin/orca' }), { ORCA_BIN: '/trusted/bin/orca' })
})

test('repository identifiers support real UUID and legacy opaque forms', () => {
  for (const repo of ['fixture', 'repo-123', 'abc.def_123', 'd4f78923-7e15-4393-b921-c06d6c143ee3'])
    validateCall(['_receive', id(1), repo, '/trusted/repo', hash('')], id(2))
  for (const repo of ['', '../repo', '-option', 'space name', 'a'.repeat(257)])
    assert.throws(() => validateCall(['_receive', id(1), repo, '/trusted/repo', hash('')], id(2)))
})

test('released receipts free active slots, discard output and survive retry', t => {
  const f = fixture(t, { jobLimit: 1 })
  const upload = f.upload(100)
  f.request('run', 1, { args: ['_probe'], upload })
  f.done(1, 'x'.repeat(1000))
  f.request('release', 1)
  assert.equal(fs.existsSync(f.job(1)), false)
  assert.equal(fs.existsSync(path.join(f.root, 'uploads', upload)), false)
  assert.throws(() => f.upload(100), /already released/)
  assert.ok(fs.statSync(path.join(f.root, 'receipts', id(1))).size < 256)
  f.request('release', 1)
  createReceiver(f.settings)({ protocol: 1, op: 'run', id: id(1), args: ['_probe'], upload })
  assert.deepEqual(f.request('poll', 1), { done: true, ok: true, released: true })
  assert.throws(() => f.request('run', 1, { args: ['--revision'] }), /collision/)
  for (let n = 2; n < 6; n++) {
    f.request('run', n, { args: ['--revision'] }); f.done(n); f.request('release', n)
  }
  assert.equal(f.launches.length, 5)
})

test('job limit rejection does not claim an upload and retry succeeds after release', t => {
  const f = fixture(t, { jobLimit: 1 })
  f.request('run', 1, { args: ['--revision'] })
  const upload = f.upload(100)
  assert.throws(() => f.request('run', 2, { args: ['_probe'], upload }), /job limit/)
  assert.equal(fs.existsSync(path.join(f.root, 'uploads', upload, 'job')), false)
  f.done(1); f.request('release', 1)
  f.request('run', 2, { args: ['_probe'], upload })
  assert.equal(f.launches.length, 2)
})

test('empty uploads consume entry quota and upload slots at small limits', t => {
  const f = fixture(t, { uploadLimit: 2, quota: 100000 })
  f.upload(100, ''); f.upload(101, '')
  assert.throws(() => f.upload(102, ''), /upload limit/)
  const limited = createReceiver({ ...f.settings, uploadLimit: 10, quota: 40000 })
  assert.throws(() => limited({ protocol: 1, op: 'begin', id: id(102), size: 0, sha256: hash('') }), /quota/)
})

test('runner launch failures are durable and never retried; RPC env is rejected', t => {
  let launches = 0
  const f = fixture(t, { env: { PATH: '/trusted/bin', NODE_OPTIONS: 'fixture' }, launch: (_exe, _args, options) => {
    launches++
    assert.deepEqual(options.env, { HOME: f.home, PATH: '/trusted/bin',
      ORCA_BIN: process.platform === 'linux' ? 'orca-ide' : 'orca', ELECTRON_RUN_AS_NODE: '1' })
    throw new Error('fixture startup failure')
  } })
  assert.throws(() => f.request('run', 1, { args: ['--revision'], env: { PATH: '/unapproved' } }), /Invalid run/)
  assert.equal(launches, 0)
  f.request('run', 1, { args: ['--revision'] })
  assert.match(f.request('poll', 1).error, /fixture startup failure/)
  f.request('run', 1, { args: ['--revision'] })
  assert.equal(launches, 1)
  assert.throws(() => f.request('release', 1), /failed job/)
})

test('quota reserves upload bytes, bounded output and accounts existing results and receipts', t => {
  const f = fixture(t, { quota: 200000, maxResult: 1024 })
  f.request('run', 1, { args: ['--revision'] })
  assert.throws(() => f.request('run', 2, { args: ['--revision'] }), /quota/)
  assert.throws(() => f.request('begin', 100, { size: 120000, sha256: hash('') }), /quota/)
  f.done(1, 'x'.repeat(40000))
  assert.throws(() => f.request('run', 2, { args: ['--revision'] }), /quota/)
  f.request('release', 1)
  f.request('run', 2, { args: ['--revision'] })
  f.done(2); f.request('release', 2)
  f.request('begin', 100, { size: 140000, sha256: hash('') })
  assert.throws(() => f.request('begin', 101, { size: 20000, sha256: hash('') }), /quota/)
  const receiptBytes = fs.statSync(path.join(f.root, 'receipts', id(1))).size
  assert.ok(receiptBytes > 0)
  assert.throws(() => createReceiver({ ...f.settings, quota: receiptBytes })({
    protocol: 1, op: 'run', id: id(3), args: ['--revision'] }), /quota/)
})

test('completed and pre-receipt released jobs charge their committed result, not a running reservation', t => {
  const f = fixture(t, { quota: 300000, maxResult: 1024 })
  // Receivers before release receipts kept each released job directory, and
  // their requests had no maxResult, so a running reservation would be 48 MiB.
  for (const n of [1, 2, 3]) {
    fs.mkdirSync(f.job(n), { recursive: true, mode: 0o700 })
    write(path.join(f.job(n), 'request.json'), { args: ['_paired-doctor'] })
    f.done(n)
  }
  fs.mkdirSync(f.job(4), { mode: 0o700 })
  write(path.join(f.job(4), 'request.json'), { args: ['--revision'] })
  write(path.join(f.job(4), 'result.json'), { ok: false, error: 'retained for inspection' })
  f.request('run', 5, { args: ['--revision'] })
  f.request('run', 6, { args: ['--revision'] })
  // Jobs without a committed result keep their full running reservation.
  assert.throws(() => f.request('run', 7, { args: ['--revision'] }), /quota/)
  f.done(5); f.done(6)
  f.request('run', 7, { args: ['--revision'] })
  assert.equal(f.launches.length, 3)
  assert.equal(f.request('release', 1).released, true)
  assert.equal(f.request('poll', 1).released, true)
})

test('indexed chunks track coverage across restarts, including zero-filled holes', t => {
  const f = fixture(t), payload = Buffer.alloc(2 * BLOCK + 2)
  payload.write('xy', BLOCK * 2)
  const begin = { size: payload.length, sha256: hash(payload) }
  const block = offset => ({ offset, base64: payload.subarray(offset, offset + BLOCK).toString('base64') })
  f.request('begin', 1, begin)
  const tail = block(2 * BLOCK)
  assert.deepEqual(f.request('chunk', 1, tail), { offset: payload.length })
  assert.deepEqual(f.request('begin', 1, begin), { accepted: true, base64Block: BLOCK, directPull: 2 })
  const restart = createReceiver(f.settings)
  const request = (op, extra = {}) => restart({ protocol: 1, op, id: id(1), ...extra })
  assert.deepEqual(request('chunk', tail), { offset: payload.length })
  assert.throws(() => request('chunk', { ...tail, base64: 'YWI=' }), /Conflicting repeated/)
  assert.throws(() => request('chunk', { offset: 0, hex: '00' }), /mix chunk formats/)
  request('chunk', block(0))
  // Sparse reads would produce the declared digest even with block 1 missing.
  assert.throws(() => request('seal'), /missing chunks/)
  assert.throws(() => f.request('run', 2, { args: ['_probe'], upload: id(1) }))
  request('chunk', block(BLOCK))
  assert.deepEqual(request('seal'), { sha256: begin.sha256, jobWait: 1 })
  assert.deepEqual(request('seal'), { sha256: begin.sha256, jobWait: 1 })
  assert.throws(() => request('chunk', tail), /sealed/)
})

test('base64 requires a single canonical full block or exact final block', t => {
  const f = fixture(t), begin = { size: 2, sha256: hash('fo') }
  for (const extra of [{ extra: true }, { sha256: [begin.sha256] }])
    assert.throws(() => f.request('begin', 1, { ...begin, ...extra }), /Invalid upload/)
  f.request('begin', 1, begin)
  for (const base64 of ['', 'Zg==', 'Zm9=', 'Zm8', 'Zm8==', 'Zm8=\n', 'Z m8=', '-_8=', 'Zm9v',
    '%%%%', 123, null, 'A'.repeat(4 * BLOCK / 3 + 4)])
    assert.throws(() => f.request('chunk', 1, { offset: 0, base64 }), /Invalid/)
  for (const fields of [{ offset: 1 }, { offset: -1 }, { offset: 0.1 }, { offset: '0' },
    { offset: BLOCK }, { hex: '666f' }, { extra: 'unexpected' }])
    assert.throws(() => f.request('chunk', 1, { offset: 0, base64: 'Zm8=', ...fields }), /Invalid/)
  f.request('chunk', 1, { offset: 0, base64: 'Zm8=' })
  assert.throws(() => f.request('seal', 1, { extra: true }), /Invalid seal/)
  f.request('seal', 1)
  f.request('begin', 2, { size: BLOCK + 1, sha256: hash('fo') })
  assert.throws(() => f.request('chunk', 2, { offset: 0, base64: 'Zm8=' }), /length/)
  f.request('chunk', 2, { offset: 0, hex: '666f' })
  assert.throws(() => f.request('chunk', 2, { offset: BLOCK, base64: 'Zg==' }), /Invalid base64/)
})

test('metadata crash windows and stale temporary files recover', t => {
  const f = fixture(t)
  const dir = path.join(f.root, 'uploads', id(100))
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 })
  fs.writeFileSync(path.join(dir, 'meta.json.tmp'), 'interrupted')
  f.upload(100)
  const second = path.join(f.root, 'uploads', id(101))
  f.request('begin', 101, { size: 0, sha256: hash('') })
  fs.unlinkSync(path.join(second, 'part'))
  f.request('begin', 101, { size: 0, sha256: hash('') }); f.request('seal', 101)
  fs.mkdirSync(f.job(1), { recursive: true, mode: 0o700 })
  fs.writeFileSync(path.join(f.job(1), 'request.json.tmp'), 'interrupted')
  f.request('run', 1, { args: ['--revision'] })
  fs.writeFileSync(path.join(f.job(1), 'result.json.tmp'), 'interrupted')
  f.done(1)
  assert.equal(f.request('poll', 1).ok, true)
})

test('committed requests prevent relaunch and upload reassignment before claim', t => {
  const f = fixture(t)
  const upload = f.upload(100)
  fs.mkdirSync(f.job(1), { recursive: true, mode: 0o700 })
  write(path.join(f.job(1), 'request.json'), { args: ['_probe'], upload, maxResult: 1024 })
  f.request('run', 1, { args: ['_probe'], upload })
  assert.equal(f.launches.length, 0)
  assert.throws(() => f.request('run', 2, { args: ['_probe'], upload }), /belongs/)
})

test('legacy orphan upload claims can be recovered without losing reservation', t => {
  const f = fixture(t)
  const upload = f.upload(100)
  fs.writeFileSync(path.join(f.root, 'uploads', upload, 'job'), id(99))
  f.request('run', 1, { args: ['_probe'], upload })
  assert.equal(fs.readFileSync(path.join(f.root, 'uploads', upload, 'job'), 'utf8'), id(1))
})

test('release resumes after receipt commit and before deletion', t => {
  const f = fixture(t)
  const upload = f.upload(100)
  f.request('run', 1, { args: ['_probe'], upload }); f.done(1); f.request('release', 1)
  fs.mkdirSync(f.job(1), { mode: 0o700 }); fs.writeFileSync(path.join(f.job(1), 'leftover'), 'fixture')
  fs.mkdirSync(path.join(f.root, 'uploads', upload), { mode: 0o700 })
  f.request('release', 1)
  assert.equal(fs.existsSync(f.job(1)), false)
  assert.equal(fs.existsSync(path.join(f.root, 'uploads', upload)), false)
  assert.equal(f.launches.length, 1)
})

function helper(f) {
  fs.mkdirSync(path.join(f.home, '.local/bin'), { recursive: true })
  const file = path.join(f.home, 'custom helper')
  fs.writeFileSync(file, '#!/bin/sh\nprintf fixture', { mode: 0o700 })
  fs.symlinkSync(file, path.join(f.home, '.local/bin/orca-offload'))
  return file
}

test('runner supports trusted symlinked installations and bounds persistent output', t => {
  const f = fixture(t, { maxResult: 8 })
  const file = fs.realpathSync(helper(f))
  assert.equal(trustedHelper(f.home), file)
  f.request('run', 1, { args: ['--revision'] })
  const result = runJob(f.job(1), { home: f.home, invoke: (_file, _args, options) => {
    assert.equal(_file, file); assert.equal(options.maxBuffer, 8)
    return { status: 1, stderr: 'harmless output'.repeat(10) }
  } })
  assert.ok(JSON.stringify(result).length < 200)
  assert.throws(() => runJob(f.job(1), { home: f.home }), /EEXIST/)
  assert.deepEqual(f.request('poll', 1), { done: true, ...result })
})

test('runner refuses invalid job paths and unsafe helper permissions without invocation', t => {
  const f = fixture(t); const file = helper(f)
  assert.throws(() => runJob(path.join(f.home, 'outside'), { home: f.home }), /directory/)
  fs.chmodSync(file, 0o722)
  f.request('run', 1, { args: ['--revision'] })
  const result = runJob(f.job(1), { home: f.home, invoke: () => assert.fail('must not invoke') })
  assert.equal(result.ok, false); assert.match(result.error, /permissions/)
})

test('runner revalidates upload identifiers and refuses symlink blobs', t => {
  const f = fixture(t); helper(f)
  const upload = f.upload(100)
  f.request('run', 1, { args: ['_probe'], upload })
  write(path.join(f.job(1), 'request.json'), { args: ['_probe'], upload: 'invalid' })
  assert.equal(runJob(f.job(1), { home: f.home, invoke: () => assert.fail('must not invoke') }).ok, false)
  f.request('run', 2, { args: ['--revision'] })
  write(path.join(f.job(2), 'request.json'), { args: ['_probe'], upload })
  const blob = path.join(f.root, 'uploads', upload, 'blob')
  fs.renameSync(blob, blob + '.fixture'); fs.symlinkSync(blob + '.fixture', blob)
  assert.equal(runJob(f.job(2), { home: f.home, invoke: () => assert.fail('must not invoke') }).ok, false)
})


test('status reports what an upload and its job will reserve, without reserving it', t => {
  const f = fixture(t, { quota: 1000000, maxResult: 1024 })
  const status = extra => createReceiver(f.settings)({ protocol: 1, op: 'status', ...extra })
  const idle = status({ size: 1000 })
  // begin asks for size + 16384; run for 6 * maxResult + two overheads + its request.
  assert.equal(idle.required, 1000 + 16384 + 6 * 1024 + 2 * 65536 + 65536)
  assert.equal(idle.free, idle.quota - idle.used)
  assert.deepEqual([idle.quota, idle.size, idle.fits], [1000000, 1000, true])
  assert.deepEqual(status({ size: 1000 }), idle) // read-only: asking changes nothing
  assert.equal(status().size, READY_UPLOAD)
  assert.equal(status().fits, false)
  // Strict like every other operation: no unknown fields, no out-of-range size.
  for (const bad of [{ size: -1 }, { size: 1.5 }, { size: '1' }, { size: null }, { size: MAX_UPLOAD + 1 },
    { id: id(1) }, { args: ['--revision'] }, { quota: 1 }]) assert.throws(() => status(bad), /Invalid status/)
  assert.throws(() => createReceiver(f.settings)({ protocol: 2, op: 'status' }), /Unsupported pairing protocol/)
})

test('status refuses a handoff that the readiness job alone would not notice', t => {
  // Room for one job reservation, as doctor's own helper run needs, but not
  // for that plus the upload: the transfer would fail after the source closed.
  const f = fixture(t, { quota: 350000, maxResult: 1024 })
  const size = 200000, blob = Buffer.alloc(size)
  const status = createReceiver(f.settings)({ protocol: 1, op: 'status', size })
  assert.equal(status.fits, false)
  assert.ok(status.free < status.required)
  f.request('run', 1, { args: ['_paired-doctor'] }) // accepted: this is all the old check proved
  f.done(1); f.request('release', 1)
  f.request('begin', 2, { size, sha256: hash(blob) })
  for (let offset = 0; offset < size; offset += BLOCK)
    f.request('chunk', 2, { offset, base64: blob.subarray(offset, offset + BLOCK).toString('base64') })
  f.request('seal', 2)
  assert.throws(() => f.request('run', 3, { args: ['_probe'], upload: id(2) }), /quota/)
})

test('status never reports negative free space when retained state exceeds the quota', t => {
  const f = fixture(t, { quota: 1000000 })
  f.upload(1, 'x'.repeat(30000))
  const status = createReceiver({ ...f.settings, quota: 1000 })({ protocol: 1, op: 'status', size: 0 })
  assert.ok(status.used > status.quota)
  assert.deepEqual([status.free, status.fits], [0, false])
})

test('status identifies the receiver sources loaded at module start, not the files now on disk', t => {
  const here = path.dirname(fileURLToPath(import.meta.url))
  const expected = createHash('sha256')
  for (const name of ['bridge.mjs', 'pull.mjs', 'runner.mjs', 'worker.ts']) {
    const data = fs.readFileSync(path.join(here, name)), size = Buffer.alloc(8)
    size.writeBigUInt64LE(BigInt(data.length))
    expected.update(size).update(data)
  }
  const digest = expected.digest('hex')
  assert.equal(sourceDigest(), digest)
  const f = fixture(t)
  assert.equal(createReceiver(f.settings)({ protocol: 1, op: 'status' }).sources, digest)
  // A plugin directory updated after Orca loaded it: the running code keeps
  // reporting what it loaded until the plugin is loaded again.
  const copy = path.join(f.home, 'receiver')
  fs.mkdirSync(copy)
  for (const name of ['bridge.mjs', 'pull.mjs', 'runner.mjs', 'worker.ts']) fs.copyFileSync(path.join(here, name), path.join(copy, name))
  const script = `
    const { createReceiver, sourceDigest } = await import(${JSON.stringify(path.join(copy, 'bridge.mjs'))})
    const fs = await import('node:fs')
    fs.appendFileSync(${JSON.stringify(path.join(copy, 'runner.mjs'))}, '// updated on disk\\n')
    const status = createReceiver({ home: ${JSON.stringify(f.home)} })({ protocol: 1, op: 'status' })
    console.log(JSON.stringify({ running: status.sources, disk: sourceDigest() }))`
  const child = spawnSync(process.execPath, ['--input-type=module', '-e', script], { encoding: 'utf8', timeout: 10000 })
  assert.equal(child.status, 0, child.stderr)
  const { running, disk } = JSON.parse(child.stdout)
  assert.equal(running, digest)
  assert.notEqual(disk, digest)
})

// A runner that has exited: its PID is free, or held by some other process.
function exited() {
  const child = spawnSync(process.execPath, ['-e', ''])
  return { pid: child.pid, start: 'f'.repeat(16) }
}
const started = (f, n, owner) => fs.writeFileSync(path.join(f.job(n), 'started'), owner === '' ? '' : JSON.stringify(owner))
const later = (f, ms) => createReceiver({ ...f.settings, now: () => Date.now() + ms })

test('discard frees an abandoned upload but never the input of a job', t => {
  const f = fixture(t, { quota: 400000 })
  f.request('begin', 1, { size: 300000, sha256: hash('') })
  assert.throws(() => f.request('begin', 2, { size: 300000, sha256: hash('') }), /quota/)
  assert.deepEqual(f.request('discard', 1), { discarded: true })
  assert.equal(fs.existsSync(path.join(f.root, 'uploads', id(1))), false)
  f.request('begin', 2, { size: 300000, sha256: hash('') })
  assert.deepEqual(f.request('discard', 1), { discarded: true }) // repeat or unknown: nothing to do
  assert.deepEqual(f.request('discard', 2), { discarded: true })
  const upload = f.upload(3)
  f.request('run', 4, { args: ['_probe'], upload })
  assert.throws(() => f.request('discard', 3), /belongs to a job/)
  assert.equal(fs.existsSync(path.join(f.root, 'uploads', upload, 'blob')), true)
  assert.throws(() => f.request('discard', 0, { id: '../jobs' }), /Invalid request ID/)
})

test('a job whose runner died is reported failed and stops reserving', { skip: !processIdentity() && 'no process start time on this platform' }, t => {
  const f = fixture(t, { quota: 200000, maxResult: 1024 })
  const upload = f.upload(100)
  f.request('run', 1, { args: ['_probe'], upload })
  // A running runner, and one from a receiver that recorded no owner, keep the job open.
  for (const owner of [{ pid: process.pid, start: processIdentity() }, '']) {
    started(f, 1, owner)
    assert.deepEqual(f.request('poll', 1), { done: false })
    assert.throws(() => f.request('run', 2, { args: ['--revision'] }), /quota/)
    assert.throws(() => f.request('release', 1), /has not finished/)
    assert.throws(() => f.request('release', 1, { failed: true }), /has not finished/)
  }
  started(f, 1, exited())
  const result = f.request('poll', 1)
  assert.deepEqual([result.done, result.ok], [true, false])
  assert.match(result.error, /Runner exited without recording a result/)
  assert.deepEqual(f.request('run', 1, { args: ['_probe'], upload }), { job: id(1), jobWait: 1 })
  assert.equal(f.launches.length, 1) // never relaunched
  f.request('run', 2, { args: ['--revision'] }) // the reservation is gone
})

test('a new request finds dead runners without anyone polling them', { skip: !processIdentity() && 'no process start time on this platform' }, t => {
  const f = fixture(t, { quota: 200000, maxResult: 1024 })
  f.request('run', 1, { args: ['--revision'] })
  started(f, 1, exited())
  // 137216 bytes were reserved for the result this runner can no longer write.
  assert.ok(createReceiver(f.settings)({ protocol: 1, op: 'status', size: 0 }).used < 100000)
  f.request('run', 2, { args: ['--revision'] })
  assert.equal(JSON.parse(fs.readFileSync(path.join(f.job(1), 'result.json'), 'utf8')).ok, false)
})

test('a job whose runner never started expires, and a late runner cannot run it', t => {
  const f = fixture(t, { quota: 200000, maxResult: 1024 }); helper(f)
  f.request('run', 1, { args: ['--revision'] })
  assert.deepEqual(later(f, 59000)({ protocol: 1, op: 'poll', id: id(1) }), { done: false })
  const result = later(f, 61000)({ protocol: 1, op: 'poll', id: id(1) })
  assert.deepEqual([result.done, result.ok], [true, false])
  assert.match(result.error, /did not start.*not run/)
  // The expiry owns the job now: the runner that finally starts must not act.
  assert.throws(() => runJob(f.job(1), { home: f.home, invoke: () => assert.fail('must not invoke') }), /EEXIST/)
  assert.deepEqual(f.request('poll', 1), result)
  f.request('run', 2, { args: ['--revision'] })
  // A runner that did start is never expired, however long it takes.
  started(f, 2, '')
  assert.deepEqual(later(f, 86400000)({ protocol: 1, op: 'poll', id: id(2) }), { done: false })
})

test('the source can release a failed job after reporting it, and the receipt keeps the outcome', t => {
  const f = fixture(t)
  const upload = f.upload(100)
  f.request('run', 1, { args: ['_probe'], upload })
  write(path.join(f.job(1), 'result.json'), { ok: false, error: 'fixture failure' })
  assert.throws(() => f.request('release', 1), /Keep failed job state/)
  assert.throws(() => f.request('release', 1, { failed: 'yes' }), /Invalid release/)
  assert.deepEqual(f.request('release', 1, { failed: true }), { released: true })
  assert.equal(fs.existsSync(f.job(1)), false)
  assert.equal(fs.existsSync(path.join(f.root, 'uploads', upload)), false)
  const poll = f.request('poll', 1)
  assert.deepEqual([poll.done, poll.ok, poll.released], [true, false, true])
  assert.deepEqual(f.request('run', 1, { args: ['_probe'], upload }), { job: id(1), jobWait: 1 })
  assert.equal(f.request('poll', 1).ok, false)
  assert.deepEqual(f.request('release', 1, { failed: true }), { released: true })
  assert.equal(f.launches.length, 1)
  // The flag permits releasing a failure; it does not turn a success into one.
  f.request('run', 2, { args: ['--revision'] }); f.done(2)
  f.request('release', 2, { failed: true })
  assert.deepEqual(f.request('poll', 2), { done: true, ok: true, released: true })
})

test('an upload nobody ran or wrote to for a day is expired; one that belongs to a running job is kept', t => {
  const f = fixture(t, { quota: 500000 })
  f.request('begin', 1, { size: 300000, sha256: hash('') })
  const owned = f.upload(2)
  f.request('run', 3, { args: ['_probe'], upload: owned })
  started(f, 3, '') // still running, as far as anyone can tell
  const hour = 3600000
  assert.throws(() => later(f, 23 * hour)({ protocol: 1, op: 'begin', id: id(4), size: 300000, sha256: hash('') }), /quota/)
  assert.equal(fs.existsSync(path.join(f.root, 'uploads', id(1))), true)
  assert.deepEqual(later(f, 25 * hour)({ protocol: 1, op: 'begin', id: id(4), size: 300000, sha256: hash('') }), { accepted: true, base64Block: 45 * 1024, directPull: 2 })
  assert.equal(fs.existsSync(path.join(f.root, 'uploads', id(1))), false)
  assert.equal(fs.existsSync(path.join(f.root, 'uploads', owned, 'blob')), true)
})

test('seal refuses an upload that is not a regular file', t => {
  const f = fixture(t)
  const data = 'harmless fixture', outside = path.join(f.home, 'elsewhere')
  fs.writeFileSync(outside, data)
  f.request('begin', 1, { size: data.length, sha256: hash(data) })
  const part = path.join(f.root, 'uploads', id(1), 'part')
  fs.unlinkSync(part); fs.symlinkSync(outside, part)
  assert.throws(() => f.request('seal', 1), /not a regular file/)
  assert.equal(fs.existsSync(path.join(f.root, 'uploads', id(1), 'blob')), false)
})

test('runner records which process owns the job before it invokes the helper', t => {
  const f = fixture(t); helper(f)
  f.request('run', 1, { args: ['--revision'] })
  runJob(f.job(1), { home: f.home, invoke: () => {
    assert.deepEqual(JSON.parse(fs.readFileSync(path.join(f.job(1), 'started'), 'utf8')),
      { pid: process.pid, start: processIdentity() })
    assert.deepEqual(f.request('poll', 1), { done: false })
    return { status: 0, stdout: 'fixture' }
  } })
  assert.deepEqual(fs.readdirSync(f.job(1)).sort(), ['request.json', 'result.json', 'started'])
  assert.deepEqual(f.request('poll', 1), { done: true, ok: true, stdout: 'fixture' })
})

test('a helper that times out is killed together with the processes it started', async t => {
  const f = fixture(t)
  fs.mkdirSync(path.join(f.home, '.local/bin'), { recursive: true })
  const marker = path.join(f.home, 'written-after-the-job-failed')
  fs.writeFileSync(path.join(f.home, '.local/bin/orca-offload'),
    `#!/bin/sh\n(sleep 1; echo late > '${marker}') >/dev/null 2>&1 &\nsleep 30\n`, { mode: 0o700 })
  f.request('run', 1, { args: ['_repos'] })
  // The production call with only its 90 s limit shortened.
  const result = runJob(f.job(1), { home: f.home, invoke: (file, args, options) => spawnSync(file, args, { ...options, timeout: 300 }) })
  assert.equal(result.ok, false)
  assert.match(result.error, /ETIMEDOUT/)
  await new Promise(resolve => setTimeout(resolve, 1500))
  assert.equal(fs.existsSync(marker), false)
})

test('a stored result always fits in the reply the source can read', t => {
  const source = fs.readFileSync(new URL('../src/rpc.rs', import.meta.url), 'utf8')
  const [, expression] = /const OUTPUT_LIMIT: usize = ([0-9* ]+);/.exec(source)
  const limit = expression.split('*').reduce((product, factor) => product * Number(factor), 1)
  assert.ok(limit > 0)
  // Control characters are the worst case: six bytes each once JSON-escaped.
  const f = fixture(t, { maxResult: MAX_RESULT }); helper(f)
  for (const [n, reply] of [[1, { status: 0, stdout: '\u0001'.repeat(MAX_RESULT) }],
    [2, { status: 1, stderr: '\u0001'.repeat(MAX_RESULT + 1000) }]]) {
    f.request('run', n, { args: ['--revision'] })
    runJob(f.job(n), { home: f.home, invoke: () => reply })
    // Orca's CLI wraps the handler's reply in its own JSON envelope.
    const reply_ = JSON.stringify({ ok: true, result: { name: 'offload.rpc', result: f.request('poll', n) } })
    assert.ok(Buffer.byteLength(reply_) > 5 * MAX_RESULT)
    assert.ok(Buffer.byteLength(reply_) + 65536 <= limit, `${Buffer.byteLength(reply_)} of ${limit}`)
  }
})

test('requests for an upload that expired or never existed say so instead of a raw file error', t => {
  const f = fixture(t)
  f.request('begin', 1, { size: 4, sha256: hash('abcd') })
  later(f, 25 * 3600000)({ protocol: 1, op: 'status' }) // the idle expiry removes it
  const gone = /Upload not found: it expired after 24 h idle.*start the transfer again/
  assert.throws(() => f.request('chunk', 1, { offset: 0, hex: '61' }), gone)
  assert.throws(() => f.request('seal', 1), gone)
  assert.throws(() => f.request('run', 2, { args: ['_probe'], upload: id(1) }), gone)
  assert.throws(() => f.request('seal', 3), gone)
  assert.equal(fs.existsSync(f.job(2)), false)
})

test('a finished job nobody collected for a day is released with its upload', t => {
  const f = fixture(t, { quota: 600000 })
  const failed = f.upload(100, 'x'.repeat(20000)), succeeded = f.upload(101)
  f.request('run', 1, { args: ['_probe'], upload: failed })
  write(path.join(f.job(1), 'result.json'), { ok: false, error: 'fixture failure, abandoned by its source' })
  f.request('run', 2, { args: ['_probe'], upload: succeeded }); f.done(2)
  const hour = 3600000
  later(f, 23 * hour)({ protocol: 1, op: 'status' })
  assert.equal(fs.existsSync(path.join(f.root, 'uploads', failed, 'blob')), true)
  const before = createReceiver(f.settings)({ protocol: 1, op: 'status' }).used
  later(f, 25 * hour)({ protocol: 1, op: 'status' })
  assert.deepEqual([fs.readdirSync(path.join(f.root, 'jobs')), fs.readdirSync(path.join(f.root, 'uploads'))], [[], []])
  assert.ok(createReceiver(f.settings)({ protocol: 1, op: 'status' }).used < before - 20000)
  // The outcome and the reason outlive the job; the job is never run again.
  assert.deepEqual(f.request('poll', 1), { done: true, ok: false, released: true, error: 'fixture failure, abandoned by its source' })
  assert.deepEqual(f.request('poll', 2), { done: true, ok: true, released: true })
  assert.deepEqual(f.request('run', 1, { args: ['_probe'], upload: failed }), { job: id(1), jobWait: 1 })
  assert.equal(f.launches.length, 2)
})

test('inline collection commits a receipt and releases only a successful opted-in read-only job', async t => {
  const f = fixture(t)
  const upload = f.upload(100)
  const request = { args: ['_probe'], upload, waitMs: 2000, releaseInline: true }
  const reply = f.request('run', 1, request)
  // Reenter the same worker while run waits. Admission and the event loop must be available.
  assert.deepEqual(f.request('poll', 1), { done: false })
  f.done(1, '17')
  assert.deepEqual(await reply, { job: id(1), jobWait: 1,
    result: { done: true, ok: true, stdout: '17', released: true } })
  assert.equal(fs.existsSync(f.job(1)), false)
  assert.equal(fs.existsSync(path.join(f.root, 'uploads', upload)), false)
  assert.deepEqual(f.request('run', 1, request), { job: id(1), jobWait: 1 })
  assert.throws(() => f.request('run', 1, { args: ['_repos'], waitMs: 50 }), /collision/)
  assert.equal(f.launches.length, 1)
  assert.deepEqual(f.request('poll', 1, { waitMs: 100 }), { done: true, ok: true, released: true })

  const failed = f.request('run', 2, { args: ['_repos'], waitMs: 2000, releaseInline: true })
  write(path.join(f.job(2), 'result.json'), { ok: false, error: 'disk error' })
  assert.deepEqual((await failed).result, { done: true, ok: false, error: 'disk error' })
  assert.throws(() => f.request('release', 2), /Keep failed/)
  assert.deepEqual(f.request('release', 2, { failed: true }), { released: true })
})

test('bounded run and poll waits return pending and never transfer collection policy to a replay', async t => {
  const f = fixture(t)
  const spec = { args: ['_repos'] }
  const ack = { job: id(1), jobWait: 1 }
  assert.deepEqual(await f.request('run', 1, { ...spec, waitMs: 30, releaseInline: true }), ack)
  assert.deepEqual(await f.request('poll', 1, { waitMs: 30 }), { done: false })
  const waiting = f.request('poll', 1, { waitMs: 2000 })
  f.done(1)
  assert.deepEqual(await waiting, { done: true, ok: true, stdout: 'fixture' })
  assert.deepEqual(f.request('poll', 1), await waiting)
  assert.deepEqual(f.request('run', 1, { ...spec, waitMs: 2000, releaseInline: true }), ack)
  assert.equal(fs.existsSync(f.job(1)), true)
  assert.deepEqual(f.request('release', 1), { released: true })
  assert.equal(f.launches.length, 1)
})

test('wait and inline release validate before launch and never apply to mutating jobs', t => {
  const f = fixture(t)
  for (const waitMs of [null, 0, -1, 4001, '300', 0.5, true]) {
    assert.throws(() => f.request('run', 1, { args: ['_repos'], waitMs }), /Invalid job wait/)
    assert.throws(() => f.request('poll', 1, { waitMs }), /Invalid job wait/)
  }
  for (const opts of [{ releaseInline: true }, { waitMs: 20, releaseInline: 'true' },
    { waitMs: 20, releaseInline: false }])
    assert.throws(() => f.request('run', 1, { args: ['_repos'], ...opts }), /Invalid inline release/)
  for (const spec of [{ args: ['_receive', id(2), 'fixture', '/clone', hash('')], upload: id(3) },
    { args: ['_clone', 'origin', 'clone'] }, { args: ['_abandon-transfer', id(2), 'commit'] }])
    assert.throws(() => f.request('run', 1, { ...spec, waitMs: 20, releaseInline: true }), /Invalid inline release/)
  assert.throws(() => f.request('poll', 1, { waitMs: 10, releaseInline: true }), /Invalid poll request/)
  assert.equal(f.launches.length, 0)
})

test('a waiter yields to the event loop while a completed result needs admission', async t => {
  const f = fixture(t)
  const pending = f.request('run', 1, { args: ['_repos'], waitMs: 2000 })
  const release = acquireAdmission(f.root)
  f.done(1, 'ready')
  // Only an event-loop callback can release this ticket. Blocking until the
  // wait deadline would return an acknowledgement without the ready result.
  const timer = setTimeout(release, 120)
  try {
    assert.deepEqual((await pending).result, { done: true, ok: true, stdout: 'ready' })
  } finally { clearTimeout(timer); release() }
})
