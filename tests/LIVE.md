# Prove that remote Codex continued a task

Use two disposable local Git worktrees with one Codex terminal each, a working SSH alias, the Rust helper on both hosts, and a configured existing Orca Server. Run these commands in a separate control workspace on the source PC. The live run closes the configured source terminals.

1. Export the native binary and prepare a fresh private proof plan outside the worktrees. Use the same config for the whole rehearsal.

   ```sh
   export OFFLOAD_TEST_BINARY="$HOME/.local/bin/orca-offload"
   export OFFLOAD_CONFIG="$HOME/.config/orca-offload/config.json"
   export PROOF_PLAN="$(mktemp)"
   python3 - <<'PY'
   import json, os, secrets
   from pathlib import Path
   config = json.loads(Path(os.environ["OFFLOAD_CONFIG"]).read_text())
   plan = {str(Path(w["source"]).expanduser().resolve()): secrets.token_hex(16)
           for w in config["workspaces"]}
   Path(os.environ["PROOF_PLAN"]).write_text(json.dumps(plan))
   for source, token in plan.items():
       print(source, token)
   PY
   ```

2. Give each **source** Codex session this instruction with its own nonce substituted. “Include this instruction in your handoff note. After resuming on the destination, atomically write the single line NONCE to a new file named orca-continuation-receipt.txt in the root of that destination worktree. On the source, wait for handoff and leave this file absent.” Do not add that file to Git or the transfer allowlist.
3. Ensure the alias resolves to the destination from the PC. The verifier uses noninteractive SSH and requires a known host key. Preview, then execute once:

   ```sh
   python3 tests/live_smoke.py "$OFFLOAD_CONFIG" --proof-plan "$PROOF_PLAN"
   python3 tests/live_smoke.py "$OFFLOAD_CONFIG" --proof-plan "$PROOF_PLAN" --execute
   ```

   In another source terminal or Mobile Quick Action, open **Status**, then
   **Review checkpoints** when the batch reaches `awaiting-review`. Review each
   exact note and type `yes` only for checkpoints you approve. The verifier does
   not approve for you; without approval the source remains open and nothing is
   transferred. Complete review within the verifier's timeout.

   For a phone-triggered rehearsal use the second invocation as an Orca Mobile Quick Command on the PC with all paths written out. Exported variables in a different terminal may not carry over. After checkpoint approval, the detached offload worker continues if the phone disconnects; keep the control terminal running for the verifier.

The verifier requires every reported source to map to a distinct remote worktree. It checks a fresh, regular-file receipt over SSH at each returned path, matches the nonce, and checks that each source still lacks a receipt. A swapped nonce, failed launch, wrong file type or missing receipt fails verification. Run without a proof plan to check launch acknowledgements only. A successful live run verifies the tested host pair and sessions; independently open the destination from the phone to confirm mobile reconnection.
