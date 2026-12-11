# Offload through Orca pairing (experimental)

This transport uses the source's saved Orca Server connection instead of SSH.
No SSH login, SSH key exchange, SSH port, custom listener, or copied phone token
is involved. The existing Git snapshot, preview, checkpoint, restore, and launch
receipt checks apply to both transports.

**Trust boundary:** granting a source access to the receiver is equivalent to
granting code execution as the destination OS account. Source checkpoint review
prevents an ordinary handoff from silently trusting an agent-written note, but
is not destination-side authorization: a compromised source or another holder
of its Orca grant can call the receiver directly. Use a dedicated account and
least-privilege destination agent permissions. Do not share that account with
untrusted people or agents. See [Security model](SECURITY.md) for the remaining
paired upload argv exposure and revocation requirements.

## Current Orca API limitation

The CLI currently exposes worker requests as `orca plugin dev request`, and
**refuses installed plugins** for this command. Consequently, this first version
requires an approved **development receiver plugin** on the destination. This is
not yet a catalog-installed pairing transport. A public installed-plugin request
API would remove that deployment restriction.

The source must have its own pairing grant to the destination. Having both hosts
paired with a phone does not give either computer the other's access. Pair using
Orca's Remote Orca Servers flow; do not copy the phone's token or put an access
link in an Offload config. The source CLI's `--environment` chooses the connection.
Its availability determines connectivity: this code does not establish a new
Relay route or guarantee that a phone-only Relay route works between computers.
Use `orca repo list --environment DESTINATION_ID --json` to verify that route.

## Setup without SSH

First establish a reachable network path between the computers. See
[Minimal Tailscale setup](TAILSCALE.md) for a setup that preserves existing DNS
and internet routing, including Twingate coexistence checks. A host visible on
your phone through Orca Relay is not proof of this desktop-to-desktop route.

1. In an **Orca terminal on each computer**, run:

   ```sh
   curl -fsSL https://github.com/fcostaoliveira/orca-offload/releases/latest/download/install.sh | sh
   ```

   This downloads verified, prebuilt release assets. No compiler, checkout or
   GitHub login is needed. It prints the installed revision and receiver path;
   both computers should report the same revision. To pin an older release,
   download its `install.sh` asset instead of `latest`; each published script
   defaults to its own release version.

2. When the installer asks to enable the receiver, review its access and answer
   **yes**. This grants the receiver code access as that OS account; it is not a
   restricted filesystem sandbox. The installer also adds the Mobile actions.
   It does not answer agent trust prompts or start a transfer. If you decline,
   the files stay installed but the receiver is not enabled; rerun to enable it.
   Keep `~/.local/share/orca-offload/releases` in place: it holds the receiver code.

3. Pair the destination with the **source's Orca**, using Settings → Remote Orca
   Servers → Add Server. On the source, find its saved ID:

   ```sh
   orca host list --json
   orca repo list --environment DESTINATION_ID --json
   "$HOME/.local/bin/orca-offload" pair DESTINATION_ID /Users/YOU/.local/share/orca-offload/receiver
   ```

   `pair` accepts an unambiguous saved name or ID and pins the stable ID. It
   then checks that the receiver plugin running in the destination's Orca was
   loaded from this build's receiver files, that the destination helper has
   this build's revision, that the receiver has quota free for a handoff, and
   Git and Orca runtime readiness. Only then does it save the destination
   preference. Preview checks the destination login for
   each selected agent (Claude or Codex), and Start checks again before checkpointing.
   Pairing does not
   itself exchange pairing codes. It invalidates any previous Mobile selection.
   A failure never attempts SSH and never changes the saved preference.
   Run `orca-offload doctor --paired` to repeat these checks later.
   Use the **destination's** receiver path printed by its installer above.

