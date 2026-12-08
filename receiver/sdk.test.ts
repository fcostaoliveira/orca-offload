// Exercises the SDK that ships with the installed Orca CLI.
import { assert, mockHost, mountWorker, test } from 'orca/testing'
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import * as main from './worker'

test('mounted SDK worker launches its packaged runner in an isolated home', async () => {
  const previous = process.env.HOME
  const home = mkdtempSync(path.join(os.tmpdir(), 'offload-sdk-'))
  process.env.HOME = home
  let worker
  try {
    mkdirSync(path.join(home, '.local/bin'), { recursive: true })
    writeFileSync(path.join(home, '.local/bin/orca-offload'), '#!/bin/sh\nprintf sdk-fixture', { mode: 0o700 })
    worker = await mountWorker(main, { host: mockHost() })
    const id = '1234567890abcdef1234567890abcdef'
    const request = (op: string, extra = {}) => worker.request('offload.rpc', { protocol: 1, op, id, ...extra })
    await request('run', { args: ['--revision'] })
    let result
    for (let i = 0; i < 200; i++) {
      result = await request('poll')
      if (result.done) break
      await new Promise(resolve => setTimeout(resolve, 25))
    }
    assert.deepEqual(result, { done: true, ok: true, stdout: 'sdk-fixture' })
    await request('release')
    assert.deepEqual(await request('poll'), { done: true, ok: true, released: true })
  } finally {
    await worker?.deactivate()
    if (previous === undefined) delete process.env.HOME
    else process.env.HOME = previous
    rmSync(home, { recursive: true, force: true })
  }
})
