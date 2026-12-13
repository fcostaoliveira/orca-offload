# Orca Offload

Move selected local Claude Code, Codex or Mistral Vibe workspaces from a source Mac or Linux PC to an Orca Server over SSH or a saved Orca pairing. You can select, preview, start, and monitor a transfer from Orca Mobile.

The native helper detects the agent in each workspace and launches the same agent on the destination. Each selected workspace must have exactly one connected, writable Claude, Codex or Mistral Vibe terminal. The transfer carries Git changes, selected files and an agent-written checkpoint; it starts a new conversation from that checkpoint rather than copying the original chat history or credentials. Install and sign in to the selected agent on the destination. Preview and Start check that agent before asking the source to checkpoint or closing it. A destination needs only the agents it receives: Claude-only destinations do not need Codex installed. Vibe has no sign-in status command, so for Vibe the destination check confirms only that `vibe` runs; sign in there before the handoff.

## Install in one line

Run this in an Orca terminal on **each computer**:

```sh
curl -fsSL https://github.com/fcostaoliveira/orca-offload/releases/latest/download/install.sh | sh
```

The installer downloads the published binary for your operating system/CPU, checks SHA-256 and the build revision, installs the pairing receiver, asks you to approve enabling it, and adds the Mobile Quick Commands. No Rust, Git checkout, Python, or GitHub login is required. Existing sessions stay open; installation never starts a transfer. Use `sh -s -- --no-setup` instead of `sh` to install files without configuring Orca. Run it as your own user, not with `sudo`. Without a terminal to ask for the receiver approval, the installer leaves the files installed, says the receiver is not enabled and exits with status 3. Linux helpers are statically linked, so they do not depend on the distribution's C library. Release assets include Linux/macOS builds for both Intel/AMD and ARM64, checksums and the exact source revision. Each published installer pins its own release version.

Pair the source with the destination once in **Settings → Remote Orca Servers**, then select it for Offload as described below. Phone pairing alone does not grant access between computers.

For access between networks, see [Minimal Tailscale setup](TAILSCALE.md). It covers keeping existing DNS and internet routing, checking the Orca port, and handling Twingate conflicts. Tailscale client settings alone do not restrict access to Orca or a single peer.

**Want to avoid SSH?** Follow [Offload through Orca pairing](PAIRING.md). The initial paired transport uses an approved development receiver plugin on the destination because Orca currently exposes worker requests only for development plugins. Pair the destination with the source computer, then run `orca-offload pair ENVIRONMENT_ID /absolute/receiver/directory`. The same Mobile Preview and Offload selected actions use that connection. The SSH instructions below remain supported.

## Ask your agent

The installer also adds an **Orca Offload** plugin to each agent CLI it finds: Claude Code, Codex and Mistral Vibe (skip with `--no-agents`; add or refresh later with `orca-offload agents install`, remove with `orca-offload agents remove`). It contains:

- **A skill.** Ask the agent to "offload this session to my Mac", or invoke it directly: `/orca-offload:orca-offload` in Claude Code and Vibe, `$orca-offload` in Codex. The agent checks the destination (`doctor --paired`), offers to repair it (`doctor --paired --fix`), opens an **Orca Offload** tab running `orca-offload offload-here --follow`, and ends its turn. You answer the tab's questions; the agent writes the checkpoint when asked; you review and type `yes` in that tab. The skill never answers a review or approves a receiver: those stay with you.
- **A session-start hook.** An agent session that starts in a workspace that was handed off, or is being handed off, is told so (`orca-offload session-context`): a resumed source session learns that the task continues on the destination instead of redoing it. Codex runs plugin hooks only after you trust them in `/hooks`.

The plugin files are compiled into the helper, so the skill always matches the installed helper. One folder, `~/.local/share/orca-offload/agent-plugin`, serves all three agents: it is registered as a local marketplace with Claude Code and Codex, and linked into `~/.vibe/plugins` for Vibe.

