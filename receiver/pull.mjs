// Fixed-length AES-256-GCM records. Both peers derive every length from begin's
// declared size. No unauthenticated length can allocate memory or grow a file.
import { createCipheriv, createDecipheriv } from 'node:crypto'
import { once } from 'node:events'
import net from 'node:net'

export const FRAME_BYTES = 8 * 45 * 1024
const TAG = 16

function nonce(direction, sequence) {
  const value = Buffer.alloc(12)
  value.writeUInt32BE(direction)
  value.writeBigUInt64BE(BigInt(sequence), 4)
  return value
}
function aad({ id, attempt, size }, challenge, kind, offset) {
  return Buffer.concat([Buffer.from(`orca-offload-pull/2:${id}:${attempt}:${size}:${kind}:${offset}:`), challenge])
}

// One buffered TCP fragment plus one bounded record. TCP packet boundaries
// have no relationship to frame boundaries.
function reader(socket) {
  const stream = socket.iterator({ destroyOnReturn: false })
  let pending = Buffer.alloc(0)
  async function next() {
    const { value, done } = await stream.next()
    pending = done ? Buffer.alloc(0) : value
    return !done
  }
  return {
    async exact(n) {
      const result = Buffer.allocUnsafe(n)
      let used = 0
      while (used < n) {
        if (!pending.length && !await next()) throw new Error('Truncated direct stream')
        const count = pending.copy(result, used, 0, n - used)
        used += count
        pending = pending.subarray(count)
      }
      return result
    },
    async end() {
      if (pending.length || await next()) throw new Error('Excess direct stream data')
    }
  }
}

async function receive(socket, spec, key, commit, completed) {
  const input = reader(socket)
  const challenge = await input.exact(32)
  function reply(kind, seq, offset) {
    const cipher = createCipheriv('aes-256-gcm', key, nonce(1, seq))
    cipher.setAAD(aad(spec, challenge, kind, offset))
    cipher.final()
    socket.write(cipher.getAuthTag())
  }
  async function record(kind, seq, offset, n) {
    const frame = await input.exact(n + TAG)
    const decipher = createDecipheriv('aes-256-gcm', key, nonce(0, seq))
    decipher.setAAD(aad(spec, challenge, kind, offset))
    decipher.setAuthTag(frame.subarray(n))
    const bytes = decipher.update(frame.subarray(0, n))
    decipher.final() // authenticate before any plaintext reaches disk
    return bytes
  }
  reply('proof', 0, 0)
  let offset = 0, seq = 1
  while (offset < spec.size) {
    const bytes = await record('data', seq, offset, Math.min(FRAME_BYTES, spec.size - offset))
    commit(offset, bytes)
    offset += bytes.length
    reply('ack', seq++, offset)
  }
  await record('finish', seq, offset, 0)
  await input.end()
  completed()
  reply('done', seq, offset)
  socket.end()
  await once(socket, 'finish')
}

export function startPull(spec, key, commit, completed, stopped) {
  const socket = new net.Socket({ allowHalfOpen: true })
  // Retain a wall-clock bound even for a peer that trickles bytes forever.
  // A large upload on a relay can legitimately take longer than half an hour.
  const maxMs = 30 * 60 * 1000 + Math.ceil(spec.size / FRAME_BYTES) * 15000
  const deadline = setTimeout(() => socket.destroy(new Error('Direct pull deadline exceeded')), maxMs)
  socket.setNoDelay(true)
  socket.setTimeout(1500, () => socket.destroy(new Error('Direct connection timed out')))
  async function run() {
    socket.connect(spec.port, spec.host)
    await once(socket, 'connect')
    socket.setTimeout(15000)
    await receive(socket, spec, key, commit, completed)
  }
  // Errors are recovered over the paired control connection. Never store the
  // key or expose bytes or banners received from a dialed endpoint in an RPC.
  run().catch(() => {}).finally(() => {
    clearTimeout(deadline)
    key.fill(0)
    socket.destroy()
    stopped()
  }).catch(() => {})
  return () => socket.destroy(new Error('Direct pull cancelled'))
}
