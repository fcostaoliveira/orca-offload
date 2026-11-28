# Orca Offload POC

Trigger a batch transfer from Orca Mobile to your existing Remote Orca Server. The prototype uses an Orca Mobile Quick Command and an SSH connection under your existing account. It creates server-owned Orca worktrees and launches fresh Codex sessions with task checkpoints.

## Native Rust helper

Build with `cargo build --locked --release`, or download the matching Linux or macOS binary archive from a successful Rust workflow run and extract it. Install the executable on both hosts outside the repositories. Point `remote_binary` in the client configuration at the server executable's absolute path. Use the same workspace mappings and SSH alias as the Python example. On mobile, replace `python3 /absolute/offload.py` in the Quick Commands below with `/absolute/orca-offload`. Both endpoints need Git, SSH and the configured Orca CLI. The native helper streams bundles, patches and file contents via temporary files.

Run the same acceptance tests locally with `OFFLOAD_TEST_BINARY="$PWD/target/release/orca-offload" python3 -m unittest discover -s tests -v`.

## Python reference setup

1. Use Linux or macOS with Python 3.9+, Git 2.31+, and a current Orca CLI on both machines. Verify `orca status --json` on the PC and from a noninteractive SSH shell on the server. Set `ORCA_BIN` or add the correct Orca binary to that shell's PATH if needed. Orca and Codex must already work on the server. Pair your phone with both machines.
2. Copy `offload.py` onto both machines, outside the repositories. Configure an SSH alias for the server and verify noninteractive access with `ssh -o BatchMode=yes my-orca-server true`. The destination Orca and the SSH account should use the same OS user and Orca profile.
3. Copy `config.example.json` to `config.json` on the PC and replace the examples. This POC uses an explicit batch list. Include each active local workspace you want to move. Use the PC's `orca terminal list --worktree path:/absolute/worktree --json` for its single Codex terminal handle, and the server's `orca repo list --json` for the registered repository ID. Use absolute paths. Source and destination must report identical Git origin URLs. Prefer disposable tasks and a small repo for the first run.
4. Validate on the PC with `python3 /absolute/offload.py preview /absolute/config.json`. The probe uploads 2 MiB of random data to your server. The preview reports compressed payload size and estimated upload time. The estimate includes probe connection overhead and excludes checkpoint, restore, and launch time. Select each untracked file explicitly. Review tracked changes too before transmitting.

## Mobile Quick Commands

On the **source PC** session in Orca Mobile, save these as Terminal Commands that run in a new tab. Open the Quick Command from a control workspace outside the batch, since the prototype requires one terminal per source workspace.

| Name | Command |
| --- | --- |
| Preview offload | `python3 /absolute/offload.py preview /absolute/config.json` |
| Offload all selected | `python3 /absolute/offload.py start /absolute/config.json` |
| Offload status | `python3 /absolute/offload.py status` |
| Retry offload | `python3 /absolute/offload.py retry` |

Start queues a detached process on the PC. Each item waits for an idle Codex terminal, asks it to write a continuation note, closes that terminal after the note is ready, snapshots the Git worktree, and passes the snapshot to the server. Approve the checkpoint write on the PC if your Codex sandbox requires it. Avoid editing the source while the handoff runs.

Switch Orca Mobile to the destination server and open the `offload-…` worktree shown in status. Status “launched” records a successful Orca launch response. Confirm in the destination session that Codex acted on the prompt.

## Retry and scope

- A retry uses the saved snapshot after the source stops. Completed items are skipped. The server also records the transfer ID, so a lost SSH response after a recorded launch does not cause a second launch.
- If the server lost its result while creating the worktree or launching the agent, the helper stops that item with an ambiguous status. Inspect the server before any manual recovery. The POC deliberately leaves the prior result for inspection rather than attempting another launch.
- If checkpointing fails before the source terminal closes, inspect that session and retry once it is idle. Later failures can leave the source agent closed with its files intact. Check server status before manually resuming local work.
- POC scope is one explicitly selected Codex terminal per worktree, no unresolved merges or submodules, and small snapshots kept in memory. Ignored files, provider credentials, conversation history and running jobs are outside snapshot scope. The helper does not build or run repository setup hooks. Source and destination snapshots contain your code and handoff notes until you remove the corresponding directories under `~/.orca-offload` on each machine.
- The first-live-run compatibility check is the installed Orca CLI's JSON payloads for `terminal list` and `worktree show`, and its launch settings for Codex. Use your usual sandbox and agent approval preferences.

## CI and live verification

Run the automated suite with:

```sh
python3 -m unittest discover -s tests -v
```

GitHub Actions runs on pushes and pull requests. The matrix covers Linux and macOS on Python 3.9, 3.12 and 3.14. A separate Linux job runs the same suite through an isolated loopback OpenSSH server with ephemeral keys and host-key verification. The tests exercise real Git repositories, staged and unstaged binary changes, local commits, an incremental bundle, selected and ignored files, batch retry, corrupt input and an ambiguous launch. Orca and Codex are simulated at the CLI boundary.

For a live run, prepare two disposable source worktrees with Codex sessions and a separate config pointing to the existing server. Run the smoke script from the source PC or a trusted runner with access to that Orca runtime and SSH profile:

```sh
python3 tests/live_smoke.py /absolute/config.live.json
python3 tests/live_smoke.py /absolute/config.live.json --execute
```

For the Rust helper, set `OFFLOAD_TEST_BINARY` to the installed binary before running the live smoke script. The live smoke script fails unless Orca accepts all remote launches. It uses real sessions and closes the selected source terminals. To verify that Codex received the handoff and mobile reconnection works, open the resulting worktrees on your phone and check that the remote agents acted on their checkpoints. The hosted jobs require no real workspace credentials.
