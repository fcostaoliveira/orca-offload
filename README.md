# Orca Offload

Move work from your PC to your existing Orca Server using a Quick Command in Orca Mobile. The Rust helper checkpoints the selected Codex sessions, transfers Git state over SSH, and starts a fresh Codex session in each restored worktree. You supply the batch through a configuration file. Each worktree needs one local Codex terminal.

## Install on both computers

Use the same helper version on the source and server. Download the archive matching each machine from a successful **Rust** run. Choose `orca-offload-Linux-X64` for Linux x86-64 or `orca-offload-macOS-ARM64` for Apple silicon. [GitHub Actions builds](https://github.com/fcostaoliveira/orca-offload/actions/workflows/rust.yml)

Unpack the downloaded ZIP into a temporary directory. From that directory run:

```sh
tar -xzf orca-offload.tar.gz
mkdir -p "$HOME/.local/bin"
install -m 755 orca-offload "$HOME/.local/bin/orca-offload"
"$HOME/.local/bin/orca-offload" --help
```

Alternatively, build on each machine with `cargo build --locked --release` and install `target/release/orca-offload` at the same location. Git 2.31+, SSH, and a working Orca CLI are required on both machines. Authenticate Codex on the server and pair Orca Mobile with each host.

## Configure one disposable workspace

1. Open a small Git worktree on the PC with one Codex terminal. In that worktree, create `handoff-marker.txt` containing a unique phrase. Ask the source agent to include this next action in its handoff note: “Read handoff-marker.txt and report its contents.” Stage an edit to a tracked file, then make a second edit to the same file without staging. Keep other processes from changing the worktree during transfer.
2. Register a clone with the same Git origin URL on the destination Orca Server. Configure an SSH alias for your own account on that host. From a separate terminal on the **source PC**, check access:

   ```sh
   orca status --json
   orca terminal list --worktree "path:/absolute/source/worktree" --json
   ssh -o BatchMode=yes my-orca-server 'orca status --json && orca repo list --json'
   ssh -o BatchMode=yes my-orca-server '"$HOME/.local/bin/orca-offload" --help'
   ```

3. Copy the native example below to the source PC and replace the sample values. Set `remote_binary` to the **absolute destination path**, `source` to the absolute source worktree path, and `terminal` to the current local Codex terminal handle. Use the destination repository ID and path from its Orca listing. The selected untracked marker must exist and be visible in `git status`.

   ```sh
   mkdir -p "$HOME/.config/orca-offload"
   cp config.native.example.json "$HOME/.config/orca-offload/config.json"
   ```

   [Native example configuration](config.native.example.json)

## Run from your phone

Connect Orca Mobile to the source PC. Open a separate control workspace outside the batch. In its session tab strip, add these **Quick Commands → Terminal Command** entries. Enable running the command in the new terminal tab. [Orca Mobile documentation](https://orca.dev/docs/mobile)

| Name | Command |
| --- | --- |
| Preview offload | `"$HOME/.local/bin/orca-offload" preview "$HOME/.config/orca-offload/config.json"` |
| Offload selected | `"$HOME/.local/bin/orca-offload" start "$HOME/.config/orca-offload/config.json"` |
| Offload status | `"$HOME/.local/bin/orca-offload" status` |
| Retry latest batch | `"$HOME/.local/bin/orca-offload" retry` |

**Preview** measures throughput with a 2 MiB probe and estimates upload time from the compressed snapshot size. Checkpoint, restore, and agent startup take additional time. **Start** queues a detached batch, asks the agent for a checkpoint, and closes the selected source terminal during handoff. Respond to any checkpoint approval the source Codex session requests. The phone can disconnect while the source PC continues.

When **Status** reports `launched`, switch your phone to the destination server. Open the reported workspace and verify the new agent reads back the marker phrase. Use `git diff --cached` and `git diff` there to check both edits. This confirms that the destination agent received the task, beyond Orca acknowledging its launch. After a successful rehearsal, add a second workspace entry and repeat the batch.

## Recovery and scope

- Use `status BATCH_ID` and `retry BATCH_ID` to inspect or retry an earlier batch. Completed workspaces are skipped. After an interrupted restore the receiver preserves the remote edits and requires inspection of the destination worktree. If the result of a launch or workspace creation is unknown, inspect the named destination workspace before retrying or resuming the source agent.
- The source working files remain available after handoff. The batch stores code and handoff notes under `~/.orca-offload`. Select untracked files explicitly. Git bundles contain local commit history, including older versions of tracked files. Review the previewed commit range for sensitive content. Tracked changes, selected files and checkpoint notes can also contain secrets. The helper excludes ignored untracked files and leaves the original agent conversation and process memory on the source. For HTTP(S) origins, use a credential helper and an origin URL without user information, query parameters or fragments. If shared Git history cannot be verified, fetch the destination branch on the source and repeat preview. Unresolved merges, submodules, sparse checkouts and special index flags are unsupported. Use a small repository for the rehearsal and leave space on both hosts for the checkout, bundle, upload and extracted patches.
- The automated acceptance suite exercises Git and SSH on hosted runners with a simulated Orca CLI. Live Orca version compatibility, mobile reconnection, and checkpoint permissions require the disposable rehearsal on your machines.

## POC operating limits

- The Rust helper accepts a maximum compressed snapshot of 512 MiB, a total expanded member size of 2 GiB, and 4,096 archive members. Both hosts need additional free space for Git objects and the checkout. The source checks the archive before closing its terminal.
- Use `preview CONFIG` for a dry run. Unknown options and unknown configuration fields fail validation. To correct a configuration after a failed start, use `abandon BATCH_ID` and then start a new batch. Abandon only releases a failed batch if every item is still before any source close request.
- Independent batches use separate worker locks. SSH and Orca RPCs have deadlines; set `ORCA_OFFLOAD_RPC_TIMEOUT_SECONDS` in the invoking environment to override them for slow hosts. Inspect ambiguous remote results before resuming locally.
- The [live continuation test](tests/LIVE.md) checks a distinct receipt written by each remote agent in the expected workspace. This verifies actual agent work beyond Git restore and Orca's launch acknowledgement.

## Test locally

```sh
cargo build --locked --release
export OFFLOAD_TEST_BINARY="$PWD/target/release/orca-offload"
python3 -m unittest discover -s tests -v
python3 tests/live_smoke.py "$HOME/.config/orca-offload/config.json"
```

Add `--execute` to the live smoke command to perform the transfer and verify that every remote launch is acknowledged. The Python reference helper remains available as `offload.py` with [its own example configuration](config.example.json).
