# Offload through Orca pairing (experimental)

This transport uses the source's saved Orca Server connection instead of SSH.
Orca carries control requests. Compatible peers can transfer snapshot bytes over
an encrypted TCP connection opened by the destination. Both paths use the
existing snapshot, preview, checkpoint, restore and launch receipt checks.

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
   each selected agent (Claude, Codex or Mistral Vibe), and Start checks again before checkpointing.
   Pairing does not
   itself exchange pairing codes. It invalidates any previous Mobile selection.
   A failure never attempts SSH and never changes the saved preference.
   Run `orca-offload doctor --paired` to repeat these checks later.
   Use the **destination's** receiver path printed by its installer above.

4. Register a clone of the source project's Git origin on the destination.
   If the destination has none, the picker lists the workspace as having no clone yet. Selecting it offers to clone the origin there, under the destination home at the same place relative to home as on the source, and to add it to the destination's Orca. SSH and HTTPS forms of one origin (`git@host:owner/repo.git`, `https://host/owner/repo`) count as the same repository, and if cloning over one fails the destination tries the other, so the destination account needs to be able to fetch it over at least one of them. Local-path, `file://` and other transports are refused, so are hidden directories, `bin` and macOS `Library`/`Applications` as the location, and an existing directory at that place is reused only if it is already a clone of the same origin. On the source, install Mobile actions and create a disposable workspace:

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
`bridge.mjs`, `pull.mjs`, `runner.mjs` and `worker.ts`, taken when Orca loaded it, and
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

From the source, `orca-offload doctor --paired --fix` does all of this for a
release build. When `paired_helper_revision` fails it opens a terminal on the
destination through Orca, downloads this build's own release `install.sh`,
verifies it against the release `SHA256SUMS` and runs it with `--no-setup`;
then it loads the receiver there. If Orca asks for approval, `--fix` shows what
the receiver would be granted, prints the exact `orca plugin dev load …
--approve …` command for you to run, and exits with status 3. It never approves
the receiver itself: approval grants code execution on the destination, and a
prompt cannot tell your answer from one typed by an agent. The installer it runs
there uses `--no-agents`, so the destination's agent CLIs are left as they are. It repairs only these two checks: logins,
quota and Git stay with the destination's owner. The receiver must be at the
installer's location, `~/.local/share/orca-offload/receiver`, and a
development build refuses because it has no release to download.

`doctor --paired` first asks the destination's Orca for its status. A
destination that is asleep or offline is one failing `destination_online` check,
reported in seconds, instead of several retried receiver requests.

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
source files, abandon the batch and start a fresh
one; do not edit an approval file. A declined item is terminal and releases its
workspace for a fresh handoff even if other items in the batch were approved.
For a changed source in a partially completed batch, Review checkpoints and
decline that item before preparing its fresh handoff. Once source approval
has been recorded, normal transfer retries reuse it only for unchanged content.
The destination launches with fixed instructions referencing a private checkpoint
file, rather than putting the note in launch arguments or treating it as authority.

Before the source closes, the receiver reports whether the filesystem holding
its worktrees ignores letter case or Unicode normalization, or rejects non-UTF-8
file names, and Preview refuses a tree it
could not hold; it also refuses changed Git LFS or other filter-managed files,
which would arrive as pointers. A paired macOS destination is normally
case-insensitive. Update the helper and receiver on both hosts together: a
destination that does not report these capabilities is refused by name. If the
destination reports a failed restore, it resets its new worktree and says that
nothing was launched, so the same batch can be retried after correcting the
destination. That reset deletes anything created by hand in the new
worktree during the restore, so leave it alone until the batch is launched. The restored worktree uses the source branch name when it is free
there, without upstream tracking. See the README's operating notes for details.

The receiver offers only fixed Offload helper operations, never a caller-chosen
executable or shell command. An upload declares its size (up to 512 MiB) and
SHA-256 before reserving space. The receiver's `begin` reply advertises its
supported upload paths.

For a direct upload the source binds a temporary listener to the address its OS
routes to the destination's saved Orca endpoint. The source firewall must allow
one inbound TCP connection from the destination to an ephemeral port on that
address (for example, on Tailscale). The destination needs outbound TCP. Orca
carries the address, port and job controls. The receiver generates a fresh
256-bit key and returns it in the authenticated Orca reply. The receiver proves
possession before the source sends file bytes. AES-256-GCM protects each frame
and acknowledgement. The receiver acknowledges a frame after committing its
bytes and coverage to disk. The listener stays open during the Orca pull request
(normally about half a second). When the reply arrives, the source waits up to
three more seconds for authentication and closes the listener as soon as the
receiver authenticates.

When the saved endpoint is a public address or relay, the route often selects
the source's LAN address. If the destination cannot reach that address, each
upload spends about three seconds waiting before falling back. Set
`ORCA_OFFLOAD_NO_DIRECT=1` to skip this wait and use Orca from the start.

If the endpoint is unavailable or the stream breaks, the source reports the
fallback and resumes over Orca from the receiver's confirmed offset. The Orca upload path
uses 45 KiB base64 blocks where supported. A source can send four at once. The receiver records
which offsets reached disk before acknowledging them, and checks every block
and the whole-file SHA-256 before sealing. Identical retries succeed and
conflicting bytes are refused. A v0.6.1 source or receiver uses the original
in-order 32 KiB hex requests. Doctor continues to check the installed revisions.
A request that the receiver treats the same however often it arrives (upload
begin, chunk and seal, job poll and release) is sent up to four times, with a
pause of 0.5, 1 and 2 seconds between attempts, before the handoff is given
up. An uncertain run is never resubmitted. If a freshly downgraded receiver
explicitly rejects the new run fields before starting a job, the source sends
the original request format once using the same job ID and upload.
Paired Preview uses a 360 KiB probe (eight full base64 blocks). SSH uses 2 MiB.
To time a larger transfer to the saved paired destination, run this on the source:

