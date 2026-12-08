// Detached, bounded helper invocation. A committed request is never relaunched.
import * as fs from 'node:fs'
import path from 'node:path'
import os from 'node:os'
import { fileURLToPath } from 'node:url'
import { spawnSync } from 'node:child_process'
import { cleanEnvironment, validateCall, directory, read, write, syncDirectory, MAX_RESULT } from './bridge.mjs'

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
  const started = fs.openSync(path.join(dir, 'started'), 'wx', 0o600)
  try { fs.fsyncSync(started) } finally { fs.closeSync(started) }
  syncDirectory(dir)
  let fd, result
  try {
    const spec = read(path.join(dir, 'request.json'))
    validateCall(spec.args, spec.upload)
    const maxResult = spec.maxResult ?? MAX_RESULT
    assert(Number.isSafeInteger(maxResult) && maxResult > 0 && maxResult <= MAX_RESULT, 'Invalid result limit')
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
      timeout: spec.args[0] === '_receive' ? 1800000 : 90000,
      maxBuffer: maxResult, encoding: 'utf8', killSignal: 'SIGKILL'
    })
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

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) runJob(process.argv[2])
