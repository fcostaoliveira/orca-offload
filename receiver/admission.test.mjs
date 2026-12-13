import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawn } from 'node:child_process'
import { createHash, randomUUID } from 'node:crypto'
import { acquireAdmission, cleanEnvironment, directory, createReceiver, processIdentity, ADMISSION_TIMEOUT_MS, BLOCK } from './bridge.mjs'

const bridge = new URL('./bridge.mjs', import.meta.url).href
const id = n => n.toString(16).padStart(32, '0')
function fixture(t) {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'offload-admission-'))
  t.after(() => fs.rmSync(home, { recursive: true, force: true }))
  return home
}
function child(code) {
  const proc = spawn(process.execPath, ['--input-type=module', '-e', code], {
    env: { ...cleanEnvironment(), ELECTRON_RUN_AS_NODE: '1' },
    stdio: ['ignore', 'pipe', 'pipe', 'ipc']
  })
  let ready, result, failed
  const prepared = new Promise((resolve, reject) => { ready = resolve; failed = reject })
  const answer = new Promise(resolve => { result = resolve })
  proc.on('message', value => { if (value.ready) ready(); else result(value) })
  let stderr = ''
  proc.stderr.on('data', data => { stderr += data })
  const exited = new Promise((resolve, reject) => {
    proc.once('error', error => { failed(error); reject(error) })
    proc.once('exit', code => code === 0 ? resolve() : reject(new Error(stderr || 'fixture exited ' + code)))
  })
  return { proc, prepared, answer, exited }
}

test('independent processes share the small upload reservation budget', async t => {
  const home = fixture(t)
  const children = [1, 2, 3].map(n => child(`
    import { createReceiver } from ${JSON.stringify(bridge)};
    const dispatch = createReceiver({home:${JSON.stringify(home)},quota:100000});
    process.once('message', () => {
      try { dispatch({protocol:1,op:'begin',id:${JSON.stringify(id(n))},size:40000,sha256:'0'.repeat(64)});
        process.send({ok:true}); } catch (error) { process.send({error:error.message}); }
      process.disconnect();
    });
    process.send({ready:true});
  `))
  await Promise.all(children.map(c => c.prepared))
  for (const c of children) c.proc.send('start')
  const results = await Promise.all(children.map(c => c.answer))
  await Promise.all(children.map(c => c.exited))
  assert.equal(results.filter(r => r.ok).length, 1)
  for (const result of results) if (!result.ok) assert.match(result.error, /quota/)
  assert.equal(fs.readdirSync(path.join(home, '.orca-offload/paired/uploads')).length, 1)
  assert.deepEqual(fs.readdirSync(path.join(home, '.orca-offload/paired/.admission')), [])
})

test('independent processes fill overlapping and disjoint indexed slots', async t => {
  const home = fixture(t), receive = createReceiver({ home })
  const blocks = [Buffer.alloc(BLOCK, 1), Buffer.alloc(BLOCK, 2), Buffer.from('end')]
  const payload = Buffer.concat(blocks), sha256 = createHash('sha256').update(payload).digest('hex')
  const common = { protocol: 1, id: id(1) }
  receive({ ...common, op: 'begin', size: payload.length, sha256 })
  const children = [2, 0, 1, 0].map(index => {
    const runner = child(`
      import { createReceiver } from ${JSON.stringify(bridge)};
      process.once('message', request => {
        process.send(createReceiver({home:${JSON.stringify(home)}})(request));
        process.disconnect();
      }); process.send({ready:true});
    `)
    return { runner, request: { ...common, op: 'chunk', offset: BLOCK * index, base64: blocks[index].toString('base64') } }
  })
  await Promise.all(children.map(({ runner }) => runner.prepared))
  for (const { runner, request } of children) runner.proc.send(request)
  await Promise.all(children.map(({ runner }) => runner.exited))
  assert.deepEqual(receive({ ...common, op: 'seal' }), { sha256, jobWait: 1 })
})

