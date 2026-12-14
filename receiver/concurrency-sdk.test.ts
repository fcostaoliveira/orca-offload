import { assert, mockHost, mountWorker, test } from 'orca/testing'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { createReceiver, write } from './bridge.mjs'

const id = (n: number) => n.toString(16).padStart(32, '0')
const request = (op: string, n: number, extra = {}) => ({ protocol: 1, op, id: id(n), ...extra })

test('installed SDK Promise requests enforce declared upload reservations', async () => {
  // This is the shipped SDK mount, not the repository's CI adapter.
  assert.match(import.meta.resolve('orca/testing'), /\/plugins\/declarative\/orca-testing\.mjs$/)
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'offload-sdk-admission-'))
  const dispatch = createReceiver({ home, quota: 100000 })
  const worker = await mountWorker({ default(orca: any) {
    orca.panels.handle('offload.rpc', (input: any) => dispatch(input))
  } }, { host: mockHost() })
  try {
    const results = await Promise.allSettled([1, 2, 3, 4].map(n =>
      worker.request('offload.rpc', request('begin', n, { size: 40000, sha256: '0'.repeat(64) }))))
    assert.equal(results.filter(r => r.status === 'fulfilled').length, 1)
    for (const result of results) if (result.status === 'rejected') assert.match(result.reason.message, /quota/)
    const winner = results.findIndex(r => r.status === 'fulfilled') + 1
    const repeats = await Promise.all([1, 2, 3].map(() =>
      worker.request('offload.rpc', request('begin', winner, { size: 40000, sha256: '0'.repeat(64) }))))
    assert.deepEqual(repeats, Array(3).fill({ accepted: true, base64Block: 45 * 1024, directPull: 2 }))
    const uploads = path.join(home, '.orca-offload/paired/uploads')
    assert.deepEqual(fs.readdirSync(uploads), [id(winner)])
    assert.equal(fs.statSync(path.join(uploads, id(winner), 'part')).size, 0)
  } finally {
    await worker.deactivate()
    fs.rmSync(home, { recursive: true, force: true })
  }
})

test('installed SDK simultaneous runs reserve output and replay after release', async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'offload-sdk-jobs-'))
  const launches: unknown[] = []
  const dispatch = createReceiver({ home, quota: 200000, maxResult: 1024,
    launch: (...args: unknown[]) => { launches.push(args); return { on() {}, unref() {} } } })
  const worker = await mountWorker({ default(orca: any) {
    orca.panels.handle('offload.rpc', (input: any) => dispatch(input))
  } }, { host: mockHost() })
  try {
    const results = await Promise.allSettled([1, 2, 3].map(n =>
      worker.request('offload.rpc', request('run', n, { args: ['--revision'] }))))
    assert.equal(results.filter(r => r.status === 'fulfilled').length, 1)
    assert.equal(launches.length, 1)
    const winner = results.findIndex(r => r.status === 'fulfilled') + 1
    await Promise.all([1, 2].map(() => worker.request('offload.rpc',
      request('run', winner, { args: ['--revision'] }))))
    write(path.join(home, '.orca-offload/paired/jobs', id(winner), 'result.json'), { ok: true, stdout: 'fixture' })
    await Promise.all([1, 2, 3].map(() => worker.request('offload.rpc', request('release', winner))))
    await worker.request('offload.rpc', request('run', winner, { args: ['--revision'] }))
    assert.equal(launches.length, 1)
    assert.deepEqual(await worker.request('offload.rpc', request('poll', winner)),
      { done: true, ok: true, released: true })
    await worker.request('offload.rpc', request('run', 4, { args: ['--revision'] }))
    assert.equal(launches.length, 2)
  } finally {
    await worker.deactivate()
    fs.rmSync(home, { recursive: true, force: true })
  }
})

test('mounted SDK handler returns the waited run result before any other RPC', async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'offload-sdk-wait-'))
  const dispatch = createReceiver({ home, launch: (_command: string, argv: string[]) => {
    setImmediate(() => write(path.join(argv[1], 'result.json'), { ok: true, stdout: 'waited' }))
    return { on() {}, unref() {} }
  } })
  const worker = await mountWorker({ default(orca: any) {
    orca.panels.handle('offload.rpc', (input: any) => dispatch(input))
  } }, { host: mockHost() })
  try {
    assert.deepEqual(await worker.request('offload.rpc', request('run', 1,
      { args: ['_repos'], waitMs: 4000, releaseInline: true })), {
      job: id(1), jobWait: 1, result: { done: true, ok: true, stdout: 'waited', released: true }
    })
    assert.deepEqual(await worker.request('offload.rpc', request('poll', 1, { waitMs: 4000 })),
      { done: true, ok: true, released: true })
  } finally {
    await worker.deactivate()
    fs.rmSync(home, { recursive: true, force: true })
  }
})
