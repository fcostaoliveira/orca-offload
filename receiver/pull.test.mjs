import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import net from 'node:net'
import { once } from 'node:events'
import { createHash, createCipheriv, createDecipheriv, randomBytes } from 'node:crypto'
import { createReceiver } from './bridge.mjs'
import { FRAME_BYTES } from './pull.mjs'

const id = '1'.repeat(32), attempt = '2'.repeat(32)
const digest = value => createHash('sha256').update(value).digest('hex')
const wait = ms => new Promise(resolve => setTimeout(resolve, ms))

function fixture(t, payload, options = {}) {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'offload-stream-'))
  t.after(() => fs.rmSync(home, { recursive: true, force: true }))
  const receive = createReceiver({ home, allowLoopback: true, ...options })
  const rpc = (op, extra = {}) => receive({ protocol: 1, id, op, ...extra })
  rpc('begin', { size: payload.length, sha256: digest(payload) })
  const dir = path.join(home, '.orca-offload/paired/uploads', id)
  const meta = () => JSON.parse(fs.readFileSync(path.join(dir, 'meta.json')))
  async function phase(expected) {
    for (let i = 0; i < 300 && meta().pull?.phase !== expected; i++) await wait(5)
    assert.equal(meta().pull?.phase, expected)
  }
  return { rpc, dir, phase, meta, receive }
}
async function connect(t, f, size) {
  const server = net.createServer({ allowHalfOpen: true })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  t.after(() => server.close())
  const connected = once(server, 'connection')
  const { key: hex } = f.rpc('pull', { attempt, host: '127.0.0.1', port: server.address().port })
  const key = Buffer.from(hex, 'hex'), challenge = randomBytes(32)
  assert.equal(key.length, 32)
  assert.ok(!JSON.stringify(f.meta()).includes(hex))
  const [socket] = await connected
  t.after(() => socket.destroy())
  const responses = []
  socket.on('data', data => responses.push(data))
  socket.on('error', () => {})
  socket.write(challenge)
  function params(direction, seq, kind, offset) {
    const nonce = Buffer.alloc(12)
    nonce.writeUInt32BE(direction)
    nonce.writeBigUInt64BE(BigInt(seq), 4)
    const aad = Buffer.concat([Buffer.from(`orca-offload-pull/2:${id}:${attempt}:${size}:${kind}:${offset}:`), challenge])
    return { nonce, aad }
  }
  function record(seq, kind, offset, data, secret = key) {
    const { nonce, aad } = params(0, seq, kind, offset)
    const c = createCipheriv('aes-256-gcm', secret, nonce)
    c.setAAD(aad)
    return Buffer.concat([c.update(data), c.final(), c.getAuthTag()])
  }
  async function response(index, kind, offset) {
    for (let i = 0; i < 300 && Buffer.concat(responses).length < (index + 1) * 16; i++) await wait(5)
    const tag = Buffer.concat(responses).subarray(index * 16, (index + 1) * 16)
    const { nonce, aad } = params(1, index, kind, offset)
    const c = createDecipheriv('aes-256-gcm', key, nonce)
    c.setAAD(aad); c.setAuthTag(tag); c.final()
  }
  await response(0, 'proof', 0)
  return { socket, record, response }
}

test('loopback pull authenticates each durable acknowledgement and finishes with the declared bytes', async t => {
  const payload = randomBytes(FRAME_BYTES + 19), f = fixture(t, payload)
  const { socket, record, response } = await connect(t, f, payload.length)
  assert.throws(() => f.rpc('chunk', { offset: 0, hex: '00' }), /pull owns/)
  assert.throws(() => f.rpc('seal'), /unfinished/)
  socket.write(record(1, 'data', 0, payload.subarray(0, FRAME_BYTES)))
  await response(1, 'ack', FRAME_BYTES)
  socket.end(Buffer.concat([record(2, 'data', FRAME_BYTES, payload.subarray(FRAME_BYTES)),
    record(3, 'finish', payload.length, Buffer.alloc(0))]))
  await response(2, 'ack', payload.length)
  await response(3, 'done', payload.length)
  assert.equal(f.rpc('seal').sha256, digest(payload))
  assert.deepEqual(fs.readFileSync(path.join(f.dir, 'blob')), payload)
  assert.deepEqual(f.rpc('cancelPull', { attempt }), { confirmed: payload.length })
})