test('separate processes replay one job without launching twice', async t => {
  const home = fixture(t)
  const children = [1, 2, 3].map(() => child(`
    import fs from 'node:fs';
    import { createReceiver } from ${JSON.stringify(bridge)};
    const dispatch = createReceiver({home:${JSON.stringify(home)},quota:1000000,maxResult:1024,
      launch() { fs.appendFileSync(${JSON.stringify(path.join(home, 'launches'))},'fixture\\n');
        return {on(){},unref(){}}; }});
    process.once('message', () => {
      process.send(dispatch({protocol:1,op:'run',id:${JSON.stringify(id(1))},args:['--revision']}));
      process.disconnect();
    });
    process.send({ready:true});
  `))
  await Promise.all(children.map(c => c.prepared))
  for (const c of children) c.proc.send('start')
  assert.deepEqual(await Promise.all(children.map(c => c.answer)), Array(3).fill({ job: id(1), jobWait: 1 }))
  await Promise.all(children.map(c => c.exited))
  assert.equal(fs.readFileSync(path.join(home, 'launches'), 'utf8'), 'fixture\n')
})

test('contending processes keep harmless read-modify-write sections exclusive', async t => {
  const home = fixture(t), root = directory(path.join(home, 'state'))
  const counter = path.join(home, 'counter')
  fs.writeFileSync(counter, '0')
  const children = [1, 2, 3].map(() => child(`
    import fs from 'node:fs';
    import { acquireAdmission } from ${JSON.stringify(bridge)};
    process.once('message', () => {
      for (let n=0;n<3;n++) {
        const release=acquireAdmission(${JSON.stringify(root)});
        try {
          const value=Number(fs.readFileSync(${JSON.stringify(counter)},'utf8'));
          Atomics.wait(new Int32Array(new SharedArrayBuffer(4)),0,0,10);
          fs.writeFileSync(${JSON.stringify(counter)},String(value+1));
        } finally { release(); }
      }
      process.send({ok:true}); process.disconnect();
    }); process.send({ready:true});
  `))
  await Promise.all(children.map(c => c.prepared))
  for (const c of children) c.proc.send('start')
  await Promise.all(children.map(c => c.answer))
  await Promise.all(children.map(c => c.exited))
  assert.equal(fs.readFileSync(counter, 'utf8'), '9')
})

test('dead contenders recover before and after ticket publication without stealing live ownership', async t => {
  const home = fixture(t), root = directory(path.join(home, 'state'))
  for (const published of [false, true]) {
    const owner = child(`
      import fs from 'node:fs';
      import path from 'node:path';
      import { createHash, randomUUID } from 'node:crypto';
      import { acquireAdmission, directory } from ${JSON.stringify(bridge)};
      const root=${JSON.stringify(root)};
      ${published ? 'acquireAdmission(root);' : "fs.mkdirSync(path.join(directory(path.join(root,'.admission')),process.pid+'-'+randomUUID()),{mode:0o700});"}
      process.send({ready:true});
      process.disconnect();
      // Normal process exit deliberately leaves synthetic interrupted state.
    `)
    await owner.prepared
    await owner.exited
    const release = acquireAdmission(root)
    assert.equal(fs.readdirSync(path.join(root, '.admission')).length, 1)
    // A live owner, even one whose PID could have been reused, is never removed.
    assert.throws(() => acquireAdmission(root, 10), /busy/)
    assert.equal(fs.readdirSync(path.join(root, '.admission')).length, 1)
    release()
    assert.deepEqual(fs.readdirSync(path.join(root, '.admission')), [])
  }
})

test('exceptions release admission so another receiver can proceed', t => {
  const home = fixture(t), dispatch = createReceiver({ home, quota: 100000 })
  assert.throws(() => dispatch({ protocol: 1, op: 'unknown' }), /Unknown/)
  assert.deepEqual(dispatch({ protocol: 1, op: 'begin', id: id(1), size: 0, sha256: '0'.repeat(64) }), { accepted: true, base64Block: 45 * 1024, directPull: 2 })
})

// A ticket that a process of this fixture never held, left as if its owner died.
function strand(root, name, { ticket = 1, ageMs = 0 } = {}) {
  const dir = path.join(directory(path.join(root, '.admission')), name)
  fs.mkdirSync(dir, { mode: 0o700 })
  fs.writeFileSync(path.join(dir, 'ticket.json'), String(ticket))
  if (ageMs) { const when = new Date(Date.now() - ageMs); fs.utimesSync(dir, when, when) }
  return dir
}
test('a live contender with an unparsable ticket is still choosing', t => {
  const root = directory(path.join(fixture(t), 'state'))
  const dir = strand(root, `${process.pid}-${randomUUID()}`, { ticket: '' })
  assert.throws(() => acquireAdmission(root, 20), /busy/)
  fs.rmSync(dir, { recursive: true })
  acquireAdmission(root, 50)()
})

