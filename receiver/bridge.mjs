// This is reached through Orca's authenticated plugin request bridge, never a
// network listener of our own. No caller-supplied executable or shell commands.
import * as fs from 'node:fs'
import path from 'node:path'
import os from 'node:os'
import { createHash } from 'node:crypto'
import { spawn } from 'node:child_process'
import { fileURLToPath } from 'node:url'

export const MAX_UPLOAD = 512 * 1024 * 1024
export const CHUNK = 32 * 1024
const QUOTA = 1024 * 1024 * 1024
const validId = /^[a-f0-9]{32}$/
const validHash = /^[a-f0-9]{64}$/
const assert = (ok, message) => { if (!ok) throw new Error(message) }
function syncDirectory(p) {
  const fd = fs.openSync(p, 'r')
  try { fs.fsyncSync(fd) } finally { fs.closeSync(fd) }
}
function directory(p) {
  fs.mkdirSync(p, { recursive: true, mode: 0o700 })
  const s = fs.lstatSync(p)
  assert(s.isDirectory() && !s.isSymbolicLink() && s.uid === process.getuid() && !(s.mode & 0o077),
    'Receiver state must be a private directory owned by this account')
  return p
}
function root() {
  return directory(path.join(directory(path.join(os.homedir(), '.orca-offload')), 'paired'))
}
function named(kind, id) {
  assert(typeof id === 'string' && validId.test(id), 'Invalid request ID')
  return path.join(directory(path.join(root(), kind)), id)
}
function read(p) { return JSON.parse(fs.readFileSync(p, 'utf8')) }
function write(p, value) {
  const tmp = `${p}.tmp`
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
    if (e.isDirectory()) total += usage(f)
    else if (e.isFile()) total += fs.statSync(f).size
  }
  return total
}
function uploadDir(id) { return named('uploads', id) }
function completeUpload(id) {
  const dir = uploadDir(id), meta = read(path.join(dir, 'meta.json'))
  const blob = path.join(dir, 'blob')
  assert(fs.existsSync(blob) && fs.statSync(blob).size === meta.size, 'Upload is incomplete')
  return { blob, meta }
}
export function cleanEnvironment(env = process.env) {
  const result = { ...env }
  // Remote helpers operate only on THIS runtime, never on its active remote
  // environment or the control conversation that started the plugin worker.
  for (const name of Object.keys(result)) {
    if (/^ORCA_(ENVIRONMENT|PAIRING_CODE|REMOTE_PAIRING|AGENT_SESSION.*|TERMINAL_HANDLE)$/.test(name)) delete result[name]
  }
  // With no remote selectors the CLI uses this machine's runtime. The literal
  // ORCA_ENVIRONMENT=local is a saved-server lookup on supported Orca builds,
  // unlike the explicit --environment local flag, and fails before connecting.
  result.ORCA_BIN = env.ORCA_CLI_COMMAND || env.ORCA_BIN || 'orca'
  delete result.ELECTRON_RUN_AS_NODE
  return result
}
export function validateCall(args, input) {
  assert(Array.isArray(args) && args.every(s => typeof s === 'string' && s.length <= 8192 && !s.includes('\0')), 'Invalid helper arguments')
  const counts = { '--revision': 1, '_repos': 1, '_paired-doctor': 1, '_agent-doctor': 2, '_base': 4, '_probe': 1, '_receive': 5 }
  assert(Object.hasOwn(counts, args[0]) && args.length === counts[args[0]], 'Helper operation is not allowed')
  if (args[0] === '_agent-doctor') assert(['codex', 'claude'].includes(args[1]), 'Unsupported agent')
  assert(Boolean(input) === ['_probe', '_receive'].includes(args[0]), 'Unexpected or missing input upload')
  if (args[0] === '_receive') assert(validId.test(args[1]) && validHash.test(args[4]), 'Invalid transfer identity')
}

export function dispatch(request) {
  assert(request && typeof request === 'object' && request.protocol === 1, 'Unsupported pairing protocol')
  const { op, id } = request
  if (op === 'begin') {
    assert(Number.isSafeInteger(request.size) && request.size >= 0 && request.size <= MAX_UPLOAD && validHash.test(request.sha256), 'Invalid upload size or checksum')
    const dir = uploadDir(id), meta = { size: request.size, sha256: request.sha256 }
    if (fs.existsSync(dir)) {
      assert(JSON.stringify(read(path.join(dir, 'meta.json'))) === JSON.stringify(meta), 'Upload ID collision')
      return { accepted: true }
    }
    // Reserve declared sizes, not just bytes already received, so concurrent
    // uploads cannot each pass the quota before their first chunk arrives.
    const uploads = path.dirname(dir)
    let reserved = 0
    for (const entry of fs.readdirSync(uploads)) reserved += read(path.join(uploads, entry, 'meta.json')).size
    assert(reserved + request.size <= QUOTA && usage(root()) < QUOTA + 64 * 1024 * 1024, 'Receiver quota exceeded; inspect and remove completed paired state')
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
    if (fs.existsSync(dir)) {
      assert(JSON.stringify(read(path.join(dir, 'request.json'))) === JSON.stringify(specification), 'Job ID collision')
      return { job: id }
    }
    const upload = request.upload ? completeUpload(request.upload) : null
    if (request.args[0] === '_receive') assert(upload.meta.sha256 === request.args[4], 'Transfer checksum differs from upload')
    if (upload) {
      const claim = path.join(uploadDir(request.upload), 'job')
      if (fs.existsSync(claim)) assert(fs.readFileSync(claim, 'utf8') === id, 'Upload already belongs to another job')
      else fs.writeFileSync(claim, id, { flag: 'wx', mode: 0o600 })
    }
    assert(fs.readdirSync(path.dirname(dir)).length < 1024, 'Receiver job limit reached; inspect completed jobs')
    fs.mkdirSync(dir, { mode: 0o700 })
    write(path.join(dir, 'request.json'), specification)
    syncDirectory(path.dirname(dir))
    // A separate runner records completion even if Orca restarts the plugin.
    // Once a job directory exists, repeated requests NEVER launch it again.
    const child = spawn(process.execPath, [fileURLToPath(new URL('./runner.mjs', import.meta.url)), dir], {
      cwd: os.homedir(), env: { ...cleanEnvironment(), ELECTRON_RUN_AS_NODE: '1' }, detached: true, stdio: 'ignore'
    })
    child.on('error', (error) => write(path.join(dir, 'result.json'), { ok: false, error: `Runner failed to start: ${error.message}` }))
    child.unref()
    return { job: id }
  }
  if (op === 'poll') {
    const dir = named('jobs', id)
    assert(fs.existsSync(path.join(dir, 'request.json')), 'Unknown job')
    const result = path.join(dir, 'result.json')
    return fs.existsSync(result) ? { done: true, ...read(result) } : { done: false }
  }
  if (op === 'release') {
    const dir = named('jobs', id), result = read(path.join(dir, 'result.json'))
    assert(result.ok === true, 'Keep failed job state for inspection')
    const spec = read(path.join(dir, 'request.json'))
    if (spec.upload) fs.rmSync(uploadDir(spec.upload), { recursive: true, force: true })
    // Retain a small receipt: a delayed run request must not launch twice.
    return { released: true }
  }
  throw new Error('Unknown receiver operation')
}
