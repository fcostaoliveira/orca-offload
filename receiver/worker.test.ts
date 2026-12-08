// Portable contract fixture: this exercises our registration and runner, not
// Orca's SDK/runtime transport or a live transfer between two hosts.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import * as fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import activate from './worker.ts'
import { cleanEnvironment } from './bridge.mjs'

test('receiver commands cannot inherit a different active server or caller session', () => {
  const env = cleanEnvironment({ ORCA_ENVIRONMENT: 'another-host', ORCA_PAIRING_CODE: 'secret', ORCA_REMOTE_PAIRING: 'secret',
    ORCA_AGENT_SESSION_ID: 'caller', ORCA_AGENT_SESSION_SPAWN_TOKEN: 'token',
    ORCA_TERMINAL_HANDLE: 'control', ORCA_CLI_COMMAND: '/bin/orca-test', ELECTRON_RUN_AS_NODE: '1' })
  assert.deepEqual(env, { ORCA_CLI_COMMAND: '/bin/orca-test', ORCA_BIN: '/bin/orca-test' })
})

test('worker registration starts its packaged runner and returns a durable result', async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'offload-worker-'))
  const previous = process.env.HOME
  process.env.HOME = home
  fs.mkdirSync(path.join(home, '.local/bin'), { recursive: true })
  fs.writeFileSync(path.join(home, '.local/bin/orca-offload'), '#!/bin/sh\nprintf receiver-test', { mode: 0o700 })
  let handler: (input: unknown) => any
  activate({ panels: { handle(name: string, callback: typeof handler) {
    assert.equal(name, 'offload.rpc')
    handler = callback
  } } } as any)
  try {
    const id = '1234567890abcdef1234567890abcdef'
    const run = handler!({ protocol: 1, op: 'run', id, args: ['--revision'] })
    assert.deepEqual(run, { job: id })
    let result: any
    for (let i = 0; i < 200; i++) {
      result = handler!({ protocol: 1, op: 'poll', id })
      if (result.done) break
      await new Promise(resolve => setTimeout(resolve, 25))
    }
    assert.deepEqual(result, { done: true, ok: true, stdout: 'receiver-test' })
    assert.deepEqual(await worker.request('offload.rpc', { protocol: 1, op: 'release', id }), { released: true })
    assert.equal(fs.existsSync(path.join(home, '.orca-offload/paired/jobs', id)), false)
    assert.deepEqual(await worker.request('offload.rpc', { protocol: 1, op: 'run', id, args: ['--revision'] }), { job: id })
    assert.deepEqual(await worker.request('offload.rpc', { protocol: 1, op: 'poll', id }), { done: true, ok: true, released: true })
  } finally {
    if (previous === undefined) delete process.env.HOME
    else process.env.HOME = previous
    fs.rmSync(home, { recursive: true, force: true })
  }
})