4. Register a clone of the source project's Git origin on the destination. On
   the source, install Mobile actions and create a disposable workspace:

   ```sh
   "$HOME/.local/bin/orca-offload" create-test-workspace SOURCE_REPO_ID
   # Or choose Claude:
   "$HOME/.local/bin/orca-offload" create-test-workspace SOURCE_REPO_ID --agent claude
   ```

   Run one of these commands, inspect the reported agent terminal, and answer its trust prompt yourself.
   For a single workspace, open **Offload this workspace** (`orca-offload offload-here`) there, review the agent and destination, and confirm to queue it.
   For batch selection, keep a separate control workspace open. From it, **Preview** / `setup` uses
   the saved paired destination. Preview uploads a disposable throughput probe
   but does not transfer your workspace or close its agent. Only **Offload
   selected** prepares a handoff saved by **Preview**. When **Status** reports
   `awaiting-review`, choose **Review checkpoints** on the source. Read the actual
   note and type `yes` to permit source close and transfer; `no` refuses and
   leaves the source open. Enter or disconnecting does not approve. This same
   review step follows **Offload this workspace**.

### After updating

Orca keeps running the receiver plugin it loaded until that plugin is loaded
and approved again. Installing a newer helper or newer receiver files does not
change the running receiver. The running receiver reports a digest of its own
`bridge.mjs`, `runner.mjs` and `worker.ts`, taken when Orca loaded it, and
`pair` and `doctor --paired` compare that digest with the receiver files this
build was made from. If the `receiver_plugin` check fails, run this on the
destination with its receiver directory, review the access and fingerprint
Orca reports, then approve them:

```sh
orca plugin dev load "$HOME/.local/share/orca-offload/receiver" --json
orca plugin dev load "$HOME/.local/share/orca-offload/receiver" --approve FINGERPRINT
```

Rerunning the release `install.sh` on the destination does the same and asks
before approving. A receiver from v0.5.4 or earlier cannot report its digest
or quota; the check then fails with the same step, and a handoff stops before
closing the source terminal.

`pair --clear` removes Offload's preference and invalidates the previous Preview,
returning `setup` to SSH selection. It does not revoke the Orca pairing grant or
unload the receiver. To revoke receiver access, unload it with
`orca plugin dev unload "$HOME/.local/share/orca-offload/receiver"` on the destination; revoke
the source's Orca grant separately using Orca's pairing controls.

For explicit batch configuration, use [config.paired.example.json](config.paired.example.json)
with `preview CONFIG` and `start CONFIG`. Paired and SSH fields cannot be mixed.

## Transfer and recovery

Approval is bound to the exact checkpoint and snapshot digests and source session.
Neither Preview nor Retry approves a checkpoint. To correct a note, changed
source files, abandon the batch before any source close request and start a fresh
one; do not edit an approval file. A declined item is terminal and releases its
workspace for a fresh handoff even if other items in the batch were approved.
For a changed source in a partially completed batch, Review checkpoints and
decline that item before preparing its fresh handoff. Once source approval
has been recorded, normal transfer retries reuse it only for unchanged content.
The destination launches with fixed instructions referencing a private checkpoint
file, rather than putting the note in launch arguments or treating it as authority.

The receiver offers only fixed Offload helper operations, never a caller-chosen
executable or shell command. Payloads are uploaded in 32 KiB chunks, bounded to
512 MiB, then checked against their SHA-256 digest before execution. Duplicate
identical chunks are accepted; conflicts and out-of-order chunks are rejected.
This CLI transport favors compatibility over throughput: every chunk makes a
separate Orca request. The Preview probe includes that overhead.
Paired Preview uses a 128 KiB probe (SSH keeps its 2 MiB probe); its estimate is
approximate and includes helper startup and RPC overhead.

Each helper invocation has a job ID. A detached runner writes a durable result
under `~/.orca-offload/paired/jobs/ID`, independently of the plugin worker.
Replaying the same job ID cannot launch a second job. If acknowledgement is lost,
Offload reports the ID and uncertainty instead of silently resubmitting. Inspect
the destination job receipt and, for a handoff, `~/.orca-offload/incoming/TRANSFER_ID`
before using batch retry. A runner or machine crash can leave an unresolved job;
it is not automatically restarted. The existing receiver refuses to repeat an
uncertain workspace creation/agent launch.

