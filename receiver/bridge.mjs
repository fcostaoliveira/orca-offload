// This is reached through Orca's authenticated plugin request bridge, never a
// network listener of our own. No caller-supplied executable or shell commands.
import * as fs from 'node:fs'
import path from 'node:path'
import { BlockList, isIP } from 'node:net'
import { startPull } from './pull.mjs'
import os from 'node:os'
import { createHash, randomBytes, randomUUID } from 'node:crypto'
import { spawn, spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'

// A second plugin process can fence a writer through meta.json, while its
// owner can also close the socket immediately.
const activeSockets = new Map()
const loopback = new BlockList()
loopback.addSubnet('127.0.0.0', 8, 'ipv4')
loopback.addAddress('::1', 'ipv6')
const blocked = new BlockList()
blocked.addSubnet('0.0.0.0', 8, 'ipv4')
blocked.addSubnet('169.254.0.0', 16, 'ipv4')
blocked.addSubnet('224.0.0.0', 4, 'ipv4')
blocked.addAddress('255.255.255.255', 'ipv4')
// Deprecated IPv4-compatible literals can alias special IPv4 endpoints.
blocked.addSubnet('::', 96, 'ipv6')
blocked.addSubnet('fe80::', 10, 'ipv6')
blocked.addSubnet('ff00::', 8, 'ipv6')

function allowedPullHost(host, allowLoopback) {
  if (typeof host !== 'string' || host.includes('%')) return false
  const version = isIP(host)
  if (!version) return false
  const family = version === 4 ? 'ipv4' : 'ipv6'
  // BlockList also matches IPv4 subnets against IPv4-mapped IPv6 literals.
  if (loopback.check(host, family)) return allowLoopback
  return !blocked.check(host, family)
}
function livePull({ pull }) {
  if (pull?.phase !== 'running') return false
  return pull.pid === process.pid ? activeSockets.has(pull.lease) : processGone(pull.pid, pull.start) !== true
}

export const MAX_UPLOAD = 512 * 1024 * 1024
export const CHUNK = 32 * 1024
// 60 KiB of base64 leaves space for the request envelope in a 64 KiB lane.
export const BLOCK = 45 * 1024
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
// Size and digest come from one descriptor that never follows a link, so the
// bytes checked are the bytes of the regular file at this name.
function matches(p, meta) {
  let fd
  try { fd = fs.openSync(p, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW) }
  catch (error) {
    assert(error.code !== 'ELOOP' && error.code !== 'EMLINK', 'Upload is not a regular file')
    throw error
  }
  try {
    const stat = fs.fstatSync(fd)
    assert(stat.isFile(), 'Upload is not a regular file')
    assert(meta.received === undefined || /^f*$/.test(meta.received), 'Upload has missing chunks')
    if (stat.size !== meta.size) return false
    const hash = createHash('sha256'), buf = Buffer.alloc(CHUNK)
    let n
    while ((n = fs.readSync(fd, buf)) > 0) hash.update(buf.subarray(0, n))
    return hash.digest('hex') === meta.sha256
  } finally { fs.closeSync(fd) }
}

// A PID alone does not name a process: the number is reused after a reboot and,
// eventually, within one boot. Pair it with a token for when the process
// started. null means this platform could not tell.
let bootId
function startToken(pid) {
  try {
    if (process.platform === 'linux') {
      // Field 22 is the start time in clock ticks since boot; the per-boot ID
      // keeps equal tick counts of different boots apart. The command name may
      // contain spaces and parentheses, so split after its closing one.
      const stat = fs.readFileSync(`/proc/${pid}/stat`, 'utf8')
      const ticks = stat.slice(stat.lastIndexOf(')') + 2).split(' ')[19]
      if (!/^[0-9]+$/.test(ticks || '')) return null
      bootId ??= fs.readFileSync('/proc/sys/kernel/random/boot_id', 'utf8').trim()
      return createHash('sha256').update(`${bootId}:${ticks}`).digest('hex').slice(0, 16)
    }
    const ps = spawnSync('/bin/ps', ['-o', 'lstart=', '-p', String(pid)],
      { encoding: 'utf8', timeout: 2000, env: { LC_ALL: 'C', TZ: 'UTC' } })
    if (ps.error) return null
    const started = (ps.stdout || '').trim()
    if (ps.status !== 0 || !started) return ps.status === 1 && !started ? false : null
    return createHash('sha256').update(`lstart:${started}`).digest('hex').slice(0, 16)
  } catch (error) {
    return ['ENOENT', 'ESRCH'].includes(error.code) ? false : null
  }
}
let ownToken
export function processIdentity() {
  if (ownToken === undefined) ownToken = startToken(process.pid) || null
  return ownToken
}
// true: that process is gone. false: it is running. null: the PID is in use
// but nothing shows whether by the same process.
export function processGone(pid, token) {
  try { process.kill(pid, 0) }
  catch (error) {
    // EPERM: the PID now belongs to another account. Everything that shares
    // this private state runs as its owner, so the recorded process is gone.
    if (error.code === 'ESRCH' || error.code === 'EPERM') return true
    throw error
  }
  if (!token) return null
  const actual = startToken(pid)
  if (actual === false) return true
  return actual === null ? null : actual !== token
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
  const counts = { '--revision': 1, '_repos': 1, '_paired-doctor': 1, '_agent-doctor': 2, '_base': 4, '_probe': 1, '_receive': 5, '_abandon-transfer': 3, '_clone': 3 }
  assert(Object.hasOwn(counts, args[0]) && args.length === counts[args[0]], 'Helper operation is not allowed')
  if (args[0] === '_agent-doctor') assert(['codex', 'claude', 'mistral-vibe'].includes(args[1]), 'Unsupported agent')
  // The helper validates the origin and location fully; refuse option-like
  // arguments here as well.
  // Mirrors valid_relative in src/clone.rs, including the autoloaded directories.
  if (args[0] === '_clone') {
    const parts = args[2].split('/'), lower = parts.map(n => n.toLowerCase())
    assert(!args[1].startsWith('-') && /^[A-Za-z0-9][A-Za-z0-9._ \/-]{0,1023}$/.test(args[2]) &&
      !parts.some(n => n === '' || !/^[A-Za-z0-9]/.test(n)) &&
      !lower.some(n => ['bin', 'sbin'].includes(n)) &&
      !['bin', 'sbin', 'library', 'applications', 'system'].includes(lower[0]), 'Invalid clone request')
  }
  if (args[0] === '_abandon-transfer') assert(validId.test(args[1]) && ['check', 'commit'].includes(args[2]), 'Invalid transfer identity')
  assert(Boolean(input) === ['_probe', '_receive'].includes(args[0]), 'Unexpected or missing input upload')
  if (input != null) assert(typeof input === 'string' && validId.test(input), 'Invalid upload ID')
  if (args[0] === '_receive') assert(validId.test(args[1]) && /^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$/.test(args[2]) && validHash.test(args[4]), 'Invalid transfer identity')
}

// The source reads a poll reply through a pipe bounded at 8 MiB (OUTPUT_LIMIT
// in src/rpc.rs). JSON escaping can turn each byte into six, so a larger
// result could be stored here and never be read there.
export const MAX_RESULT = 1024 * 1024
// The source gives each request 10 s (--timeout-ms in src/pairing.rs). Give up
// waiting for admission first, so it receives the busy message and not a
// transport timeout.
export const ADMISSION_TIMEOUT_MS = 7000
const ADMISSION_BUSY = 'Receiver admission busy; retry after the active request finishes'
const MAX_JOB_WAIT_MS = 4000
const inlineReleaseAllowed = new Set(['_paired-doctor', '_repos', '_agent-doctor', '_base', '_probe'])
// A runner starts within milliseconds of its launch.
const START_GRACE_MS = 60 * 1000
// An upload in progress is written every few seconds. A day also covers a
// source that slept in the middle of one.
const UPLOAD_IDLE_MS = 24 * 60 * 60 * 1000
const RUNNER_LOST = 'Runner exited without recording a result; the helper may or may not have finished. Inspect remote state before retrying.'
const RUNNER_NEVER_STARTED = 'Runner did not start, so the helper was not run. It is safe to retry.'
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
  for (const name of ['bridge.mjs', 'pull.mjs', 'runner.mjs', 'worker.ts']) {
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
// on Linux or macOS.
//
// A ticket directory is named PID-UUID-START. START identifies the process that
// holds the PID (see startToken), so a ticket left by a process that died is
// recognized even after its PID was reused. Tickets without START come from
// earlier receivers or platforms that cannot tell; those are trusted while
// their PID is in use, unless they predate this boot.
const ticketName = /^([1-9][0-9]*)-[a-f0-9-]{36}(?:-([a-f0-9]{16}))?$/
export function acquireAdmission(root, timeoutMs = ADMISSION_TIMEOUT_MS) {
  const locks = directory(path.join(root, '.admission'))
  const token = processIdentity()
  const owner = `${process.pid}-${randomUUID()}${token ? `-${token}` : ''}`, mine = path.join(locks, owner)
  const started = performance.now(), sleeper = new Int32Array(new SharedArrayBuffer(4))
  const pause = () => {
    assert(performance.now() - started < timeoutMs, ADMISSION_BUSY)
    Atomics.wait(sleeper, 0, 0, 5)
  }
  function peer(name) {
    // Only ticket directories contend. A stray file, such as a .DS_Store left
    // by browsing here, is nobody's ticket and must not block requests.
    const parsed = ticketName.exec(name)
    if (!parsed) return null
    const dir = path.join(locks, name)
    try {
      let gone = processGone(Number(parsed[1]), parsed[2])
      // No process survives a reboot. The clock is consulted only when the
      // start token cannot decide.
      if (gone === null) gone = fs.lstatSync(dir).mtimeMs < Date.now() - os.uptime() * 1000 - 5000
      if (gone) {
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
      if (error instanceof SyntaxError) return 0 // incomplete publication is still choosing
      if (error.code === 'ENOENT') return null // contender finished meanwhile
      throw error
    }
  }
  fs.mkdirSync(mine, { mode: 0o700 })
  const release = () => fs.rmSync(mine, { recursive: true, force: true })
  try {
    let ticket = 1
    for (const name of fs.readdirSync(locks)) {
      if (name !== owner) ticket = Math.max(ticket, (peer(name) || 0) + 1)
    }
    assert(Number.isSafeInteger(ticket), 'Receiver admission ticket overflow')
    // Only live processes contend. Rename publishes a complete ticket to them;
    // a reboot kills its owner regardless of which directory entries survive.
    // Upload data, coverage and job receipts still require durable writes.
    const draft = path.join(mine, 'choosing')
    fs.writeFileSync(draft, JSON.stringify(ticket), { flag: 'wx', mode: 0o600 })
    fs.renameSync(draft, path.join(mine, 'ticket.json'))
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
  uploadLimit = 1024, maxResult = MAX_RESULT, launch = spawn, env = process.env,
  startGraceMs = START_GRACE_MS, uploadIdleMs = UPLOAD_IDLE_MS, now = Date.now, allowLoopback = false } = {}) {
  function root() {
    return directory(path.join(directory(path.join(home, '.orca-offload')), 'paired'))
  }
  function named(kind, id) {
    assert(typeof id === 'string' && validId.test(id), 'Invalid request ID')
    return path.join(directory(path.join(root(), kind)), id)
  }
  const uploadDir = id => named('uploads', id)
  // An upload's metadata is committed by `begin` and removed only with the
  // upload: by its job's release, by discard, or by the idle expiry. The
  // source words its retry decision on this message.
  function uploadMeta(id) {
    try { return read(path.join(uploadDir(id), 'meta.json')) }
    catch (error) {
      assert(error.code !== 'ENOENT', 'Upload not found: it expired after 24 h idle, was discarded, or was never begun; start the transfer again')
      throw error
    }
  }
  const receiptPath = id => named('receipts', id)
  function completeUpload(id) {
    const dir = uploadDir(id), meta = uploadMeta(id), blob = path.join(dir, 'blob')
    assert(matches(blob, meta), 'Upload is incomplete or its checksum differs')
    return { blob, meta }
  }
  // Create `name` with its content in one step, failing if it exists. Whoever
  // creates a job's `started` owns the job: a runner, or the expiry below.
  function claim(file, value) {
    const tmp = `${file}.${process.pid}.tmp`
    fs.rmSync(tmp, { force: true })
    const fd = fs.openSync(tmp, 'wx', 0o600)
    try { fs.writeFileSync(fd, JSON.stringify(value)); fs.fsyncSync(fd) } finally { fs.closeSync(fd) }
    try { fs.linkSync(tmp, file); return true }
    catch (error) { if (error.code === 'EEXIST') return false; throw error }
    finally { fs.rmSync(tmp, { force: true }) }
  }
  // Give a job that can no longer produce a result a failed one, so it stops
  // holding a running reservation and its caller stops waiting. Only a job
  // whose runner is provably gone, or never began, is touched.
  function settle(dir) {
    const result = path.join(dir, 'result.json'), spec = path.join(dir, 'request.json')
    if (fs.existsSync(result) || !fs.existsSync(spec)) return false
    const started = path.join(dir, 'started')
    let text
    try { text = fs.readFileSync(started, 'utf8') }
    catch (error) { if (error.code !== 'ENOENT') throw error }
    if (text === undefined) {
      if (now() - fs.lstatSync(spec).mtimeMs < startGraceMs) return false
      // Taking `started` first means a runner that begins late finds the job
      // owned and exits without running the helper.
      if (!claim(started, { expired: true })) return false
      syncDirectory(dir)
      write(result, { ok: false, error: RUNNER_NEVER_STARTED })
      return true
    }
    let owner
    try { owner = JSON.parse(text) } catch { return false } // written by an earlier runner: unknown
    if (owner?.expired === true) { write(result, { ok: false, error: RUNNER_NEVER_STARTED }); return true }
    if (!Number.isSafeInteger(owner?.pid) || owner.pid <= 0 || typeof owner.start !== 'string') return false
    // Decide that the runner is gone before looking again for its result: a
    // dead process cannot commit one afterwards.
    if (processGone(owner.pid, owner.start) !== true || fs.existsSync(result)) return false
    write(result, { ok: false, error: RUNNER_LOST })
    return true
  }
  // Replay protection for a released job. A failure keeps its outcome and the
  // start of its error, so a later poll neither reports success nor loses why.
  const receiptFor = (spec, result) => ({ request: fingerprint(spec), upload: spec.upload || null,
    ...(result.ok === true ? {} : { failed: true, error: String(result.error || '').slice(0, 2048) }) })
  // Before admitting new work, stop charging for work that cannot continue.
  function reclaim() {
    const jobs = directory(path.join(root(), 'jobs')), uploads = directory(path.join(root(), 'uploads'))
    const referenced = new Set()
    for (const name of fs.readdirSync(jobs)) {
      if (!validId.test(name)) continue
      const dir = path.join(jobs, name), spec = path.join(dir, 'request.json'), result = path.join(dir, 'result.json')
      const settled = settle(dir)
      if (!fs.existsSync(spec)) continue
      // A source polls a job for at most half an hour and never returns to it:
      // a retry or an abandon uses a new job. A result nobody collected for a
      // day is released here, with its upload, as the source would have done.
      if (!settled && fs.existsSync(result) && now() - fs.lstatSync(result).mtimeMs >= uploadIdleMs) {
        const receipt = receiptFor(read(spec), read(result))
        write(receiptPath(name), receipt)
        cleanupReceipt(name, receipt)
        continue
      }
      referenced.add(read(spec).upload)
    }
    let removed = false
    for (const name of fs.readdirSync(uploads)) {
      if (!validId.test(name) || referenced.has(name)) continue
      // An upload belongs to its job once one names it. Without a job, the
      // source that began it either continues writing or has given up.
      const dir = path.join(uploads, name)
      let newest = 0
      for (const file of ['.', 'meta.json', 'part', 'blocks', 'blob']) {
        try { newest = Math.max(newest, fs.lstatSync(path.join(dir, file)).mtimeMs) }
        catch (error) { if (error.code !== 'ENOENT') throw error }
      }
      if (now() - newest < uploadIdleMs) continue
      if (fs.existsSync(path.join(dir, 'meta.json')) && livePull(uploadMeta(name))) continue
      fs.rmSync(dir, { recursive: true, force: true })
      removed = true
    }
    if (removed) syncDirectory(uploads)
  }
  function accounted() {
    let total = usage(root())
    for (const kind of ['uploads', 'jobs']) {
      const parent = directory(path.join(root(), kind))
      for (const id of fs.readdirSync(parent)) {
        const dir = path.join(parent, id)
        if (kind === 'uploads' && fs.existsSync(path.join(dir, 'meta.json'))) {
          const meta = read(path.join(dir, 'meta.json'))
          const bytes = ['part', 'blocks', 'blob'].reduce((n, file) => n + (fs.existsSync(path.join(dir, file)) ? fs.lstatSync(path.join(dir, file)).size : 0), 0)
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
  // Every frame and cancellation takes the same admission lock as chunk and
  // seal, including across Orca profiles. A process losing its lease cannot
  // write through an old descriptor after another process returns from cancel.
  function withPull(id, lease, operation) {
    const release = acquireAdmission(root())
    try {
      const meta = uploadMeta(id)
      assert(meta.pull?.lease === lease && meta.pull.phase === 'running', 'Direct pull was stopped')
      operation(meta, uploadDir(id))
    } finally { release() }
  }
  function pull(request) {
    const { id, attempt, host, port } = request
    assert(typeof attempt === 'string' && validId.test(attempt) && allowedPullHost(host, allowLoopback) &&
      Number.isInteger(port) && port > 1023 && port <= 65535, 'Invalid pull endpoint or attempt')
    const dir = uploadDir(id), meta = uploadMeta(id)
    assert(!meta.pull && meta.received !== undefined && !fs.existsSync(path.join(dir, 'blocks')) &&
      !fs.existsSync(path.join(dir, 'blob')), 'Upload already has a writer or is sealed')
    const part = path.join(dir, 'part'), stat = fs.lstatSync(part)
    assert(stat.isFile() && stat.size === 0, 'Pull requires a new regular upload')
    const start = processIdentity()
    assert(typeof start === 'string', 'Cannot identify direct writer')
    const key = randomBytes(32), lease = randomUUID()
    meta.pull = { attempt, lease, pid: process.pid, start, phase: 'running', confirmed: 0 }
    write(path.join(dir, 'meta.json'), meta)
    const persist = (current, phase) => {
      current.pull.phase = phase
      write(path.join(dir, 'meta.json'), current)
    }
    const stop = startPull({ id, attempt, host, port, size: meta.size }, key,
      (offset, bytes) => withPull(id, lease, current => {
        assert(offset === current.pull.confirmed && offset + bytes.length <= current.size, 'Invalid direct frame position')
        const fd = fs.openSync(part, fs.constants.O_RDWR | fs.constants.O_NOFOLLOW)
        try {
          const stat = fs.fstatSync(fd)
          assert(stat.isFile() && stat.size === offset, 'Direct upload changed')
          let written = 0
          while (written < bytes.length) written += fs.writeSync(fd, bytes, written, bytes.length - written, offset + written)
          fs.fsyncSync(fd)
        } finally { fs.closeSync(fd) }
        const end = offset + bytes.length, map = Buffer.from(current.received, 'hex')
        for (let block = offset / BLOCK; block < Math.ceil(end / BLOCK); block++) map[block >> 3] |= 1 << (block % 8)
        current.received = map.toString('hex')
        current.pull.confirmed = end
        write(path.join(dir, 'meta.json'), current)
      }),
      () => withPull(id, lease, current => persist(current, 'done')),
      () => {
        activeSockets.delete(lease)
        // Cancel or release may already have fenced this attempt.
        withPull(id, lease, current => persist(current, 'stopped'))
      })
    activeSockets.set(lease, stop)
    return { key: key.toString('hex') }
  }
  function cancelPull(id, attempt) {
    assert(typeof attempt === 'string' && validId.test(attempt), 'Invalid pull attempt')
    const meta = uploadMeta(id), dir = uploadDir(id)
    if (meta.pull) assert(meta.pull.attempt === attempt, 'Different direct pull owns the upload')
    if (fs.existsSync(path.join(dir, 'blob'))) return { confirmed: meta.size }
    if (!meta.pull) {
      // The cancelled start request can arrive late, even after this reply.
      meta.pull = { attempt, phase: 'chunks', confirmed: 0 }
      write(path.join(dir, 'meta.json'), meta)
      return { confirmed: 0 }
    }
    const confirmed = meta.pull.confirmed
    if (meta.pull.phase === 'chunks') return { confirmed }
    activeSockets.get(meta.pull.lease)?.()
    // A worker can die after writing bytes but before committing coverage.
    // Keep only the durable prefix. Rename before publishing permission to
    // write chunks; a replay after either rename or metadata commit is safe.
    const part = path.join(dir, 'part'), blocks = path.join(dir, 'blocks')
    if (!fs.existsSync(blocks)) {
      const fd = fs.openSync(part, fs.constants.O_RDWR | fs.constants.O_NOFOLLOW)
      try {
        const stat = fs.fstatSync(fd)
        assert(stat.isFile() && stat.size >= confirmed, 'Missing confirmed direct upload bytes')
        fs.ftruncateSync(fd, confirmed)
        fs.fsyncSync(fd)
      } finally { fs.closeSync(fd) }
      if (confirmed) fs.renameSync(part, blocks)
    }
    meta.pull.phase = 'chunks'
    write(path.join(dir, 'meta.json'), meta)
    return { confirmed }
  }
  function poll(id) {
    if (fs.existsSync(receiptPath(id))) {
      const receipt = read(receiptPath(id))
      return receipt.failed === true
        ? { done: true, ok: false, released: true, error: receipt.error || 'Job failed and its state was released.' }
        : { done: true, ok: true, released: true }
    }
    const dir = named('jobs', id)
    assert(fs.existsSync(path.join(dir, 'request.json')), 'Unknown job')
    settle(dir)
    const result = path.join(dir, 'result.json')
    return fs.existsSync(result) ? { done: true, ...read(result) } : { done: false }
  }
  function releaseFinished(id, spec, result) {
    const receipt = receiptFor(spec, result)
    // Commit replay protection BEFORE deleting request, result, or upload.
    write(receiptPath(id), receipt)
    cleanupReceipt(id, receipt)
  }
  // The runner publishes result.json by rename. Only observe its existence
  // outside admission. Read the result and optionally release it under one lock.
  async function waitForResult(request, deadline, pending) {
    const { id, op } = request
    const base = root()
    const result = path.join(base, 'jobs', id, 'result.json'), receipt = path.join(base, 'receipts', id)
    while (performance.now() < deadline) {
      if (fs.existsSync(result) || fs.existsSync(receipt)) {
        let unlock
        // A waiter with a published result must still yield to other callbacks
        // while another process owns admission.
        try { unlock = acquireAdmission(base, 0) }
        catch (error) { if (error.message !== ADMISSION_BUSY) throw error }
        if (unlock) {
          try {
            const outcome = poll(id)
            if (op === 'poll') return outcome
            if (request.releaseInline && outcome.ok && !outcome.released) {
              // If cleanup fails, the source still gets stdout and retries the
              // ordinary idempotent release, including a partially written receipt.
              try {
                releaseFinished(id, request, outcome)
                outcome.released = true
              } catch { /* Leave explicit release to the source. */ }
            }
            return { ...pending, result: outcome }
          } finally { unlock() }
        }
      }
      await new Promise(resolve => setTimeout(resolve, Math.min(40, deadline - performance.now())))
    }
    return pending
  }
  function dispatch(request, started) {
    assert(request && typeof request === 'object' && request.protocol === 1, 'Unsupported pairing protocol')
    const { op, id } = request
    const fields = (...allowed) => Object.keys(request).every(key => key === 'protocol' || key === 'op' || allowed.includes(key))
    if (op === 'run' || op === 'poll') {
      assert(request.waitMs === undefined || (Number.isSafeInteger(request.waitMs) &&
        request.waitMs > 0 && request.waitMs <= MAX_JOB_WAIT_MS), 'Invalid job wait')
    }
    if (op === 'status') {
      // Read-only and advisory: nothing is reserved, so a concurrent transfer
      // can still take the space before this caller's own begin/run.
      assert(fields('size'), 'Invalid status request')
      const size = request.size === undefined ? READY_UPLOAD : request.size
      assert(Number.isSafeInteger(size) && size >= 0 && size <= MAX_UPLOAD, 'Invalid status upload size')
      // What begin (declared bytes) and then run (result reservation) will ask for.
      const required = size + UPLOAD_OVERHEAD + jobReserve + SPEC_ALLOWANCE
      // Count the state directories a first request would create, so the
      // answer does not shift between two otherwise idle calls.
      for (const kind of ['uploads', 'jobs', 'receipts']) directory(path.join(root(), kind))
      reclaim()
      const used = accounted(), free = Math.max(0, quota - used)
      return { jobWait: 1, sources: loadedSources, quota, used, free, size, required, fits: free >= required }
    }
    if (op === 'begin') {
      assert(fields('id', 'size', 'sha256') &&
        Number.isSafeInteger(request.size) && request.size >= 0 && request.size <= MAX_UPLOAD &&
        typeof request.sha256 === 'string' && validHash.test(request.sha256), 'Invalid upload size or checksum')
      const dir = uploadDir(id)
      const accepted = meta => meta.received === undefined ? { accepted: true } : { accepted: true, base64Block: BLOCK, directPull: 2 }
      // Released upload identities cannot be reused: a delayed release must
      // never delete a later job's input under the same name.
      const receipts = directory(path.join(root(), 'receipts'))
      for (const entry of fs.readdirSync(receipts)) {
        if (validId.test(entry)) assert(read(path.join(receipts, entry)).upload !== id, 'Upload was already released')
      }
      if (fs.existsSync(dir)) {
        directory(dir)
        if (fs.existsSync(path.join(dir, 'meta.json'))) {
          const meta = uploadMeta(id)
          assert(meta.size === request.size && meta.sha256 === request.sha256, 'Upload ID collision')
          if (!['part', 'blocks', 'blob'].some(name => fs.existsSync(path.join(dir, name))))
            fs.closeSync(fs.openSync(path.join(dir, 'part'), 'wx', 0o600))
          syncDirectory(dir)
          return accepted(meta)
        }
        // No committed metadata means no chunk or run could have been accepted.
        fs.rmSync(dir, { recursive: true })
      }
      // Reserve declared sizes, not just bytes already received, so concurrent
      // uploads cannot each pass the quota before their first chunk arrives.
      const uploads = path.dirname(dir)
      reclaim()
      assert(fs.readdirSync(uploads).length < uploadLimit, 'Receiver upload limit reached')
      capacity(request.size + UPLOAD_OVERHEAD)
      fs.mkdirSync(dir, { mode: 0o700 })
      // A fixed bitmap reserves all coverage metadata at begin (under 3 KiB even
      // at 512 MiB). Its padding bits start set, so seal can check every byte.
      const blocks = Math.ceil(request.size / BLOCK), map = Buffer.alloc(Math.ceil(blocks / 8))
      if (blocks % 8) map[map.length - 1] = 0xff << (blocks % 8)
      const meta = { size: request.size, sha256: request.sha256, received: map.toString('hex') }
      write(path.join(dir, 'meta.json'), meta)
      fs.closeSync(fs.openSync(path.join(dir, 'part'), 'wx', 0o600))
      syncDirectory(dir)
      syncDirectory(uploads)
      return accepted(meta)
    }
    if (op === 'pull') {
      assert(fields('id', 'attempt', 'host', 'port'), 'Invalid pull request')
      return pull(request)
    }
    if (op === 'cancelPull') {
      assert(fields('id', 'attempt'), 'Invalid cancel request')
      return cancelPull(id, request.attempt)
    }
    if (op === 'chunk') {
      const dir = uploadDir(id), meta = uploadMeta(id)
      assert(!meta.pull || meta.pull.phase === 'chunks', 'Direct pull owns upload; cancel it before sending chunks')
      const indexed = Object.hasOwn(request, 'base64'), field = indexed ? 'base64' : 'hex'
      assert(fields('id', 'offset', field) &&
        Number.isSafeInteger(request.offset) && request.offset >= 0 && typeof request[field] === 'string', 'Invalid upload chunk')
      let bytes
      if (indexed) {
        assert(meta.received !== undefined && request.offset % BLOCK === 0 &&
          request.base64.length > 0 && request.base64.length <= BLOCK * 4 / 3, 'Invalid base64 chunk')
        bytes = Buffer.from(request.base64, 'base64')
        // Buffer.from accepts malformed padding, whitespace and URL-safe symbols.
        assert(bytes.toString('base64') === request.base64 && bytes.length === Math.min(BLOCK, meta.size - request.offset),
          'Invalid base64 chunk encoding or length')
      } else {
        assert(request.hex.length <= CHUNK * 2 && /^(?:[a-f0-9]{2})+$/.test(request.hex), 'Invalid upload chunk')
        bytes = Buffer.from(request.hex, 'hex')
      }
      assert(request.offset + bytes.length <= meta.size && !fs.existsSync(path.join(dir, 'blob')), 'Upload exceeds declared size or is sealed')
      const part = path.join(dir, 'part'), blocks = path.join(dir, 'blocks')
      // A receiver from before indexed uploads must never see a sparse 'part'
      // it could mistake for a complete (possibly all-zero) legacy payload.
      if (indexed && !fs.existsSync(blocks)) {
        fs.renameSync(part, blocks)
        syncDirectory(dir)
      }
      assert(indexed || !fs.existsSync(blocks), 'Cannot mix chunk formats')
      const fd = fs.openSync(indexed ? blocks : part, fs.constants.O_RDWR | fs.constants.O_NOFOLLOW)
      try {
        const stat = fs.fstatSync(fd)
        assert(stat.isFile(), 'Upload is not a regular file')
        const block = request.offset / BLOCK
        const map = indexed ? Buffer.from(meta.received, 'hex') : null
        const bit = 1 << (block % 8)
        if (!indexed && meta.received !== undefined) {
          // A legacy writer chooses append-only mode before its first byte.
          assert(stat.size === 0, 'Cannot mix chunk formats')
          assert(request.offset === 0, 'Out-of-order upload chunk')
          delete meta.received
          write(path.join(dir, 'meta.json'), meta)
        }
        const repeated = indexed ? (map[Math.floor(block / 8)] & bit) !== 0 : request.offset < stat.size
        if (repeated) {
          const previous = Buffer.alloc(bytes.length)
          assert(request.offset + bytes.length <= stat.size && fs.readSync(fd, previous, 0, bytes.length, request.offset) === bytes.length && previous.equals(bytes), 'Conflicting repeated chunk')
          // A previous reply may have been lost between rename and directory sync.
          if (indexed) syncDirectory(dir)
        } else {
          assert(indexed || request.offset === stat.size, 'Out-of-order upload chunk')
          let written = 0
          while (written < bytes.length) written += fs.writeSync(fd, bytes, written, bytes.length - written, request.offset + written)
          fs.fsyncSync(fd)
          if (indexed) {
            // Admission serializes the data and bitmap updates across workers.
            // Publish coverage only after the bytes are durable.
            map[Math.floor(block / 8)] |= bit
            meta.received = map.toString('hex')
            write(path.join(dir, 'meta.json'), meta)
          }
        }
      } finally { fs.closeSync(fd) }
      return { offset: request.offset + bytes.length }
    }
    if (op === 'seal') {
      assert(fields('id'), 'Invalid seal request')
      const dir = uploadDir(id), meta = uploadMeta(id)
      assert(!meta.pull || ['done', 'chunks'].includes(meta.pull.phase), 'Direct pull is unfinished')
      const part = path.join(dir, 'part'), blob = path.join(dir, 'blob')
      const blocks = path.join(dir, 'blocks')
      const file = fs.existsSync(blob) ? blob : fs.existsSync(blocks) ? blocks : part
      assert(matches(file, meta), 'Upload checksum mismatch')
      if (file !== blob) fs.renameSync(file, blob)
      syncDirectory(dir)
      return { sha256: meta.sha256, jobWait: 1 }
    }
    if (op === 'discard') {
      assert(fields('id'), 'Invalid discard request')
      // The source gave up on an upload. Only one that no job names can go:
      // a job's input is released with that job.
      const dir = uploadDir(id), jobs = directory(path.join(root(), 'jobs'))
      for (const other of fs.readdirSync(jobs)) {
        const spec = path.join(jobs, other, 'request.json')
        if (fs.existsSync(spec)) assert(read(spec).upload !== id, 'Upload belongs to a job; release that job instead')
      }
      // Releasing this directory under admission fences every frame callback,
      // including a writer owned by another process. Close our own socket now.
      if (fs.existsSync(path.join(dir, 'meta.json'))) activeSockets.get(uploadMeta(id).pull?.lease)?.()
      fs.rmSync(dir, { recursive: true, force: true })
      syncDirectory(path.dirname(dir))
      return { discarded: true }
    }
    if (op === 'run') {
      assert(fields('id', 'args', 'upload', 'waitMs', 'releaseInline'), 'Invalid run request')
      validateCall(request.args, request.upload)
      assert(request.releaseInline === undefined || (request.releaseInline === true && request.waitMs &&
        inlineReleaseAllowed.has(request.args[0])), 'Invalid inline release')
      const ack = { job: id, jobWait: 1 }
      const dir = named('jobs', id)
      const specification = { args: request.args, upload: request.upload || null }
      const receipt = receiptPath(id)
      if (fs.existsSync(receipt)) {
        const saved = read(receipt)
        assert(saved.request === fingerprint(specification), 'Job ID collision')
        cleanupReceipt(id, saved)
        return ack
      }
      if (fs.existsSync(dir)) {
        directory(dir)
        if (fs.existsSync(path.join(dir, 'request.json'))) {
          assert(fingerprint(read(path.join(dir, 'request.json'))) === fingerprint(specification), 'Job ID collision')
          return ack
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
      reclaim()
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
      // Only the original submission may release its own inline result. A
      // replay cannot change the collection policy of an already committed job.
      return request.waitMs ? () => waitForResult(request, started + request.waitMs, ack) : ack
    }
    if (op === 'poll') {
      assert(fields('id', 'waitMs'), 'Invalid poll request')
      const outcome = poll(id)
      return !outcome.done && request.waitMs
        ? () => waitForResult(request, started + request.waitMs, outcome) : outcome
    }
    if (op === 'release') {
      assert(fields('id', 'failed') && (request.failed === undefined || typeof request.failed === 'boolean'), 'Invalid release request')
      if (fs.existsSync(receiptPath(id))) {
        cleanupReceipt(id, read(receiptPath(id)))
        return { released: true }
      }
      // `failed` is the source saying it has reported this job's error and no
      // longer needs the retained state. Without it a failed job is kept.
      const dir = named('jobs', id)
      assert(fs.existsSync(path.join(dir, 'request.json')), 'Unknown job')
      settle(dir)
      assert(fs.existsSync(path.join(dir, 'result.json')), 'Job has not finished')
      const result = read(path.join(dir, 'result.json'))
      assert(result.ok === true || request.failed === true, 'Keep failed job state for inspection')
      const spec = read(path.join(dir, 'request.json'))
      releaseFinished(id, spec, result)
      return { released: true }
    }
    throw new Error('Unknown receiver operation')
  }
  return request => {
    const started = performance.now()
    const release = acquireAdmission(root())
    let reply
    try { reply = dispatch(request, started) } finally { release() }
    return typeof reply === 'function' ? reply() : reply
  }
}
export function dispatch(request) { return createReceiver()(request) }
