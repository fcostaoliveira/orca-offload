import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawn } from 'node:child_process'
import { acquireAdmission, cleanEnvironment, directory, createReceiver } from './bridge.mjs'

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
  assert.deepEqual(await Promise.all(children.map(c => c.answer)), Array(3).fill({ job: id(1) }))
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
      import { randomUUID } from 'node:crypto';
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
  assert.deepEqual(dispatch({ protocol: 1, op: 'begin', id: id(1), size: 0, sha256: '0'.repeat(64) }), { accepted: true })
})
