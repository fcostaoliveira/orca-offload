# Receiver concurrency boundary

Inspected the installed **Orca 1.4.295** Linux runtime read-only. No plugin was
loaded/restarted, no second application profile was launched, and no live handoff
was performed. These observations describe that build; they are not a guarantee
for every supported Orca version.

## Runtime evidence

The installed `resources/app.asar` contains these relevant modules:

- `out/main/chunks/main-startup-DyzBFzvd.js`: discovery function `HCa` replaces
  an earlier valid discovery with the same plugin key when a development folder
  is discovered. The key comes from the manifest/publisher, not a request or
  source-session ID. Worker factory `b1c` forks `plugin-host-entry.js` as a child
  process. Its `d1c` environment builder inherits approved account variables
  including HOME and sets the local `ORCA_USER_DATA_PATH` profile separately.
- `out/main/chunks/main-lazy-plugins-B0Y_VHKY.js`: worker manager `Vm` stores both
  active workers and pending activations by `pluginKey`. `ensureActive` returns
  the existing handle or pending task for the same specification. A changed
  specification awaits deactivation before replacement in that path. The panel
  request bridge calls the service's worker resolver and then `requestFromPanel`.
- `out/main/main-runtime.js`: each plugin service owns its worker controller
  and discovers plugins from its `userDataPath` and development-folder settings.
  Single-instance messaging explicitly supports another development instance
  with a different profile (`--worktree-profile` or `ORCA_DEV_USER_DATA_PATH`).
- Unpacked `out/main/plugin-host-entry.js`: IPC messages invoke async request
  handlers, but the receiver's registered callback calls synchronous `dispatch`.
  It does not yield during quota checking and reservation persistence. Ordinary
  simultaneous calls to one mounted receiver therefore serialize that section.

Consequently, ordinary source callers addressing one stable plugin key in one
runtime/profile reuse one worker. This is **not a HOME-wide process singleton**:
separate supported profiles, or separately approved differently keyed plugins,
have separate controllers/processes and may inherit the same HOME. Lifecycle
and profile isolation should not be used as the receiver's storage lock.

SHA-256 identities for the inspected source bytes, in the order above:

| Module | SHA-256 |
| --- | --- |
| main-startup | `a1172ed5454aa6fe41995bc6b913d4398a1facf0e45bd5244b120fe71a0172eb` |
| main-lazy-plugins | `b5edda40d4e38e7c03808770b4fd01899565c2a551ab60f439d168a83f43b09a` |
| main-runtime | `0f5f9706e5415d220b63bf8a477a1f1e87f1eb598c84b69ae1111eb6f1491062` |
| plugin-host-entry | `56a091f1fe9c7d1b0f5e092f3b2cab06c63aa4a23fa8f271d75b4bd6770f0d3f` |
| installed orca-testing.mjs | `c3cb8609912f6ea1fe2ce467d7ef2959c3f50fd24b023d6ffae2befe93285b96` |

## Exercised boundary

`concurrency-sdk.test.ts` uses the real installed `orca/testing` mount and asserts
its module resolves to the shipped `plugins/declarative/orca-testing.mjs`.
`orca plugin test receiver --json` loads it through that installation's normal
test hooks. The mount runs inside the test process; it is not a second production
Orca process. Its worker registers the real `createReceiver` dispatch with local
test limits and a harmless launch recorder. These controls are not RPC fields.

- Four simultaneous Promise upload requests share a 100,000-byte quota; exactly
  one 40,000-byte reservation succeeds, without uploading those bytes.
- Simultaneous job requests share a 200,000-byte quota and 1,024-byte output cap;
  only one is admitted. Replay does not relaunch; repeated release frees capacity
  and preserves replay protection.
- `admission.test.mjs` separately starts ordinary Node fixture processes sharing
  one temporary HOME. Simultaneous requests enforce the same quota and job
  identity. A small delayed read/modify/write counter verifies exclusive critical
  sections across three processes.
- Fixture processes exit normally while deliberately leaving an owner directory
  before or after ticket publication. Subsequent admission recovers those dead
  owners. A live contender times out without removing the current owner's ticket.

## Admission and recovery

Every bridge operation uses a filesystem bakery lock under `paired/.admission`.
A unique PID/UUID directory announces a contender before it chooses a positive
ticket; it waits for choosing contenders and earlier ticket/name pairs. Ticket
publication is atomic. The request's synchronous state changes finish before
its ticket is removed. Detached helper execution does not retain this lock.

Dead-owner recovery removes only a uniquely named contender whose PID no longer
exists. It cannot remove a new successor's shared lock by racing a stale PID
check. Errors release the current ticket. A live PID, including a reused PID,
is treated conservatively as active; after ten seconds admission fails busy
rather than evicting it. Rare PID reuse may require inspection of the retained
ticket. Quotas include ticket filesystem overhead, so competing admissions can
temporarily reduce available capacity.

This uses local POSIX filesystem visibility and process liveness on Linux/macOS,
without an external lock utility. Tests ran on Linux; macOS was not executed.
It does not coordinate machines sharing a network-mounted HOME, independently
killed threads inside a surviving Node process, or older receiver versions that
do not use these tickets. All participating receiver profiles must use the new
code. Profiles still share the same quota, upload/job ID namespace and receipts;
the lock does not provide authorization or profile data isolation.