```sh
orca-offload probe 8388608
```

The argument is a byte count from 1 through 536870912. The command uploads
random bytes to the destination's `_probe` job, checks the count it returns
and prints the upload path and bytes per second. For example, use
`orca-offload probe 67108864` to measure a 64 MiB snapshot on a direct link.
Timing includes upload, verification, helper
startup, polling and release. A successful release removes the temporary
upload and job. The receiver retains its standard replay-protection receipt.

Each helper invocation has a job ID. A detached runner writes a durable result
under `~/.orca-offload/paired/jobs/ID`, independently of the plugin worker.
Replaying the same job ID cannot launch a second job. If acknowledgement is lost,
Offload reports the ID and uncertainty instead of silently resubmitting. Inspect
the destination job receipt and, for a handoff, `~/.orca-offload/incoming/TRANSFER_ID`
before using batch retry. A job is never restarted. The runner records its
process in the job directory, and the receiver reports a job as failed when:

- its runner exited without a result (crash, kill, reboot). The helper may or
  may not have finished, so inspect before retrying;
- its runner had not started 60 seconds after the request. The receiver then
  takes the job over first, so a runner that starts late cannot run the
  helper, and a retry is safe.

A helper that exceeds its time limit (90 seconds, or 30 minutes for a receive)
or its output limit is killed together with every process it started. The
existing receiver refuses to repeat an uncertain workspace creation/agent launch.

Successful jobs release their uploaded blobs and full job directories after
committing compact request-hash receipts in `paired/receipts/ID`. Repeated `run`
and `release` requests remain safe. Polling a successful released job returns
`{done:true,ok:true,released:true}` without its discarded stdout. Receipts are
never automatically evicted.

A receiver advertises bounded job waits in its status, seal and run replies.
Once the source has seen this capability for the selected receiver, it asks
`run` to wait up to 2.5 seconds for the result. A job that finishes later is
collected through polls that each wait up to 4 seconds on the destination.
The receiver releases its admission lock while it waits. The detached runner
can finish without another plugin request. A host that dispatches only one
handler at a time can queue other requests behind the remaining wait (up to
2.5 seconds for run or 4 seconds for poll). Older receivers use
the original run, poll and release sequence.

For a successful read-only check (doctor, repository list, agent readiness,
base check or Preview's probe), the receiver can copy the result into the run
reply, commit its replay receipt and remove the job. If that reply is lost,
retrying the check submits a fresh job. Restore and launch, the explicit
`probe N` command, and any result collected by polling keep explicit release
after collection.

The source releases a failed job, with its upload, only after it has saved the
job's error in the batch's `state.json` (or printed it, for a direct command);
the receipt remembers the failure. If the source stops before that, the
destination keeps the job and its error. It discards an
upload it could not finish or whose job was refused. What a source that
stopped responding leaves behind is handled by the receiver: an upload that no
job uses and nobody has written to for 24 hours is removed, and a job that can
no longer produce a result is given a failed one as described above. Until
then an unfinished upload reserves its full declared size, not the bytes
received. A request for an upload that is gone is answered with `Upload not
found … start the transfer again`, and the source does not repeat it. A finished
job that no source collected for 24 hours, for example one whose batch was
abandoned or whose source stopped, is released by the receiver with its upload;
its receipt keeps whether it failed and the start of its error.

The 1 GiB quota includes state files, declared upload bytes, bounded result
reservations, receipts, and a 4 KiB charge per filesystem entry. Results allow
at most 1 MiB of output, so that a result still fits in the 8 MiB reply the
source can read after JSON escaping; each running job conservatively reserves
six times that plus bookkeeping. Once its result is committed, a job is charged that result's
actual size instead, so retained completed jobs, including those kept by
receivers before v0.5.2, do not exhaust the quota. The `receiver_quota` check of
`pair` and `doctor --paired` fails unless the free quota covers one running
job's reservation (about 6 MiB) plus a 64 MiB upload, about 70 MiB in all.
A handoff asks again with its actual snapshot size just before it closes the
source terminal, and stops with the terminal still open if the upload and its
job would not fit. That answer reserves nothing, so a concurrent handoff from
another source can still take the space first. There are at most 1,024 unreleased jobs
and 1,024 uploads; releasing successful jobs frees those slots. Empty metadata
directories and interrupted temporary writes recover on retry with the same ID.
A committed job request is never relaunched, including a crash before runner
startup. Jobs started by a receiver of v0.5.4 or earlier recorded no runner process;
if such a runner died, its job keeps its reservation. After checking that no
transfer/runner is active, remove those job directories, with their uploads,
manually.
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
Detached helpers still run concurrently after admission. A ticket names its
owner by PID and process start time, so a ticket left by a process that died is
removed even after a reboot or after its PID was reused, including by another
account. A live owner is never evicted. A request that cannot be admitted
within 7 seconds returns a busy message, before the source's 10-second request
limit; the source repeats requests that are safe to repeat. Profiles share quotas and job identities, not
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
edits, no SSH fallback, lost and repeated requests, worker exit, replay,
invalid config, a receiver from another release, and receiver input bounds. A two-host live pairing/Relay rehearsal remains necessary;
passing these tests is not proof of a particular network route or Mobile version.
