"""A mistyped command or batch config must never start a real transfer."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires the native helper")
class InputReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.config = self.home / "config.json"
        self.batch = {
            "ssh_host": "local-test",
            "remote_binary": "/unused-test-helper",
            "workspaces": [{
                "source": str(self.home), "terminal": "fixture", "remote_repo_id": "repo",
                "remote_repo_path": "/unused-repo", "include_untracked": [],
            }],
        }

    def rejected(self, *args, message):
        self.config.write_text(json.dumps(self.batch))
        result = subprocess.run(
            [os.environ["OFFLOAD_TEST_BINARY"], *map(str, args)],
            env=dict(os.environ, HOME=str(self.home)), timeout=5, capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stderr)
        self.assertFalse((self.home / ".orca-offload").exists())

    def test_existing_state_directory_repaired_but_symlink_untouched(self):
        state = self.home / ".orca-offload"
        state.mkdir()
        state.chmod(0o755)
        def status():
            return subprocess.run([os.environ["OFFLOAD_TEST_BINARY"], "status"],
                                  env=dict(os.environ, HOME=str(self.home)), capture_output=True)
        status()
        self.assertEqual(state.stat().st_mode & 0o777, 0o700)
        target = self.home / "other"
        state.rename(target)
        target.chmod(0o755)
        state.symlink_to(target)
        self.assertIn(b"opening private state directory", status().stderr)
        self.assertEqual(target.stat().st_mode & 0o777, 0o755)

    def test_repository_selector_rejects_a_path(self):
        self.batch["workspaces"][0]["remote_repo_id"] = "invalid/path"
        self.rejected("start", self.config, message="invalid destination repository ID")

    def test_terminal_errors_strip_control_characters(self):
        r = subprocess.run([os.environ["OFFLOAD_TEST_BINARY"], "unknown\rsubcommand"], env=dict(os.environ, HOME=str(self.home)), capture_output=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"unknownsubcommand", r.stderr)
        self.assertNotIn(b"\r", r.stderr)

    def test_dry_run_flag_cannot_queue_a_live_transfer(self):
        self.rejected("start", self.config, "--dry-run", message="invalid arguments")

    def test_misspelled_selection_field_is_rejected(self):
        item = self.batch["workspaces"][0]
        item["include_untrackd"] = item.pop("include_untracked")
        self.rejected("start", self.config, message="include_untrackd")

    def test_invalid_later_workspace_blocks_entire_batch(self):
        self.batch["workspaces"].append({"source": str(self.home)})
        self.rejected("start", self.config, message="terminal")
