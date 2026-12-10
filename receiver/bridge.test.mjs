import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { createHash } from 'node:crypto'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { createReceiver, cleanEnvironment, validateCall, write, sourceDigest, READY_UPLOAD, MAX_UPLOAD } from './bridge.mjs'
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

test('runner launch failures are durable and never retried; RPC env is ignored', t => {
  let launches = 0
  const f = fixture(t, { env: { PATH: '/trusted/bin', NODE_OPTIONS: 'fixture' }, launch: (_exe, _args, options) => {
    launches++
    assert.deepEqual(options.env, { HOME: f.home, PATH: '/trusted/bin',
      ORCA_BIN: process.platform === 'linux' ? 'orca-ide' : 'orca', ELECTRON_RUN_AS_NODE: '1' })
    throw new Error('fixture startup failure')
  } })
  f.request('run', 1, { args: ['--revision'], env: { PATH: '/unapproved' } })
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
  fs.writeFileSync(path.join(f.root, 'uploads', id(2), 'part'), blob)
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
  for (const name of ['bridge.mjs', 'runner.mjs', 'worker.ts']) {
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
  for (const name of ['bridge.mjs', 'runner.mjs', 'worker.ts']) fs.copyFileSync(path.join(here, name), path.join(copy, name))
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
