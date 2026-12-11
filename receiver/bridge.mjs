// This is reached through Orca's authenticated plugin request bridge, never a
// network listener of our own. No caller-supplied executable or shell commands.
import * as fs from 'node:fs'
import path from 'node:path'
import os from 'node:os'
import { createHash, randomUUID } from 'node:crypto'
import { spawn } from 'node:child_process'
import { fileURLToPath } from 'node:url'

export const MAX_UPLOAD = 512 * 1024 * 1024
export const CHUNK = 32 * 1024
const QUOTA = 1024 * 1024 * 1024
const validId = /^[a-f0-9]{32}$/
const validHash = /^[a-f0-9]{64}$/
const assert = (ok, message) => { if (!ok) throw new Error(message) }
export function syncDirectory(p) {
  const fd = fs.openSync(p, 'r')
  try { fs.fsyncSync(fd) } finally { fs.closeSync(fd) }
}
export function directory(p) {
  const created = fs.mkdirSync(p, { recursive: true, mode: 0o700 })
  const s = fs.lstatSync(p)
  assert(s.isDirectory() && !s.isSymbolicLink() && s.uid === process.getuid() && !(s.mode & 0o077),
    'Receiver state must be a private directory owned by this account')
  if (created) syncDirectory(path.dirname(p))
  return p
}
export function read(p) {
  const fd = fs.openSync(p, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW)
  try { return JSON.parse(fs.readFileSync(fd, 'utf8')) } finally { fs.closeSync(fd) }
}
export function write(p, value) {
  const tmp = `${p}.tmp`
  // Each state file has one writer. An interrupted pre-rename write is not a
  // committed value and must not prevent that writer's next attempt.
  fs.rmSync(tmp, { force: true })
  const fd = fs.openSync(tmp, 'wx', 0o600)
  try { fs.writeFileSync(fd, JSON.stringify(value)); fs.fsyncSync(fd) } finally { fs.closeSync(fd) }
  fs.renameSync(tmp, p)
  syncDirectory(path.dirname(p))
}
function digest(p) {
  const hash = createHash('sha256'), buf = Buffer.alloc(CHUNK)
  const fd = fs.openSync(p, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW)
  try { let n; while ((n = fs.readSync(fd, buf)) > 0) hash.update(buf.subarray(0, n)) }
  finally { fs.closeSync(fd) }
  return hash.digest('hex')
}
function usage(p) {
  let total = 0
  for (const e of fs.readdirSync(p, { withFileTypes: true })) {
    const f = path.join(p, e.name)
    // Charge metadata/inode overhead too: compact receipts and empty uploads
    // must not evade the byte quota by creating millions of tiny files.
    total += 4096
    try {
      if (e.isDirectory()) total += usage(f)
      else if (e.isFile()) total += fs.lstatSync(f).size
    } catch (error) {
      // Detached results and other contenders' ticket files can be renamed
      // between readdir and stat. Their reservations cover in-progress writes.
      if (error.code !== 'ENOENT') throw error
    }
  }
  return total
}
export function cleanEnvironment(env = process.env) {
  const result = {}
  // These are destination-account settings, never RPC input. Preserve trusted
  // nonstandard installations and profiles, but no interpreter, loader, Git,
  // remote routing, or caller-session overrides.
  for (const name of ['HOME', 'PATH', 'USER', 'LOGNAME', 'TMPDIR', 'LANG', 'LC_ALL', 'LC_CTYPE', 'TZ',
    'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_RUNTIME_DIR', 'SSH_AUTH_SOCK',
    'CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'ORCA_CLI_COMMAND', 'ORCA_USER_DATA_PATH']) {
    if (typeof env[name] === 'string') result[name] = env[name]
  }
  // With no remote selectors the CLI uses this machine's runtime. The literal
  // ORCA_ENVIRONMENT=local is a saved-server lookup on supported Orca builds,
  // unlike the explicit --environment local flag, and fails before connecting.
  result.ORCA_BIN = env.ORCA_CLI_COMMAND || env.ORCA_BIN || (process.platform === 'linux' ? 'orca-ide' : 'orca')
  return result
}
export function validateCall(args, input) {
  assert(Array.isArray(args) && args.every(s => typeof s === 'string' && s.length <= 8192 && !s.includes('\0')), 'Invalid helper arguments')
  const counts = { '--revision': 1, '_repos': 1, '_paired-doctor': 1, '_agent-doctor': 2, '_base': 4, '_probe': 1, '_receive': 5, '_abandon-transfer': 3 }
  assert(Object.hasOwn(counts, args[0]) && args.length === counts[args[0]], 'Helper operation is not allowed')
  if (args[0] === '_agent-doctor') assert(['codex', 'claude'].includes(args[1]), 'Unsupported agent')
  if (args[0] === '_abandon-transfer') assert(validId.test(args[1]) && ['check', 'commit'].includes(args[2]), 'Invalid transfer identity')
  assert(Boolean(input) === ['_probe', '_receive'].includes(args[0]), 'Unexpected or missing input upload')
  if (input) assert(typeof input === 'string' && validId.test(input), 'Invalid upload ID')
  if (args[0] === '_receive') assert(validId.test(args[1]) && /^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$/.test(args[2]) && validHash.test(args[4]), 'Invalid transfer identity')
}

export const MAX_RESULT = 8 * 1024 * 1024
const JOB_OVERHEAD = 64 * 1024
const UPLOAD_OVERHEAD = 16384
// Largest request.json the status estimate allows for; real ones are far smaller.
const SPEC_ALLOWANCE = 64 * 1024
// Upload size assumed by a readiness check that has no snapshot to measure yet.
export const READY_UPLOAD = 64 * 1024 * 1024

// Identify the receiver code this process loaded. Orca keeps running a loaded
// development plugin until it is reloaded and approved again, so the files on
// disk (and the installed helper) can be newer than the code answering here.
// Read once at module load: later edits to the directory do not change it.
export function sourceDigest(dir = path.dirname(fileURLToPath(import.meta.url))) {
  const hash = createHash('sha256')
  for (const name of ['bridge.mjs', 'runner.mjs', 'worker.ts']) {
    const data = fs.readFileSync(path.join(dir, name)), size = Buffer.alloc(8)
    size.writeBigUInt64LE(BigInt(data.length))
    hash.update(size).update(data)
  }
  return hash.digest('hex')
}
let loadedSources = null
// Unreadable sources must not disable the receiver; status reports null and the
// source's readiness check fails with the reload step.
try { loadedSources = sourceDigest() } catch { loadedSources = null }
const fingerprint = spec => createHash('sha256').update(JSON.stringify({ args: spec.args, upload: spec.upload || null })).digest('hex')

// Filesystem form of Lamport's bakery lock: each contender announces itself
// before choosing a ticket, then waits for earlier (ticket, unique name) pairs.
// Unique owner directories avoid the stale-unlink race of a shared PID lock:
// cleanup can never unlink a successor's lock. No external lock utility needed
// on Linux or macOS. A reused PID is treated as live, conservatively failing busy.
export function acquireAdmission(root, timeoutMs = 10000) {
  const locks = directory(path.join(root, '.admission'))
  const owner = `${process.pid}-${randomUUID()}`, mine = path.join(locks, owner)
  const started = performance.now(), sleeper = new Int32Array(new SharedArrayBuffer(4))
  const pause = () => {
    assert(performance.now() - started < timeoutMs, 'Receiver admission busy; retry after the active request finishes')
    Atomics.wait(sleeper, 0, 0, 5)
  }
  function peer(name) {
    assert(/^[1-9][0-9]*-[a-f0-9-]{36}$/.test(name), 'Invalid receiver admission state; inspect lock directory')
    const dir = path.join(locks, name)
    try {
      try { process.kill(Number(name.split('-')[0]), 0) }
      catch (error) {
        if (error.code !== 'ESRCH') throw error
        fs.rmSync(dir, { recursive: true, force: true })
        return null
      }
      // The directory itself announces "choosing" before ticket publication.
      if (!fs.existsSync(dir)) return null
      const file = path.join(dir, 'ticket.json')
      if (!fs.existsSync(file)) return 0
      const ticket = read(file)
      assert(Number.isSafeInteger(ticket) && ticket > 0, 'Invalid receiver admission ticket')
      return ticket
    } catch (error) {
      if (error.code === 'ENOENT') return null // contender finished meanwhile
      throw error
    }
  }
  fs.mkdirSync(mine, { mode: 0o700 })
  const release = () => { fs.rmSync(mine, { recursive: true, force: true }); syncDirectory(locks) }
  try {
    let ticket = 1
    for (const name of fs.readdirSync(locks)) {
      if (name !== owner) ticket = Math.max(ticket, (peer(name) || 0) + 1)
    }
    assert(Number.isSafeInteger(ticket), 'Receiver admission ticket overflow')
    write(path.join(mine, 'ticket.json'), ticket)
    for (const name of fs.readdirSync(locks)) {
      if (name === owner) continue
      for (;;) {
        const other = peer(name)
        if (other === null || (other > 0 && (other > ticket || (other === ticket && name > owner)))) break
        pause()
      }
    }
    return release
  } catch (error) { release(); throw error }
}

// Test limits and launch injection are local construction options, not protocol
// fields or inherited environment variables.
export function createReceiver({ home = os.homedir(), quota = QUOTA, jobLimit = 1024,
  uploadLimit = 1024, maxResult = MAX_RESULT, launch = spawn, env = process.env } = {}) {
  function root() {
    return directory(path.join(directory(path.join(home, '.orca-offload')), 'paired'))
  }
  function named(kind, id) {
    assert(typeof id === 'string' && validId.test(id), 'Invalid request ID')
    return path.join(directory(path.join(root(), kind)), id)
  }
  const uploadDir = id => named('uploads', id)
  const receiptPath = id => named('receipts', id)
  function completeUpload(id) {
    const dir = uploadDir(id), meta = read(path.join(dir, 'meta.json')), blob = path.join(dir, 'blob')
    const fd = fs.openSync(blob, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW)
    try { assert(fs.fstatSync(fd).isFile() && fs.fstatSync(fd).size === meta.size, 'Upload is incomplete') }
    finally { fs.closeSync(fd) }
    assert(digest(blob) === meta.sha256, 'Upload checksum mismatch')
    return { blob, meta }
  }
  function accounted() {
    let total = usage(root())
    for (const kind of ['uploads', 'jobs']) {
      const parent = directory(path.join(root(), kind))
      for (const id of fs.readdirSync(parent)) {
        const dir = path.join(parent, id)
        if (kind === 'uploads' && fs.existsSync(path.join(dir, 'meta.json'))) {
          const meta = read(path.join(dir, 'meta.json'))
          const bytes = ['part', 'blob'].reduce((n, file) => n + (fs.existsSync(path.join(dir, file)) ? fs.lstatSync(path.join(dir, file)).size : 0), 0)
          total += Math.max(0, meta.size - bytes)
        } else if (kind === 'jobs') {
          let committed = null
          try { committed = fs.lstatSync(path.join(dir, 'result.json')).size }
          catch (error) { if (error.code !== 'ENOENT') throw error }
          if (committed !== null) {
            // The runner commits result.json once, last, by rename, so its size
            // is final. Charge those bytes again rather than the running
            // reservation: this still covers a result committed between the
            // usage scan and this scan, and lets retained completed jobs
            // (failed, unreleased, or released by receivers before receipts,
            // which kept the job directory) cost what they store.
            total += committed
          } else {
            const spec = fs.existsSync(path.join(dir, 'request.json')) ? read(path.join(dir, 'request.json')) : {}
            total += JOB_OVERHEAD + 6 * (spec.maxResult || MAX_RESULT)
          }
        }
      }
    }
    return total
  }
  const jobReserve = 6 * maxResult + 2 * JOB_OVERHEAD
  const capacity = extra => assert(accounted() + extra <= quota, 'Receiver quota exceeded; release completed jobs or inspect retained state')
  function cleanupReceipt(id, receipt) {
    if (receipt.upload) fs.rmSync(uploadDir(receipt.upload), { recursive: true, force: true })
    const dir = named('jobs', id)
    fs.rmSync(dir, { recursive: true, force: true })
    syncDirectory(path.dirname(dir))
    syncDirectory(directory(path.join(root(), 'uploads')))
  }
  function dispatch(request) {
    assert(request && typeof request === 'object' && request.protocol === 1, 'Unsupported pairing protocol')
    const { op, id } = request
    if (op === 'status') {
      // Read-only and advisory: nothing is reserved, so a concurrent transfer
      // can still take the space before this caller's own begin/run.
      assert(Object.keys(request).every(key => ['protocol', 'op', 'size'].includes(key)), 'Invalid status request')
      const size = request.size === undefined ? READY_UPLOAD : request.size
      assert(Number.isSafeInteger(size) && size >= 0 && size <= MAX_UPLOAD, 'Invalid status upload size')
      // What begin (declared bytes) and then run (result reservation) will ask for.
      const required = size + UPLOAD_OVERHEAD + jobReserve + SPEC_ALLOWANCE
      // Count the state directories a first request would create, so the
      // answer does not shift between two otherwise idle calls.
      for (const kind of ['uploads', 'jobs', 'receipts']) directory(path.join(root(), kind))
      const used = accounted(), free = Math.max(0, quota - used)
      return { sources: loadedSources, quota, used, free, size, required, fits: free >= required }
    }
    if (op === 'begin') {
      assert(Number.isSafeInteger(request.size) && request.size >= 0 && request.size <= MAX_UPLOAD && validHash.test(request.sha256), 'Invalid upload size or checksum')
      const dir = uploadDir(id), meta = { size: request.size, sha256: request.sha256 }
      // Released upload identities cannot be reused: a delayed release must
      // never delete a later job's input under the same name.
      const receipts = directory(path.join(root(), 'receipts'))
      for (const entry of fs.readdirSync(receipts)) {
        if (validId.test(entry)) assert(read(path.join(receipts, entry)).upload !== id, 'Upload was already released')
      }
      if (fs.existsSync(dir)) {
        directory(dir)
        if (fs.existsSync(path.join(dir, 'meta.json'))) {
          assert(JSON.stringify(read(path.join(dir, 'meta.json'))) === JSON.stringify(meta), 'Upload ID collision')
          if (!fs.existsSync(path.join(dir, 'part')) && !fs.existsSync(path.join(dir, 'blob')))
            fs.closeSync(fs.openSync(path.join(dir, 'part'), 'wx', 0o600))
          syncDirectory(dir)
          return { accepted: true }
        }
        // No committed metadata means no chunk or run could have been accepted.
        fs.rmSync(dir, { recursive: true })
      }
      // Reserve declared sizes, not just bytes already received, so concurrent
      // uploads cannot each pass the quota before their first chunk arrives.
      const uploads = path.dirname(dir)
      assert(fs.readdirSync(uploads).length < uploadLimit, 'Receiver upload limit reached')
      capacity(request.size + UPLOAD_OVERHEAD)
      fs.mkdirSync(dir, { mode: 0o700 })
      write(path.join(dir, 'meta.json'), meta)
      fs.closeSync(fs.openSync(path.join(dir, 'part'), 'wx', 0o600))
      syncDirectory(dir)
      syncDirectory(uploads)
      return { accepted: true }
    }
    if (op === 'chunk') {
      const dir = uploadDir(id), meta = read(path.join(dir, 'meta.json'))
      assert(Number.isSafeInteger(request.offset) && request.offset >= 0 && typeof request.hex === 'string'
        && request.hex.length <= CHUNK * 2 && /^(?:[a-f0-9]{2})+$/.test(request.hex), 'Invalid upload chunk')
      const bytes = Buffer.from(request.hex, 'hex')
      assert(request.offset + bytes.length <= meta.size && !fs.existsSync(path.join(dir, 'blob')), 'Upload exceeds declared size or is sealed')
      const fd = fs.openSync(path.join(dir, 'part'), fs.constants.O_RDWR | fs.constants.O_NOFOLLOW)
      try {
        const size = fs.fstatSync(fd).size
        if (request.offset < size) {
          const previous = Buffer.alloc(bytes.length)
          assert(request.offset + bytes.length <= size && fs.readSync(fd, previous, 0, bytes.length, request.offset) === bytes.length && previous.equals(bytes), 'Conflicting repeated chunk')
        } else {
          assert(request.offset === size, 'Out-of-order upload chunk')
          let written = 0
          while (written < bytes.length) written += fs.writeSync(fd, bytes, written, bytes.length - written, request.offset + written)
          fs.fsyncSync(fd)
        }
      } finally { fs.closeSync(fd) }
      return { offset: request.offset + bytes.length }
    }
    if (op === 'seal') {
      const dir = uploadDir(id), meta = read(path.join(dir, 'meta.json'))
      const part = path.join(dir, 'part'), blob = path.join(dir, 'blob')
      const file = fs.existsSync(blob) ? blob : part
      assert(fs.statSync(file).size === meta.size && digest(file) === meta.sha256, 'Upload checksum mismatch')
      if (file === part) { fs.renameSync(part, blob); syncDirectory(dir) }
      return { sha256: meta.sha256 }
    }
    if (op === 'run') {
      validateCall(request.args, request.upload)
      const dir = named('jobs', id)
      const specification = { args: request.args, upload: request.upload || null }
      const receipt = receiptPath(id)
      if (fs.existsSync(receipt)) {
        const saved = read(receipt)
        assert(saved.request === fingerprint(specification), 'Job ID collision')
        cleanupReceipt(id, saved)
        return { job: id }
      }
      if (fs.existsSync(dir)) {
        directory(dir)
        if (fs.existsSync(path.join(dir, 'request.json'))) {
          assert(fingerprint(read(path.join(dir, 'request.json'))) === fingerprint(specification), 'Job ID collision')
          return { job: id }
        }
        assert(!fs.existsSync(path.join(dir, 'started')), 'Job state is uncertain; inspect before retrying')
        fs.rmSync(dir, { recursive: true })
      }
      const upload = request.upload ? completeUpload(request.upload) : null
      if (request.args[0] === '_receive') assert(upload.meta.sha256 === request.args[4], 'Transfer checksum differs from upload')
      if (upload) {
        const claim = path.join(uploadDir(request.upload), 'job')
        if (fs.existsSync(claim)) {
          const owner = fs.readFileSync(claim, 'utf8')
          // Repair legacy claim-before-commit state only without a durable job.
          if (!fs.existsSync(named('jobs', owner)) && !fs.existsSync(receiptPath(owner))) fs.unlinkSync(claim)
          else assert(owner === id, 'Upload already belongs to another job')
        }
        for (const other of fs.readdirSync(path.dirname(dir))) {
          const spec = path.join(path.dirname(dir), other, 'request.json')
          if (fs.existsSync(spec)) assert(read(spec).upload !== request.upload, 'Upload already belongs to another job')
        }
      }
      assert(fs.readdirSync(path.dirname(dir)).length < jobLimit, 'Receiver job limit reached; release completed jobs')
      capacity(jobReserve + Buffer.byteLength(JSON.stringify(specification)))
      fs.mkdirSync(dir, { mode: 0o700 })
      write(path.join(dir, 'request.json'), { ...specification, maxResult })
      syncDirectory(path.dirname(dir))
      if (upload) {
        const claim = path.join(uploadDir(request.upload), 'job')
        if (!fs.existsSync(claim)) {
          const fd = fs.openSync(claim, 'wx', 0o600)
          try { fs.writeFileSync(fd, id); fs.fsyncSync(fd) } finally { fs.closeSync(fd) }
          syncDirectory(path.dirname(claim))
        }
      }
      // A separate runner records completion even if Orca restarts the plugin.
      // Once request.json is committed, repeated requests NEVER launch it again.
      const failed = error => write(path.join(dir, 'result.json'), { ok: false, error: `Runner failed to start: ${String(error.message).slice(0, 2048)}` })
      try {
        const child = launch(process.execPath, [fileURLToPath(new URL('./runner.mjs', import.meta.url)), dir], {
          cwd: home, env: { ...cleanEnvironment(env), HOME: home, ELECTRON_RUN_AS_NODE: '1' }, detached: true, stdio: 'ignore'
        })
        child.on('error', failed)
        child.unref()
      } catch (error) { failed(error) }
      return { job: id }
    }
    if (op === 'poll') {
      if (fs.existsSync(receiptPath(id))) return { done: true, ok: true, released: true }
      const dir = named('jobs', id)
      assert(fs.existsSync(path.join(dir, 'request.json')), 'Unknown job')
      const result = path.join(dir, 'result.json')
      return fs.existsSync(result) ? { done: true, ...read(result) } : { done: false }
    }
    if (op === 'release') {
      if (fs.existsSync(receiptPath(id))) {
        cleanupReceipt(id, read(receiptPath(id)))
        return { released: true }
      }
      const dir = named('jobs', id), result = read(path.join(dir, 'result.json'))
      assert(result.ok === true, 'Keep failed job state for inspection')
      const spec = read(path.join(dir, 'request.json'))
      const receipt = { request: fingerprint(spec), upload: spec.upload || null }
      // Commit replay protection BEFORE deleting request, result, or upload.
      write(receiptPath(id), receipt)
      cleanupReceipt(id, receipt)
      return { released: true }
    }
    throw new Error('Unknown receiver operation')
  }
  return request => {
    const release = acquireAdmission(root())
    try { return dispatch(request) } finally { release() }
  }
}
export function dispatch(request) { return createReceiver()(request) }
