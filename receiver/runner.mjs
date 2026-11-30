// Detached, bounded helper invocation. The worker can restart without losing
// the reply. Uncertain jobs are never automatically relaunched.
import * as fs from 'node:fs'
import path from 'node:path'
import os from 'node:os'
import { spawnSync } from 'node:child_process'
import { cleanEnvironment, validateCall } from './bridge.mjs'

const dir = process.argv[2]
let fd
try {
  fs.closeSync(fs.openSync(path.join(dir, 'started'), 'wx', 0o600))
  const spec = JSON.parse(fs.readFileSync(path.join(dir, 'request.json'), 'utf8'))
  validateCall(spec.args, spec.upload)
  if (spec.upload) fd = fs.openSync(path.join(path.dirname(path.dirname(dir)), 'uploads', spec.upload, 'blob'), 'r')
  const response = spawnSync(path.join(os.homedir(), '.local/bin/orca-offload'), spec.args, {
    cwd: os.homedir(), env: cleanEnvironment(), stdio: [fd ?? 'ignore', 'pipe', 'pipe'],
    timeout: spec.args[0] === '_receive' ? 1800000 : 90000,
    maxBuffer: 8 * 1024 * 1024, encoding: 'utf8', killSignal: 'SIGKILL'
  })
  const result = response.error || response.status !== 0
    ? { ok: false, error: `${response.error?.message || `Helper exited ${response.status}`}: ${response.stderr || ''}. Inspect remote state before retrying.` }
    : { ok: true, stdout: response.stdout }
  const tmp = path.join(dir, 'result.tmp')
  const out = fs.openSync(tmp, 'wx', 0o600)
  try { fs.writeFileSync(out, JSON.stringify(result)); fs.fsyncSync(out) } finally { fs.closeSync(out) }
  fs.renameSync(tmp, path.join(dir, 'result.json'))
  const parent = fs.openSync(dir, 'r')
  try { fs.fsyncSync(parent) } finally { fs.closeSync(parent) }
} finally { if (fd !== undefined) fs.closeSync(fd) }
