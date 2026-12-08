import { assert, mockHost, mountWorker, test } from 'orca/testing'
import * as fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import * as main from './worker'
import { cleanEnvironment } from './bridge.mjs'

test('receiver commands cannot inherit a different active server or caller session', () => {
  const env = cleanEnvironment({ ORCA_ENVIRONMENT: 'another-host', ORCA_PAIRING_CODE: 'secret', ORCA_REMOTE_PAIRING: 'secret',
    ORCA_AGENT_SESSION_ID: 'caller', ORCA_AGENT_SESSION_SPAWN_TOKEN: 'token',
    ORCA_TERMINAL_HANDLE: 'control', ORCA_CLI_COMMAND: '/bin/orca-test', ELECTRON_RUN_AS_NODE: '1' })
  assert.deepEqual(env, { ORCA_CLI_COMMAND: '/bin/orca-test', ORCA_BIN: '/bin/orca-test' })
})

test('compiled worker starts its packaged runner and returns a durable result', async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'offload-worker-'))
  const previous = process.env.HOME
  process.env.HOME = home
  fs.mkdirSync(path.join(home, '.local/bin'), { recursive: true })
  fs.writeFileSync(path.join(home, '.local/bin/orca-offload'), '#!/bin/sh\nprintf receiver-test', { mode: 0o700 })
  const worker = await mountWorker(main, { host: mockHost() })
  try {
    const id = '1234567890abcdef1234567890abcdef'
    const run = await worker.request('offload.rpc', { protocol: 1, op: 'run', id, args: ['--revision'] })
    assert.deepEqual(run, { job: id })
    let result: any
    for (let i = 0; i < 200; i++) {
      result = await worker.request('offload.rpc', { protocol: 1, op: 'poll', id })
      if (result.done) break
      await new Promise(resolve => setTimeout(resolve, 25))
    }
    assert.deepEqual(result, { done: true, ok: true, stdout: 'receiver-test' })
    assert.deepEqual(await worker.request('offload.rpc', { protocol: 1, op: 'release', id }), { released: true })
    assert.equal(fs.existsSync(path.join(home, '.orca-offload/paired/jobs', id)), false)
    assert.deepEqual(await worker.request('offload.rpc', { protocol: 1, op: 'run', id, args: ['--revision'] }), { job: id })
    assert.deepEqual(await worker.request('offload.rpc', { protocol: 1, op: 'poll', id }), { done: true, ok: true, released: true })
  } finally {
    await worker.deactivate()
    if (previous === undefined) delete process.env.HOME
    else process.env.HOME = previous
    fs.rmSync(home, { recursive: true, force: true })
  }
})
