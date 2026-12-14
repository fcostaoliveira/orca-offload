// Process boundary double only: actual receiver code, jobs and helper run.
import { createReceiver } from '../receiver/bridge.mjs'
import fs from 'node:fs'
import http from 'node:http'
async function answer(data) {
  try {
    const result = await createReceiver({ allowLoopback: true })(JSON.parse(data))
    return { ok: true, result: { name: 'offload.rpc', result } }
  } catch (e) { return { ok: false, error: { message: e.message } } }
}
if (process.argv[2]) {
  // A persistent worker can own a TCP connection between separate CLI calls.
  http.createServer(async (req, res) => {
    const parts = []
    for await (const part of req) parts.push(part)
    const result = await answer(Buffer.concat(parts))
    res.statusCode = result.ok ? 200 : 400
    res.end(JSON.stringify(result))
  }).listen(process.argv[2], () => console.log('ready'))
} else {
  const result = await answer(fs.readFileSync(0, 'utf8'))
  console.log(JSON.stringify(result))
  process.exitCode = result.ok ? 0 : 1
}