Successful jobs release their uploaded blobs and full job directories after
committing compact request-hash receipts in `paired/receipts/ID`. Repeated `run`
and `release` requests remain safe; polling a released job returns
`{done:true,ok:true,released:true}` without its discarded stdout. Release only
after consuming the result. Receipts are never automatically evicted.

Failed or interrupted jobs/uploads stay for inspection. The 1 GiB quota includes
state files, declared upload bytes, bounded result reservations, receipts, and a
4 KiB charge per filesystem entry. Results allow at most 8 MiB of output; each
running job conservatively reserves six times that for JSON escaping plus
bookkeeping. Once its result is committed, a job is charged that result's
actual size instead, so retained completed jobs, including those kept by
receivers before v0.5.2, do not exhaust the quota. The `receiver_quota` check of
`pair` and `doctor --paired` fails unless the free quota covers one running
job's reservation (about 48 MiB) plus a 64 MiB upload, about 112 MiB in all.
A handoff asks again with its actual snapshot size just before it closes the
source terminal, and stops with the terminal still open if the upload and its
job would not fit. That answer reserves nothing, so a concurrent handoff from
another source can still take the space first. There are at most 1,024 unreleased jobs
and 1,024 uploads; releasing successful jobs frees those slots. Empty metadata
directories and interrupted temporary writes recover on retry with the same ID.
A committed job request is never relaunched, including a crash before runner
startup; inspect uncertain jobs manually. After checking that no transfer/runner
is active, remove obsolete failed/uncertain job and upload directories manually.
Receipts consume quota over time; deleting one removes its replay protection, so
never remove it while requests may still be in flight. Both endpoints must remain
running for a transfer;
the phone does not carry file data and can disconnect after queuing it.

Runner/helper environments use an explicit destination-account allowlist:
`HOME`, `PATH`, `USER`, `LOGNAME`, `TMPDIR`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TZ`,
`XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_RUNTIME_DIR`, `SSH_AUTH_SOCK`, `CODEX_HOME`,
`CLAUDE_CONFIG_DIR`, `ORCA_CLI_COMMAND`, and `ORCA_USER_DATA_PATH`. `ORCA_BIN` is
derived from the session CLI command, then the destination's explicit `ORCA_BIN`,
then `orca-ide` on Linux or `orca` on macOS. The runner alone receives
`ELECTRON_RUN_AS_NODE=1`. Remote routing, caller-session, interpreter, loader,
and Git override variables are removed. RPC data cannot supply environment keys.
Trusted custom PATH entries and local profile directories remain supported, as
do symlinked helper installs whose resolved executable is account/root-owned and
not group/other writable. This is not a sandbox against the destination account:
its approved paths and profiles remain trusted, and executable replacement by
that account between validation and execution is outside this boundary.
Custom installations requiring additional environment variables need explicit
allowlist review. Receiver requests sharing HOME serialize admission and state
changes through private filesystem tickets, including across Orca profiles.
Detached helpers still run concurrently after admission. Dead owners are cleaned
up automatically; live or reused PIDs are never evicted on a timeout, which instead
returns a busy message so the caller can retry later. Profiles share quotas and job identities, not
isolated receiver storage. See [the exercised concurrency boundary](receiver/CONCURRENCY.md).

## Validation

To build from source instead of using release binaries, check out the same commit
on both hosts, run `cargo build --locked --release`, and install
`target/release/orca-offload` into `~/.local/bin`. Load that checkout's `receiver`
directory using `orca plugin dev load` and approve the access Orca reports.
Use its absolute destination path with `pair`. Development build revisions must
match; do not mix these with a published release binary.

```sh
cargo test --locked
cargo build --locked
OFFLOAD_TEST_BINARY="$PWD/target/debug/orca-offload" python3 -m unittest discover -s tests -v
orca plugin validate receiver --json
orca plugin test receiver --json
```

The acceptance suite uses actual receiver processes, Rust helpers and Git, with
a simulated Orca CLI transport. It covers file integrity, staged and unstaged
edits, no SSH fallback, request loss, worker exit, replay, invalid config, and
receiver input bounds. A two-host live pairing/Relay rehearsal remains necessary;
passing these tests is not proof of a particular network route or Mobile version.
