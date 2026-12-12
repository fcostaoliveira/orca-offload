"""Exercise the phone's Preview -> Offload selected -> Status flow with real Git."""
import fcntl
import json
import subprocess
import os
from pathlib import Path
import unittest

import test_offload
import test_picker


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires the native helper")
class GuidedFlow(unittest.TestCase):
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    wait = test_offload.OffloadTests.wait
    write_config = test_offload.OffloadTests.write_config

    def setUp(self):
        test_picker.PickerTests.setUp(self)
        (self.root / "orca.json").write_text(json.dumps(self.settings))
        self.orca.write_text(self.orca.read_text().replace("def main():", '''def main():
    if arguments[0] == "status":
        return {"runtime": {"state":"ready","reachable":True}}
    if command == ("host", "list"):
        return {"hosts":[]}
'''))
        remote = self.server_home / ".local/bin/orca-offload"
        remote.parent.mkdir(parents=True)
        remote.symlink_to(self.server)
        self.env["PATH"] = str(self.root) + os.pathsep + self.env["PATH"]
        self.env["DEST_HOME"] = str(self.server_home)
        ssh = self.root / "ssh"
        ssh.write_text("""#!/bin/sh
for last do :; done
case "$last" in
    'id -un') echo builder ;;
    'codex login status') exit 0 ;;
    'orca status --json') exec "$ORCA_BIN" status --json ;;
    *) HOME="$DEST_HOME" exec sh -c "$last" ;;
esac
""")
        ssh.chmod(0o755)
        self.saved = self.client_home / ".config/orca-offload/config.json"

    def preview(self):
        r = self.cli("setup", payload=b"m\nLinux builder\nbuilder@ci\n1\n\n")
        self.assertIn(b"Preview complete", r.stdout)
        self.assertFalse((self.root / "closed").exists())

    def test_busy_selection_preserves_preview_and_allows_retry(self):
        state = self.client_home / ".orca-offload"
        state.mkdir()
        approval = state / "selected.json"
        approval.write_text("{}")
        with (state / "selection.lock").open("a") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            for args in [("setup",), ("start-selected",), ("pair", "--clear")]:
                with self.subTest(args=args):
                    result = self.cli(*args, success=False)
                    self.assertIn(b"holds the selection lock", result.stderr)
                    self.assertEqual(approval.read_text(), "{}")
        self.preview()

    def test_offload_here_confirms_current_agent_with_shell_open(self):
        self.settings.update(control=str(self.source), extraShell=True, worktrees=[])
        (self.root / "orca.json").write_text(json.dumps(self.settings))
        host = b"m\nLinux builder\nbuilder@ci\n"
        self.cli("offload-here", payload=host + b"\nno\n")
        batches = self.client_home / ".orca-offload/batches"
        self.assertFalse(batches.exists())
        self.assertFalse(self.saved.exists())
        result = self.cli("offload-here", payload=host + b"\nyes\n")
        self.assertIn(b"Current workspace", result.stdout)
        batch = batches / result.stdout.decode().split()[-1]
        rows = self.wait(batch, lambda rows: any(r.get("error") or r["phase"] == "launched" for r in rows))
        row, = rows.values()
        self.assertEqual(row["phase"], "launched", row)
        self.assertEqual((self.root / "closed").read_text().splitlines(), ["test-terminal"])

    def test_offload_here_follow_reviews_in_the_same_terminal(self):
        self.settings.update(control=str(self.source), extraShell=True, worktrees=[])
        (self.root / "orca.json").write_text(json.dumps(self.settings))
        host = b"m\nLinux builder\nbuilder@ci\n"
        result = self.cli("offload-here", "--follow", payload=host + b"\nyes\nyes\n")
        out = result.stdout.decode()
        self.assertIn("Following batch", out)
        self.assertIn("Approved checkpoints queued", out)
        self.assertIn("Launched on the destination", out)
        self.assertEqual((self.root / "closed").read_text().splitlines(), ["test-terminal"])

    def session_context(self, cwd, *flags):
        result = subprocess.run([*self.program, "session-context", *flags], env=self.env, cwd=cwd,
                                capture_output=True, timeout=25)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.decode()

    def test_session_context_tells_a_resumed_source_where_the_task_went(self):
        self.assertEqual(self.session_context(self.source), "")
        self.settings.update(control=str(self.source), extraShell=True, worktrees=[])
        (self.root / "orca.json").write_text(json.dumps(self.settings))
        host = b"m\nLinux builder\nbuilder@ci\n"
        self.cli("offload-here", "--follow", payload=host + b"\nyes\nyes\n")
        text = self.session_context(self.source)
        self.assertIn("was handed off to builder@ci", text)
        self.assertIn("do not continue that task here", text)
        vibe = json.loads(self.session_context(self.source, "--vibe"))
        self.assertEqual(vibe["hook_specific_output"]["additional_context"].strip(), text.strip())
        # Another directory is not concerned.
        self.assertEqual(self.session_context(self.root), "")

    def test_offload_here_follow_reports_a_declined_review_as_an_answer(self):
        self.settings.update(control=str(self.source), extraShell=True, worktrees=[])
        (self.root / "orca.json").write_text(json.dumps(self.settings))
        host = b"m\nLinux builder\nbuilder@ci\n"
        result = self.cli("offload-here", "--follow", payload=host + b"\nyes\nno\n")
        out = result.stdout.decode()
        self.assertIn("Declined; nothing was transferred", out)
        self.assertNotIn(b"retry", result.stderr)
        self.assertFalse((self.root / "closed").exists())
        # The workspace is the source's again: a session starting there is not warned.
        self.assertEqual(self.session_context(self.source), "")

    def test_offload_here_follow_stops_when_review_is_left_pending(self):
        self.settings.update(control=str(self.source), extraShell=True, worktrees=[])
        (self.root / "orca.json").write_text(json.dumps(self.settings))
        host = b"m\nLinux builder\nbuilder@ci\n"
        result = self.cli("offload-here", "--follow", payload=host + b"\nyes\n\n", success=False)
        self.assertIn(b"review is still pending", result.stderr)
        # The checkpoint was requested, but nothing was closed or transferred.
        self.assertFalse((self.root / "closed").exists())
        self.assertFalse((self.root / "launches").exists())

    def test_phone_only_host_through_launch_and_status(self):
        self.preview()
        self.assertEqual(json.loads(self.saved.read_text())["workspaces"][0]["include_untracked"], [])
        batch_id = self.cli("start-selected").stdout.decode().split()[-1]
        batch = self.client_home / ".orca-offload/batches" / batch_id
        self.wait(batch, lambda rows: any(row["phase"] == "launched" for row in rows))
        status = json.loads(self.cli("status", "--json").stdout)
        self.assertEqual(status["workspaces"][0]["phase"], "launched")
        self.assertTrue(status["workspaces"][0]["worktree_id"])
        self.cli("start-selected", success=False)
        self.assertEqual(len(list(batch.parent.iterdir())), 1)

    def test_missing_modified_and_cancelled_previews_cannot_queue(self):
        missing = self.cli("start-selected", success=False)
        self.assertIn(b"No saved Preview. Choose Preview (`orca-offload setup`)", missing.stderr)
        self.assertIn(b"Offload selected (`orca-offload start-selected`)", missing.stderr)
        self.assertNotIn(b"selected.json", missing.stderr)
        self.assertFalse((self.client_home / ".orca-offload/batches").exists())
        self.preview()
        selected = self.saved.read_text()
        data = json.loads(selected)
        data["ssh_host"] = "different-destination"
        self.saved.write_text(json.dumps(data))
        self.assertIn(b"changed since Preview", self.cli("start-selected", success=False).stderr)
        self.saved.write_text(selected)
        cancelled = self.cli("setup", payload=b"q\n")
        self.assertIn(b"Cancelled. Nothing was selected or transferred.", cancelled.stderr)
        self.cli("start-selected", success=False)
        self.assertFalse((self.client_home / ".orca-offload/batches").exists())