for (const failure of ['wrong key', 'tampered', 'truncated', 'oversize', 'replay']) {
  test(`receiver rejects ${failure} direct stream`, async t => {
    const payload = randomBytes(11), f = fixture(t, payload)
    const { socket, record } = await connect(t, f, payload.length)
    let data = record(1, 'data', 0, payload, failure === 'wrong key' ? randomBytes(32) : undefined)
    if (failure === 'tampered') data[0] ^= 1
    if (failure === 'truncated') data = data.subarray(0, -1)
    if (failure === 'oversize') data = Buffer.concat([data, record(2, 'finish', payload.length, Buffer.alloc(0)), Buffer.of(0)])
    if (failure === 'replay') data = Buffer.concat([data, data])
    socket.end(data)
    await f.phase('stopped')
    assert.throws(() => f.rpc('seal'), /unfinished/)
    assert.equal(f.meta().pull.confirmed, ['oversize', 'replay'].includes(failure) ? payload.length : 0)
    assert.ok(!fs.existsSync(path.join(f.dir, 'blob')))
  })
}

test('cancel fences the writer and resumes only its confirmed prefix', async t => {
  const payload = randomBytes(FRAME_BYTES + 7), f = fixture(t, payload)
  const { socket, record, response } = await connect(t, f, payload.length)
  socket.write(record(1, 'data', 0, payload.subarray(0, FRAME_BYTES)))
  await response(1, 'ack', FRAME_BYTES)
  assert.throws(() => f.rpc('cancelPull', { attempt: id }), /Different/)
  for (let i = 0; i < 2; i++) assert.deepEqual(f.rpc('cancelPull', { attempt }), { confirmed: FRAME_BYTES })
  assert.throws(() => f.rpc('seal'), /missing chunks/)
  f.rpc('chunk', { offset: FRAME_BYTES, base64: payload.subarray(FRAME_BYTES).toString('base64') })
  assert.equal(f.rpc('seal').sha256, digest(payload))
})

test('pull accepts only a literal IP and an unprivileged port on an unused upload', t => {
  const f = fixture(t, Buffer.of(1))
  const valid = { attempt, host: '127.0.0.1', port: 43210 }
  for (const bad of [{ host: 'localhost' }, { host: 'http://127.0.0.1' }, { port: 0 }, { port: 1023 },
    { port: '43210' }, { port: 65536 }, { attempt: [] }, { key: 'caller-selected' }])
    assert.throws(() => f.rpc('pull', { ...valid, ...bad }), /Invalid pull/)
  f.rpc('chunk', { offset: 0, base64: 'AQ==' })
  assert.throws(() => f.rpc('pull', valid), /already has a writer/)
})

test('cancellation before a delayed start fences that attempt', t => {
  const f = fixture(t, Buffer.of(1))
  assert.deepEqual(f.rpc('cancelPull', { attempt }), { confirmed: 0 })
  assert.throws(() => f.rpc('pull', { attempt, host: '127.0.0.1', port: 43210 }), /writer/)
  f.rpc('chunk', { offset: 0, base64: 'AQ==' })
  assert.equal(f.rpc('seal').sha256, digest(Buffer.of(1)))
})

test('production pull rejects special addresses before opening a socket', t => {
  const f = fixture(t, Buffer.of(1), { allowLoopback: false })
  for (const host of ['127.1.2.3', '0.0.0.0', '169.254.1.2', '224.0.0.1', '::', '::1',
    '0:0:0:0:0:0:0:1', '::127.0.0.1', '0:0:0:0:0:0:7f00:1', '::169.254.1.2', '::ffff:127.0.0.1', '::ffff:a9fe:102', '::ffff:224.1.2.3',
    'fe80::1', 'febf::1', 'ff02::1']) {
    assert.throws(() => f.rpc('pull', { attempt, host, port: 43210 }), /Invalid pull/, host)
  }
  assert.throws(() => f.rpc('pull', { attempt, host: '127.0.0.1', port: 43210, allowLoopback: true }), /Invalid pull/)
  assert.equal(f.meta().pull, undefined)
})

test('discard fences an active writer and immediately releases its reservation', async t => {
  const f = fixture(t, Buffer.alloc(FRAME_BYTES))
  const { socket } = await connect(t, f, FRAME_BYTES)
  const closed = once(socket, 'end')
  assert.deepEqual(f.rpc('discard'), { discarded: true })
  await closed
  assert.ok(!fs.existsSync(f.dir))
  assert.deepEqual(f.rpc('discard'), { discarded: true })
})

test('an active pull survives the idle sweep and a disconnected source expires', async t => {
  let now = Date.now()
  const f = fixture(t, Buffer.of(1), { now: () => now, uploadIdleMs: 1000 })
  const { socket } = await connect(t, f, 1)
  now += 60_000
  f.receive({ protocol: 1, op: 'status' })
  assert.equal(f.meta().pull.phase, 'running')
  socket.end()
  await f.phase('stopped')
  f.receive({ protocol: 1, op: 'status' })
  assert.ok(!fs.existsSync(f.dir))
})
