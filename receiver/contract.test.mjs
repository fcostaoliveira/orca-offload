// Bounded local fixtures only; no Orca server, network, or installed helper.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import * as fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { createReceiver, dispatch, validateCall, MAX_UPLOAD, MAX_RESULT } from './bridge.mjs'

const id = 'a'.repeat(32)
const hash = 'b'.repeat(64)
const calls = [
  ['--revision'], ['_repos'], ['_paired-doctor'], ['_agent-doctor', 'codex'],
  ['_base', 'fixture', '/fixture', 'c'.repeat(40)], ['_probe'],
  ['_receive', id, 'fixture', '/fixture', hash],
  ['_abandon-transfer', id, 'check'],
  ['_clone', 'git@github.com:owner/repo.git', 'work/repo'],
]
const input = args => ['_probe', '_receive'].includes(args[0]) ? id : undefined

test('receiver allowlist rejects every other native CLI command before dispatch', t => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'receiver-allowlist-'))
  t.after(() => fs.rmSync(home, { recursive: true, force: true }))
  const receive = createReceiver({ home })
  const source = fs.readFileSync(new URL('../main.rs', import.meta.url), 'utf8')
  const validation = source.split('fn validate_cli(')[1].split('fn check_keys(')[0]
  const commands = [...validation.matchAll(/"([-_a-z]+)"/g)].map(match => match[1])
  const allowed = new Set(calls.map(args => args[0]))
  assert.ok(commands.includes('start') && commands.includes('_worker'))
  for (const command of new Set(commands)) {
    if (allowed.has(command)) continue
    assert.throws(() => receive({ protocol: 1, op: 'run', id, args: [command] }), /not allowed/)
  }
  assert.throws(() => validateCall(['unknown-fixture-command']), /not allowed/)
})

test('allowed command arity and input requirements match the native CLI', () => {
  for (const args of calls) {
    assert.doesNotThrow(() => validateCall(args, input(args)))
    const extra = [...args, 'extra-fixture-argument']
    assert.throws(() => validateCall(extra, input(args)), /not allowed/)
    if (args.length > 1) assert.throws(() => validateCall(args.slice(0, -1), input(args)), /not allowed/)
    assert.throws(() => validateCall(args, input(args) ? undefined : id), /input upload/)
    // Wrong arity is rejected before any native side effects or external calls.
    if (process.env.OFFLOAD_TEST_BINARY) {
      const result = spawnSync(process.env.OFFLOAD_TEST_BINARY, extra, {
        encoding: 'utf8', timeout: 5000,
        env: { HOME: os.tmpdir(), PATH: process.env.PATH, ORCA_BIN: '/nonexistent-offload-fixture-orca',
          GIT_CONFIG_GLOBAL: '/dev/null', GIT_CONFIG_NOSYSTEM: '1' },
      })
      assert.equal(result.error, undefined)
      assert.notEqual(result.status, 0)
      assert.match(result.stderr, /invalid arguments/)
    }
  }
})

test('clone requests refuse option-like origins and hidden or escaping locations', () => {
  assert.doesNotThrow(() => validateCall(['_clone', 'https://github.com/owner/repo.git', 'a b/repo-1.x/Library/binaries']))
  for (const [origin, location] of [
    ['--upload-pack=x', 'repo'], ['git@github.com:o/r', '../repo'], ['git@github.com:o/r', '/abs'],
    ['git@github.com:o/r', '.ssh/x'], ['git@github.com:o/r', 'a/.git'], ['git@github.com:o/r', 'a//b'],
    ['git@github.com:o/r', 'a/'], ['git@github.com:o/r', 'a\nb'],
    ['git@github.com:o/r', 'a/./b'], ['git@github.com:o/r', 'a/-b'], ['git@github.com:o/r', 'bin'],
    ['git@github.com:o/r', 'x/BIN'], ['git@github.com:o/r', 'Library/LaunchAgents/x'], ['git@github.com:o/r', 'applications'],
  ]) assert.throws(() => validateCall(['_clone', origin, location]), /Invalid clone request/, location)
})

test('same-process upload reservations and ID collisions fail closed without allocating payloads', () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'receiver-contract-'))
  const previous = process.env.HOME
  process.env.HOME = home
  try {
    const begin = { protocol: 1, op: 'begin', id, size: MAX_UPLOAD, sha256: hash }
    assert.deepEqual(dispatch(begin), { accepted: true, base64Block: 45 * 1024, directPull: 1 })
    assert.deepEqual(dispatch(begin), { accepted: true, base64Block: 45 * 1024, directPull: 1 })
    assert.throws(() => dispatch({ ...begin, sha256: 'c'.repeat(64) }), /collision/)
    assert.throws(() => dispatch({ ...begin, size: MAX_UPLOAD - 1 }), /collision/)
    assert.deepEqual(dispatch({ ...begin, id: 'b'.repeat(32), size: MAX_UPLOAD / 2 }), { accepted: true, base64Block: 45 * 1024, directPull: 1 })
    assert.throws(() => dispatch({ ...begin, id: 'c'.repeat(32), size: MAX_UPLOAD / 2 }), /quota/)
    const uploads = path.join(home, '.orca-offload/paired/uploads')
    for (const name of fs.readdirSync(uploads)) {
      assert.equal(fs.statSync(path.join(uploads, name, 'part')).size, 0)
    }
  } finally {
    if (previous === undefined) delete process.env.HOME
    else process.env.HOME = previous
    fs.rmSync(home, { recursive: true, force: true })
  }
})

test('runner rejects output just beyond its result limit', () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'receiver-output-'))
  try {
    fs.mkdirSync(path.join(home, '.local/bin'), { recursive: true })
    const helper = path.join(home, '.local/bin/orca-offload')
    fs.writeFileSync(helper, `#!${process.execPath}\nprocess.stdout.write(Buffer.alloc(${MAX_RESULT} + 65536, 120))\n`, { mode: 0o700 })
    const job = path.join(home, '.orca-offload/paired/jobs', id)
    fs.mkdirSync(job, { mode: 0o700, recursive: true })
    fs.writeFileSync(path.join(job, 'request.json'), JSON.stringify({ args: ['--revision'], upload: null }))
    const run = spawnSync(process.execPath, [new URL('./runner.mjs', import.meta.url).pathname, job], {
      env: { HOME: home, PATH: process.env.PATH }, encoding: 'utf8', timeout: 10000,
    })
    assert.equal(run.error, undefined)
    assert.equal(run.status, 0, run.stderr)
    const result = JSON.parse(fs.readFileSync(path.join(job, 'result.json'), 'utf8'))
    assert.equal(result.ok, false)
    assert.match(result.error, /ENOBUFS|maxBuffer/)
    assert.equal(result.stdout, undefined)
    assert.ok(fs.statSync(path.join(job, 'result.json')).size < 4096)
  } finally { fs.rmSync(home, { recursive: true, force: true }) }
})