const identified = { skip: processIdentity() ? false : 'no process start time on this platform' }

test('a ticket whose PID now belongs to another account does not block requests', { skip: process.getuid() === 0 && 'runs as root' }, t => {
  const home = fixture(t), root = directory(path.join(home, 'state'))
  // PID 1 is alive and not ours: signalling it is refused, not "no such process".
  const stale = [strand(root, `1-${randomUUID()}`), strand(root, `1-${randomUUID()}-${'0'.repeat(16)}`)]
  acquireAdmission(root, 50)()
  for (const dir of stale) assert.equal(fs.existsSync(dir), false)
  const dispatch = createReceiver({ home })
  strand(path.join(home, '.orca-offload/paired'), `1-${randomUUID()}`)
  assert.deepEqual(dispatch({ protocol: 1, op: 'begin', id: id(1), size: 0, sha256: '0'.repeat(64) }), { accepted: true, base64Block: 45 * 1024, directPull: 2 })
})

test('a ticket whose PID was reused by a live process of this account is recognized as stale', identified, t => {
  const home = fixture(t), root = directory(path.join(home, 'state'))
  // The parent is alive and ours, but did not start when this ticket says.
  const stale = strand(root, `${process.ppid}-${randomUUID()}-${'0'.repeat(16)}`)
  const before = performance.now()
  acquireAdmission(root, 2000)()
  assert.ok(performance.now() - before < 1500)
  assert.equal(fs.existsSync(stale), false)
})

test('a live owner is identified by its start time and never evicted', identified, t => {
  const home = fixture(t), root = directory(path.join(home, 'state'))
  const release = acquireAdmission(root)
  const [name] = fs.readdirSync(path.join(root, '.admission'))
  assert.equal(name.split('-').at(-1), processIdentity())
  assert.match(name, new RegExp(`^${process.pid}-[a-f0-9-]{36}-[a-f0-9]{16}$`))
  assert.throws(() => acquireAdmission(root, 20), /busy/)
  assert.deepEqual(fs.readdirSync(path.join(root, '.admission')), [name])
  release()
})

test('a ticket without a start time is trusted while its PID lives, unless it predates this boot', t => {
  const home = fixture(t), root = directory(path.join(home, 'state'))
  const current = strand(root, `${process.ppid}-${randomUUID()}`)
  assert.throws(() => acquireAdmission(root, 20), /busy/)
  assert.equal(fs.existsSync(current), true)
  fs.rmSync(current, { recursive: true })
  const earlier = strand(root, `${process.ppid}-${randomUUID()}`, { ageMs: os.uptime() * 1000 + 86400000 })
  acquireAdmission(root, 50)()
  assert.equal(fs.existsSync(earlier), false)
})

test('names that are not tickets neither block requests nor get removed', t => {
  const home = fixture(t), dispatch = createReceiver({ home })
  dispatch({ protocol: 1, op: 'begin', id: id(1), size: 0, sha256: '0'.repeat(64) })
  const locks = path.join(home, '.orca-offload/paired/.admission')
  fs.writeFileSync(path.join(locks, '.DS_Store'), '')
  fs.mkdirSync(path.join(locks, 'notes'))
  assert.deepEqual(dispatch({ protocol: 1, op: 'begin', id: id(2), size: 0, sha256: '0'.repeat(64) }), { accepted: true, base64Block: 45 * 1024, directPull: 2 })
  assert.deepEqual(fs.readdirSync(locks).sort(), ['.DS_Store', 'notes'])
})

test('admission gives up before the source stops waiting for the request', () => {
  const source = fs.readFileSync(new URL('../src/pairing.rs', import.meta.url), 'utf8')
  const [, clientTimeout] = /"--timeout-ms",\s*"([0-9]+)"/.exec(source)
  assert.ok(ADMISSION_TIMEOUT_MS + 2000 <= Number(clientTimeout), `${ADMISSION_TIMEOUT_MS} vs ${clientTimeout}`)
})
