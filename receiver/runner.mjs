// Detached, bounded helper invocation. A committed request is never relaunched.
import * as fs from 'node:fs'
import path from 'node:path'
import os from 'node:os'
import { fileURLToPath } from 'node:url'
import { spawnSync } from 'node:child_process'
import { cleanEnvironment, validateCall, directory, read, write, syncDirectory, processIdentity, MAX_RESULT } from './bridge.mjs'

const assert = (ok, message) => { if (!ok) throw new Error(message) }
export function trustedHelper(home) {
  const installed = path.join(home, '.local/bin/orca-offload')
  const link = fs.lstatSync(installed)
  assert((link.isFile() || link.isSymbolicLink()) && [0, process.getuid()].includes(link.uid), 'Untrusted helper installation')
  // Release installs and package managers may use symlinks. Validate and invoke
  // their resolved regular file, including trusted nonstandard locations.
  const helper = fs.realpathSync(installed), stat = fs.lstatSync(helper)
  assert(stat.isFile() && [0, process.getuid()].includes(stat.uid) && !(stat.mode & 0o022) && (stat.mode & 0o111), 'Untrusted helper permissions')
  return helper
}

export function runJob(dir, { home = os.homedir(), invoke = spawnSync, env = process.env } = {}) {
  const root = path.join(home, '.orca-offload', 'paired'), jobs = path.join(root, 'jobs')
  assert(typeof dir === 'string' && path.isAbsolute(dir) && path.dirname(dir) === jobs && /^[a-f0-9]{32}$/.test(path.basename(dir)), 'Invalid runner job directory')
  for (const parent of [path.join(home, '.orca-offload'), root, jobs, dir]) {
    assert(fs.existsSync(parent), 'Unknown runner job directory')
    directory(parent)
  }
  // Duplicate runners must neither invoke a helper nor overwrite its result.
  // `started` appears complete or not at all, and names this process so the
  // receiver can tell when its owner is gone. Failing to create it leaves the
  // job to its owner, or to the receiver's expiry of a job nobody began; this
  // process must not write a result for a job it does not own.
  const started = path.join(dir, 'started'), draft = `${started}.${process.pid}.tmp`
  fs.rmSync(draft, { force: true })
  try {
    const marker = fs.openSync(draft, 'wx', 0o600)
    try { fs.writeFileSync(marker, JSON.stringify({ pid: process.pid, start: processIdentity() })); fs.fsyncSync(marker) }
    finally { fs.closeSync(marker) }
    fs.linkSync(draft, started)
  } finally { fs.rmSync(draft, { force: true }) }
  // From here every failure is this job's result.
  let fd, result
  try {
    syncDirectory(dir)
    const spec = read(path.join(dir, 'request.json'))
    validateCall(spec.args, spec.upload)
    // A request committed by an earlier receiver may carry its larger limit.
    const maxResult = Math.min(spec.maxResult ?? MAX_RESULT, MAX_RESULT)
    assert(Number.isSafeInteger(maxResult) && maxResult > 0, 'Invalid result limit')
    if (spec.upload) {
      const uploads = directory(path.join(root, 'uploads'))
      const upload = directory(path.join(uploads, spec.upload)), meta = read(path.join(upload, 'meta.json'))
      fd = fs.openSync(path.join(upload, 'blob'), fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW)
      const stat = fs.fstatSync(fd)
      assert(stat.isFile() && stat.size === meta.size, 'Invalid upload blob')
      if (spec.args[0] === '_receive') assert(meta.sha256 === spec.args[4], 'Transfer checksum differs from upload')
    }
    const response = invoke(trustedHelper(home), spec.args, {
      cwd: home, env: cleanEnvironment(env), stdio: [fd ?? 'ignore', 'pipe', 'pipe'],
      // _clone matches CLONE_TIMEOUT_SECS in src/clone.rs.
      timeout: { _receive: 1800000, _clone: 900000 }[spec.args[0]] ?? 90000,
      maxBuffer: maxResult, encoding: 'utf8', killSignal: 'SIGKILL', detached: true
    })
    // The timeout and the output limit kill the helper alone. It leads its own
    // process group, so end what it started too (git, the Orca CLI): nothing
    // may keep changing the destination after this job is recorded as failed.
    if (response.error && response.pid) {
      try { process.kill(-response.pid, 'SIGKILL') } catch (error) { if (error.code !== 'ESRCH') throw error }
    }
    // spawnSync can return one final chunk beyond maxBuffer. Cap the persisted
    // string explicitly; reserve six bytes per byte for JSON escaping.
    const bounded = value => Buffer.from(value || '').subarray(0, maxResult).toString('utf8')
    result = response.error || response.status !== 0 || Buffer.byteLength(response.stdout || '') > maxResult
      ? { ok: false, error: `${String(response.error?.message || `Helper exited ${response.status}`).slice(0, 2048)}: ${bounded(response.stderr)}. Inspect remote state before retrying.` }
      : { ok: true, stdout: bounded(response.stdout) }
  } catch (error) {
    result = { ok: false, error: `Runner failed: ${String(error.message).slice(0, 2048)}. Inspect remote state before retrying.` }
  } finally { if (fd !== undefined) fs.closeSync(fd) }
  write(path.join(dir, 'result.json'), result)
  return result
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  // stdio is detached, so an uncaught error would vanish. runJob records every
  // failure of a job it owns; what reaches here is a job it could not take, or
  // a result it could not store. The receiver reports both from `started`.
  try { runJob(process.argv[2]) } catch { process.exitCode = 1 }
}