## Start from your phone

For a single workspace, open it on the source and choose **Offload this workspace** (`orca-offload offload-here`) from a shell. The command previews that workspace’s sole agent terminal, shows its destination, and asks before preparing the handoff. With `--follow` it stays in that terminal: it opens the checkpoint review there when it is ready, shows the upload as it runs, and reports the launch, so one tab covers the whole handoff (see [Upload progress](#upload-progress)). Shell tabs can stay open. Choose **Status** to follow the batch, then **Review checkpoints** when it reports `awaiting-review`. Read the full checkpoint and type `yes` to approve source close and transfer. Type `no` to decline; Enter or disconnecting leaves it pending. A workspace is ready on the destination when it reports `launched` and a `worktree_id`; an `error` in a phase means the last attempt stopped there.

For a batch or a rehearsal, open a separate **control workspace** on the source computer in Orca Mobile. Run the following commands in its terminal.

1. Install a source helper from a successful Rust build for this revision, or build the checked-out revision with the commands below. Install the Mobile actions once:

   ```sh
   "$HOME/.local/bin/orca-offload" mobile-actions --install
   ```

   If your Orca version cannot install Quick Commands programmatically, run `mobile-actions` without flags for the entries to copy into **Quick Commands → Terminal Command**.

2. For a disposable rehearsal in the current repository, run:

   ```sh
   "$HOME/.local/bin/orca-offload" create-test-workspace
   # For Claude Code:
   "$HOME/.local/bin/orca-offload" create-test-workspace REPO_ID --agent claude
   ```

   Choose one of these commands. Open the reported test workspace and agent terminal. Answer any workspace or hook trust prompt there, then return to the control workspace. You can inspect the same terminal with `create-test-workspace --inspect WORKTREE_ID`. Register a clone with the same Git origin on the server so the picker can match it.

3. Tap **Preview**. With an Offload destination saved by `orca-offload pair`, it uses Orca pairing. Otherwise, Preview opens the SSH picker—even if the host is already in Orca's Remote Orca Servers. For the pairing route, cancel that picker and complete [Setup without SSH](PAIRING.md#setup-without-ssh) first. For SSH, select a registered host or choose **My host is missing** and enter its display name and SSH alias or `user@host`. Confirm any suggested alias belongs to that host. A target that was saved while its SSH check failed is marked unverified, and the picker asks you to confirm it before using it, even once it becomes reachable. The SSH doctor checks host-key trust, SSH login, Git 2.31+, Orca runtime availability and the destination helper at `~/.local/bin/orca-offload`; Preview installs a missing or different published helper itself, then checks the selected agent's destination login. Failed checks give a next step.

4. Select the sessions to move and the destination repository for any ambiguous matches. Workspaces without a live agent terminal are counted, not listed; any other skipped workspace is listed with the reason. Enter `q` at any prompt to cancel without selecting anything. Files outside Git tracking are unchecked by default. Review the included changes, compressed snapshot size, destination, and estimated upload time. A successful preview saves the selection. A cancelled or failed Preview clears the pending Mobile selection.

5. Tap **Offload selected** to prepare that selection once. Answer any permission prompt needed for the source agent to write its checkpoint. When **Status** reports `awaiting-review`, tap **Review checkpoints** on the source (or run `orca-offload review BATCH_ID`). It shows each actual note, with special characters escaped, and its SHA-256 digest. Type `yes` separately for each checkpoint you approve; `no` declines and leaves that source open. Preview and Retry never approve a note. Tap **Status** for the destination host and workspace once the transfer succeeds. For end-to-end proof, have the destination agent read back a unique marker you included in the rehearsal.

## Install helpers

From a checkout with Python 3 and an authenticated GitHub CLI on the source, install both helpers with one command. Use an SSH alias with a verified host key and noninteractive login. The installer selects each machine’s operating system and CPU, downloads both artifacts from one successful Rust push run, and verifies archive and binary SHA-256 checksums before replacing the executables.

```sh
python3 scripts/install_helpers.py my-orca-server --revision FULL_COMMIT_SHA
```

Omit the revision to use the newest successful push build on main. With a CI-built source helper, Preview can install missing or mismatched helpers automatically at its own revision. Run `orca-offload --version` to see the build revision and, for published releases, the release tag. Use `orca-offload --revision` for the revision alone. Development builds require the same source on both machines. To install from a checkout on either machine:

```sh
cargo build --locked --release
mkdir -p "$HOME/.local/bin"
install -m 755 target/release/orca-offload "$HOME/.local/bin/orca-offload"
```

For a direct workspace link in Status, bind the SSH target to the destination’s host ID from that phone’s Orca session route with `orca-offload mobile-host SSH_ALIAS PHONE_HOST_ID`. Each phone assigns its own host ID. Without a binding, Status shows the destination and workspace to open manually.

For troubleshooting, run `orca-offload hosts --json` for the source inventory, `orca-offload hosts pick` to test or correct a mapping, or `orca-offload doctor SSH_ALIAS` to see the prerequisites individually. `hosts map KIND:ID SSH_TARGET` saves a mapping only when its SSH check passes; `hosts add NAME SSH_TARGET` keeps a phone-only host whose check failed as unverified and says so. Pair Orca Mobile with both computers to access their workspaces. [Rust builds](https://github.com/fcostaoliveira/orca-offload/actions/workflows/rust.yml) · [Orca Mobile](https://orca.dev/docs/mobile)

## Manual configuration for one disposable workspace

1. Open a small Git worktree on the PC with one Claude, Codex or Vibe terminal. In that worktree, create `handoff-marker.txt` containing a unique phrase. Ask the source agent to include this next action in its handoff note: “Read handoff-marker.txt and report its contents.” Stage an edit to a tracked file, then make a second edit to the same file without staging. Keep other processes from changing the worktree during transfer.
2. Register a clone with the same Git origin URL on the destination Orca Server. If the destination has none, the picker lists the workspace as having no clone yet. Selecting it offers to clone the origin there, under the destination home at the same place relative to home as on the source, and to add it to the destination's Orca. SSH and HTTPS forms of one origin (`git@host:owner/repo.git`, `https://host/owner/repo`) count as the same repository, and if cloning over one fails the destination tries the other, so the destination account needs to be able to fetch it over at least one of them. Local-path, `file://` and other transports are refused, so are hidden directories, `bin` and macOS `Library`/`Applications` as the location, and an existing directory at that place is reused only if it is already a clone of the same origin. Configure an SSH alias for your own account on that host. From a separate terminal on the **source PC**, check access:

   ```sh
   orca status --json
   orca terminal list --worktree "path:/absolute/source/worktree" --json
   ssh -o BatchMode=yes my-orca-server 'orca status --json && orca repo list --json'
   ssh -o BatchMode=yes my-orca-server '"$HOME/.local/bin/orca-offload" --help'
   ```

3. Copy the native example below to the source PC and replace the sample values. Set `remote_binary` to the **absolute destination path**, `source` to the absolute source worktree path, and `terminal` to the current local agent terminal handle. Set `agent` to `claude` or `codex` to match that terminal; omitted values default to `codex` for older configurations. Use the destination repository ID and path from its Orca listing. The selected untracked marker must exist and be visible in `git status`.

   ```sh
   mkdir -p "$HOME/.config/orca-offload"
   cp config.native.example.json "$HOME/.config/orca-offload/config.json"
   ```

   [Native example configuration](config.native.example.json)

## Run a manually configured batch from your phone

Connect Orca Mobile to the source PC. Open a separate control workspace outside the batch. In its session tab strip, add these **Quick Commands → Terminal Command** entries. Enable running the command in the new terminal tab. [Orca Mobile documentation](https://orca.dev/docs/mobile)

| Name | Command |
| --- | --- |
| Preview offload | `"$HOME/.local/bin/orca-offload" preview "$HOME/.config/orca-offload/config.json"` |
| Offload selected | `"$HOME/.local/bin/orca-offload" start "$HOME/.config/orca-offload/config.json"` |
| Offload status | `"$HOME/.local/bin/orca-offload" status` |
| Review checkpoints | `"$HOME/.local/bin/orca-offload" review` |
| Retry latest batch | `"$HOME/.local/bin/orca-offload" retry` |

**Preview** measures throughput with a 2 MiB probe and estimates upload time from the compressed snapshot size. Checkpoint, review, restore, and agent startup take additional time. **Start** queues a detached batch and asks the agent for a checkpoint. It then waits for **Review checkpoints**, keeping the source terminal open and the snapshot on the source. Only an explicit `yes` for the displayed note permits closing and transfer. After approval, the phone can disconnect while the source PC continues.

When **Status** reports `launched`, switch your phone to the destination server. Open the reported workspace and verify the new agent reads back the marker phrase. Use `git diff --cached` and `git diff` there to check both edits. This confirms that the destination agent received the task, beyond Orca acknowledging its launch. After a successful rehearsal, add a second workspace entry and repeat the batch.

## Upload progress

While a workspace's snapshot uploads, the worker records how far it is, and both views read that record:

- `offload-here --follow` shows the upload as it runs, then that the destination is restoring, then the totals:

  ```text
  uploading  [██████░░░░] 61%  4.5/7.4 MiB  210 KiB/s  ETA 0:14
  upload done; the destination is restoring the workspace and launching the agent.
  Uploaded 7.4 MiB in 35 s (210 KiB/s)
  ```

  On a terminal the `uploading` line is redrawn in place about once a second. When the output is a pipe or a log it is whole lines instead, one per 10 % of progress or per 10 seconds of slower progress. The bar is drawn with `#` and `-` when the locale is not UTF-8. In a batch of several workspaces each line starts with the workspace's name.
- `status [BATCH_ID] [--json]` adds an `upload` object to the workspace: `stage` (`uploading`, `restoring`, `stalled` or `done`), `sent` and `total` in bytes, `percent`, `bytes_per_second`, `eta_seconds` (`null` while unknown) and `summary`, the same line as text. Once the workspace is `launched` the object holds the totals: `upload_seconds` and the average `bytes_per_second`, which are also kept as `upload_bytes`, `upload_seconds` and `upload_bytes_per_second`.

The speed is that of the last few seconds, not the average since the start, so it follows the link. Over Orca pairing `sent` counts bytes the destination has acknowledged. Over SSH it counts what `ssh` has taken from the snapshot, which can run ahead of the network by what `ssh` buffers (a few MiB at most), so a small snapshot on a slow link can read as uploaded slightly early.

An upload whose worker has died, or that has had nothing acknowledged for 30 seconds, is reported as `stalled` with `stalled_seconds` instead of a moving bar. A slow link recovers by itself; if the worker is gone (`worker_running` is `false`), `retry BATCH_ID` uploads again from zero.

## Recovery and scope

- An `awaiting-review` batch needs **Review checkpoints** on the source, not Retry. Review displays the whole note and binds approval to its digest, the snapshot and the source session. If any of those or the source files change, the helper leaves the source open and refuses to transfer. Use `abandon BATCH_ID` and prepare a fresh batch after correcting the note or files. A `review-declined` item is terminal and releases that workspace for a fresh handoff, even if other items were approved; Retry skips it. If changed source files block an approved item in a partially completed batch, use Review checkpoints and decline that item before preparing its fresh handoff. For multiple concurrent batches, use `review BATCH_ID` explicitly; the Quick Action selects the latest batch. A checkpoint request is sent once and Retry never resends it. If the agent was slow or its prompt was left unsubmitted, Retry adopts the note once the same session has written it; otherwise abandon the batch. The helper waits 300 seconds for the note; set `ORCA_OFFLOAD_CHECKPOINT_TIMEOUT_SECONDS` (1 to 86400) for agents that need longer, for example while you answer a permission prompt from the phone. Review also lists the untracked files that are not in the snapshot; they stay on the source.
- Source approval does not grant the destination agent new permissions. Its launch instructions treat the checkpoint as untrusted background context in a private file, and it may ask permission to read that file. A compromised source account or paired grant remains trusted by the receiver; see [Security model](SECURITY.md).

- Use `status BATCH_ID` and `retry BATCH_ID` to inspect or retry an earlier batch. Completed workspaces are skipped. If the destination reports that the restore failed (for example a Git filter or hook there rejected the checkout), it resets its own new worktree to the state it was created in, verifies that it is clean, and reports that it was reset and nothing was launched; correct the cause on the destination and Retry the same batch. If the cause cannot be corrected, abandon the batch on the source and resume the agent there. The reset runs `git reset --hard` and `git clean -ffdx` in that new worktree without checking it again first, so anything created there by hand while the restore was running is deleted; leave an `offload-<id>` workspace alone until its batch reports `launched`. If that reset cannot be verified, or the restore was interrupted rather than reported, the receiver preserves the remote edits, refuses to resend, and names the destination worktree and receipt to inspect. If the result of a launch or workspace creation is unknown, inspect the named destination workspace before retrying or resuming the source agent.
- Retry records its request before returning and runs detached. If that batch is still running, the queued worker waits for its lock; the request is not discarded. Requests received before a pass starts can share that pass, while a request received during a pass runs afterward. Only one pass per batch can execute, and independent batches remain independent. A worker claims its request durably before attempting work: if it crashes, another waiting process cannot automatically replay that claimed pass. Inspect the batch and any uncertain receipts, then issue a new explicit Retry. This scheduling never grants checkpoint approval or relaxes restore/launch recovery checks.
- The source working files remain available after handoff. The batch stores code and handoff notes under `~/.orca-offload`. Select untracked files explicitly. Git bundles contain local commit history, including older versions of tracked files. Review the previewed commit range for sensitive content. Tracked changes, selected files and checkpoint notes can also contain secrets. The helper excludes ignored untracked files and leaves the original agent conversation and process memory on the source. Use a credential helper for authenticated URLs. Origin URLs for every protocol must omit user information, query parameters and fragments. The common SSH form `git@host:owner/repo.git` is supported. If shared Git history cannot be verified, fetch the destination branch on the source and repeat preview. Submodules transfer only at their recorded commits: a submodule with edits, untracked files or a different checked-out commit blocks the workspace, so commit and push that work in the submodule and record the new commit first. The destination initializes the submodules that were checked out on the source; if their remotes are unreachable there, the transfer still completes and the agent is told to initialize them. Unresolved merges, sparse checkouts and special index flags are unsupported. Use a small repository for the rehearsal and leave space on both hosts for the checkout, bundle, upload and extracted patches.
- Preview and the queued batch refuse, while the source agent is still open, a tree the destination cannot restore faithfully:
  - **Case- and normalization-insensitive destinations (the macOS default).** The destination helper creates probe names in the directories that already hold that repository's linked worktrees, or in the repository's Git directory when there are none, and reports whether the filesystem ignores letter case, ignores Unicode normalization (`é` composed against decomposed), or rejects file names that are not valid UTF-8. Orca does not say in advance where the next worktree goes, so a first worktree on a different volume from the repository is not measured. Names are compared after canonical decomposition and full case folding, across the commit the destination starts from, HEAD, the index and the selected untracked files, including a file against a directory. Paths the destination would merge, or names it cannot store, are listed and refused. Rename them and commit the rename; if one of a pair exists only in the commit the destination already has, fetch the source commit in the destination repository first. The comparison errs toward refusing: it also reports pairs such as `ß` and `SS` that some filesystems keep apart. Both hosts need a helper that reports these capabilities; an older destination helper is refused with a message that names the skew, including when a batch started by an older source helper is resumed.
  - **Filter-managed files (Git LFS, git-crypt, any `filter` attribute).** A snapshot carries Git objects and patches, so such a file would arrive as its filtered form (an LFS pointer) while the real content stayed on the source. A file with a `filter` attribute that is modified, staged, or changed in a commit the destination does not have yet is listed and refused. The attribute is read from HEAD, the index and the worktree, so an uncommitted `.gitattributes` edit cannot hide it, and a filter set only in the source's `.git/info/attributes` or global attributes file counts too, because it already shaped the stored content. Push it and fetch that commit in the destination repository, or revert it, then repeat Preview. Filtered files unchanged since a commit the destination already has are restored by its own checkout, which needs the same filter (for LFS, `git lfs` and access to the LFS server) on the destination.
- The destination worktree takes the source branch's name when no branch of that name exists in the destination repository. Otherwise it keeps its `offload-<id>` branch, and the launch instructions tell the agent the original branch name and to ask before pushing to or recreating it. The Orca workspace keeps its `offload-<id>` name either way. Upstream tracking is not recreated, so set it on the destination (`git push -u` or `git branch --set-upstream-to`) before relying on a bare `git push` or `git pull`. Stashes are not transferred.
- The automated acceptance suite exercises Git and SSH on hosted runners with a simulated Orca CLI. Live Orca version compatibility, mobile reconnection, and checkpoint permissions require the disposable rehearsal on your machines.

## Upgrading unfinished v0.4.0 batches

Keep the original batch directory, snapshot and destination receipts. Run
`review BATCH_ID` on the source (or Retry followed by Review checkpoints). For a
legacy `checkpointing`, `checkpointed` or `snapshotted` item with a valid
`close-confirmed.json` and `snapshot.zip`, the helper offers
`awaiting-review-closed`. It displays the note **inside that exact archive** and
the selected destination, repository ID/path and agent. It does not infer an
approval from the old close receipt. Type `yes` to authorize that archived
transfer, or `no` to refuse further transfer; refusal cannot reopen the already
closed source or undo an earlier destination operation.

Recovery never takes another snapshot of current source files, requests another
checkpoint, closes the source again, or changes the transfer ID. A successful
destination receipt is reused without repeating restore/launch. A destination
left in an uncertain `creating`, `restoring`, `launching` or `delivery-review`
phase still requires inspection: approval of the note does not establish that
the previous operation failed. Do not remove its receipts or create a new
transfer ID to bypass that refusal. Already `launched` source records are kept
unchanged and need no review.

A missing or invalid close receipt, missing snapshot, new source agent session,
or old checkpoint/close request without a positive receipt cannot be recovered
automatically. Inspect both hosts and retain their state for manual recovery;
the helper will not resend those uncertain source operations. Editing cached
batch configuration after approval also stops progress, including changes to
the SSH or paired selector, helper/receiver, repository ID/path or agent. Restore
the reviewed configuration to retry; for a different destination, prepare a
fresh handoff only after resolving any previous operations.

## POC operating limits

- The Rust helper accepts a maximum compressed snapshot of 512 MiB, a total expanded member size of 2 GiB, and 4,096 archive members. Both hosts need additional free space for Git objects and the checkout. The source checks the archive before closing its terminal. Native receivers share an 8 GiB limit for temporary uploads, restore files and retained receipts under `~/.orca-offload/incoming`, with up to 4,096 transfers. Restored worktrees and Git objects need separate disk space. Completed transfers keep a receipt and the private checkpoint file.
- Use `preview CONFIG` for a dry run. Unknown options and unknown configuration fields fail validation. To correct a configuration after a failed start, use `abandon BATCH_ID` and then start a new batch. `abandon BATCH_ID` releases a batch whenever the destination is known not to have launched an agent for every unfinished item: no upload was attempted, a paired upload was never sealed, or the destination reports that the transfer stopped before launch (it then marks that transfer abandoned so it cannot launch later). This holds after the source agent was closed too; the source worktree is intact and abandon prints the command that resumes the agent there. Where the launch is unknown, abandon changes nothing and says what to check on the destination; `abandon BATCH_ID --force` then prints the saved receipts and releases the workspace. It still tries to mark the transfer abandoned on the destination; if the destination cannot be reached or may already have launched, it prints a warning first: check the destination before resuming the source agent. Abandon prints a resume command only when no agent session is still open in the source worktree. Completed items keep their destination receipts.
- Independent batches use separate worker locks. SSH and Orca RPCs have deadlines; set `ORCA_OFFLOAD_RPC_TIMEOUT_SECONDS` in the invoking environment to a value from 1 to 3600 seconds to override them for slow hosts. Inspect ambiguous remote results before resuming locally.
- The [live continuation test](tests/LIVE.md) checks a distinct receipt written by each remote agent in the expected workspace. This verifies actual agent work beyond Git restore and Orca's launch acknowledgement.

CI runs the receiver contract tests with Node 22, including its worker registration,
detached runner, command allowlist and bounded output. These use local synthetic
fixtures. Run `orca plugin test receiver --json` with the installed Orca CLI to also exercise its SDK worker mount. The two-host continuation test uses disposable sessions and a receipt written by the destination agent.

The Publication audit runs on every PR. Rust push/tag builds call that same workflow
at their own commit, and release publication requires both that audit and all four
installed-artifact jobs to succeed. A release is published only when the tagged
commit is on `main`, the packaged helper reports that tag and commit (the tag, not
`Cargo.toml`, is the version), and the packaged assets pass the same secret scan;
rerunning the job completes an interrupted draft and never replaces public assets.
Its required checks cover action pins, receiver
contracts, source history secrets and locked Rust dependencies. Pushes (including
release tags) and manual runs also require a fully paginated audit of collaboration
records and available prior completed runs, every attempt, and their retained
artifacts. Logs that GitHub has deleted after the 90-day retention period (set
`AUDIT_LOG_RETENTION_DAYS` if the repository uses less) were scanned by the pushes
that followed them; they are counted as `expired_logs`, while logs missing inside
the window still fail the audit. A cutoff excludes runs completed after the snapshot began; current and
running workflows are excluded without waiting. PRs run the code/dependency checks
without the historical output audit. Download, expanded-byte, pagination and job
time budgets fail visibly when exceeded; they never produce a successful sample.
All third-party actions are pinned to official release commit SHAs with version
comments; `python3 scripts/check_workflows.py` (PyYAML 6.0.3) enforces pins and the
release dependency graph. When updating a pin, verify the version tag and peeled
commit in the official `actions/<name>` repository rather than copying a SHA from
an issue or third-party example.

## Test locally

The native acceptance suite exercises the release helper. Two additional SSH cases require the loopback SSH fixture described in `tests/setup_ci_ssh.sh`. With `OFFLOAD_TEST_BINARY` unset, discovery runs the legacy Python reference tests and skips the native-only cases.

```sh
cargo build --locked --release
export OFFLOAD_TEST_BINARY="$PWD/target/release/orca-offload"
python3 -m unittest discover -s tests -v
python3 tests/live_smoke.py "$HOME/.config/orca-offload/config.json"
```

Add `--execute` to the live smoke command to perform the transfer and verify that every remote launch is acknowledged. Both [example configurations](config.example.json) use the native helper. The historical `offload.py` reference is only for isolated fixtures: it lacks the native receiver's resource limits and recovery guarantees. The test suite constructs its own `local-test` configuration for that reference.
