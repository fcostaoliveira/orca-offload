// Process boundary double only: actual receiver code, jobs and helper run.
import { dispatch } from '../receiver/bridge.mjs'
import fs from 'node:fs'
try {
  const result = dispatch(JSON.parse(fs.readFileSync(0, 'utf8')))
  console.log(JSON.stringify({ ok: true, result: { name: 'offload.rpc', result } }))
} catch (e) {
  console.log(JSON.stringify({ ok: false, error: { message: e.message } }))
  process.exitCode = 1
}
