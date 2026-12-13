---
name: orca-offload
description: Move this coding session to another machine with Orca Offload — the workspace's Git changes plus a checkpoint you write — and continue it there with the same agent (Claude Code, Codex or Mistral Vibe). Use when the user asks to offload, hand off, move, send or continue this session or workspace on another machine (their Mac, M1, mini, server, a paired Orca environment), to check or repair the offload destination, or about the status of an offload. Also use when a prompt asks you to write a checkpoint/handoff note to an `.orca-offload-` path.
metadata:
  short-description: Hand this session off to another machine
---

# Orca Offload

`orca-offload` (in `~/.local/bin`) moves a workspace from this machine to a
destination Orca, closes the agent here, and starts the same agent there from a
checkpoint note you write. You drive it with shell commands; the user answers
its prompts.

## Rules that are never relaxed

- **Approvals belong to the user.** Never answer a checkpoint review, never type
  `yes`/`y` into an Offload prompt through `orca terminal send`, never run
  `orca-offload review`, and never run an `orca plugin dev load … --approve`
  command. When one is needed, show the user the exact command and stop.
- **Never run `orca-offload offload-here` in your own shell tool.** The handoff
  waits for your turn to end and then asks *you* for the checkpoint, so it would
  wait on itself. Start it in its own Orca terminal (step 3) and end your turn.
- Run only commands from this file. `status`, `doctor` and `--version` are
  read-only. Ask before `abandon`, `pair`, or `doctor --paired --fix`.

## 1. Check the tools

```sh
orca-offload --version
```

If it is missing, tell the user to install it in a terminal (not through you):
`curl -fsSL https://github.com/fcostaoliveira/orca-offload/releases/latest/download/install.sh | sh`.
It needs this session to run inside an Orca terminal: `orca terminal list --worktree "path:$(git rev-parse --show-toplevel)" --json`
must list this agent's terminal. If not, the user must reopen the session in Orca.

## 2. Check the destination

```sh
orca-offload doctor --paired --json
```

Read every check whose `status` is not `pass` and act on its `next_step`:

| Situation | What to do |
|---|---|
| "Select a destination with orca-offload pair first" | List environments with `orca host list --json` (`kind: environment`) and ask which one. The receiver directory is `<destination home>/.local/share/orca-offload/receiver`; find the home from `orca repo list --environment ENV --json` (the folder whose `displayName` is `~`) or ask. With the user's OK run `orca-offload pair ENV RECEIVER_DIR`. |
| `destination_online` fails | The destination is asleep or offline. Tell the user to wake it (and check `tailscale status`). Nothing else will work until it answers. |
| `paired_helper_revision` or `receiver_plugin` fails | With the user's OK run `orca-offload doctor --paired --fix`. It installs this machine's exact release on the destination (checksum-verified) and reloads the receiver. If it exits 3, the receiver needs approval: show the user the printed `orca plugin dev load … --approve …` command to run themselves (in Claude Code they can type `! <command>`), then re-run `doctor --paired --json`. |
| `destination_claude` / `destination_codex` / `destination_mistral-vibe` fails | The user must install or sign in to that agent on the destination. |
| `receiver_quota` fails | Follow its `next_step`; do not delete anything on the destination yourself. |

Continue only when `ready` is `true`.

## 3. Start the handoff in its own terminal

```sh
root=$(git rev-parse --show-toplevel)
orca terminal create --worktree "path:$root" --title "Orca Offload" \
  --command "orca-offload offload-here --follow" --focus --json
```

Then **end your turn immediately**, telling the user:

> I opened an "Orca Offload" tab. Answer its questions there (which files to
> include, the destination repository, and `y` to prepare the handoff). I will
> then be asked for a checkpoint. When it is ready the same tab shows it for
> your review; type `yes` there to close this session and transfer it.

If the destination has no clone of this repository, the tab offers to clone it
there; that is the user's `y`/`N`.

If it fails with "existing batch owns this workspace", show the user the batch
and phase from the message and `orca-offload status BATCH`. Abandon it only if
the user agrees (`orca-offload abandon BATCH`; it refuses when the destination
may already be running the agent).

## 4. When asked for the checkpoint

You will receive a prompt like *"At a safe stopping point stop your jobs. Write
the goal, constraints, changes, tests, open issues and next action atomically to
this exact absolute path: …/.orca-offload-…/handoff.md. End your turn."*

1. Stop background jobs you started (dev servers, watchers) and do not start new work.
2. Write the note for an agent that has none of this conversation:
   - **Goal** — what the user wants, in their words where possible.
   - **Constraints** — decisions made, things the user ruled out, conventions to keep.
   - **Changes so far** — files and why; what is committed, staged or only in the working tree.
   - **Tests** — what was run and the results; what still fails.
   - **Open issues** — unknowns, risks, questions waiting for the user.
   - **Next action** — the very next concrete step.
   Do not include secrets or tokens; environment variables and credentials do not transfer.
3. Write it atomically to that exact path: write a sibling temp file, then rename it
   (`mv`) onto the path. Keep it under 64 KB.
4. End your turn. Do not edit other files afterwards: the snapshot must match what
   the user reviews, and any change stops the handoff.

## 5. Following up

- `orca-offload status --json` shows each workspace's `phase` (`awaiting-review`,
  `launched` with a `worktree_id`, `review-declined`) and any `error`.
- While a snapshot uploads, the workspace also has an `upload` object: `stage`,
  `sent`, `total`, `bytes_per_second` and `eta_seconds`; `stage` `stalled` means it stopped advancing.
- `launched` means the agent is running on the destination; nothing more to do here.
- An `error` says what stopped it and whether `orca-offload retry BATCH` or
  `orca-offload abandon BATCH` applies. Show it to the user and let them choose.

If a session-start note says this workspace was already handed off, the task
continues on the destination: do not continue it here unless the user says so.
