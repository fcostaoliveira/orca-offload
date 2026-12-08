"""Synthetic v0.4.0 receipts and configuration edits; no live source sessions."""
import json
import os
import subprocess
import unittest

import test_checkpoint_review as fixtures


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires native helper")
class ReviewUpgradeTests(unittest.TestCase):
    setUp = fixtures.CheckpointReviewTests.setUp
    command = fixtures.CheckpointReviewTests.command
    git = fixtures.CheckpointReviewTests.git
    cli = fixtures.CheckpointReviewTests.cli
    start = fixtures.CheckpointReviewTests.start
    wait = fixtures.CheckpointReviewTests.wait
    write_config = fixtures.CheckpointReviewTests.write_config
    settings = fixtures.CheckpointReviewTests.settings
    prepared = fixtures.CheckpointReviewTests.prepared
    finished_worker = fixtures.CheckpointReviewTests.finished_worker
    assert_source_open = fixtures.CheckpointReviewTests.assert_source_open
    sentinel = fixtures.CheckpointReviewTests.sentinel
    approve_fixture_checkpoints = False

    def legacy(self, phase="snapshotted"):
        batch, transfer = self.prepared()
        # Model only the fixture Orca's positive close acknowledgement.
        closed = json.loads(self.command(str(self.orca), "terminal", "close", "--terminal", "test-terminal").stdout)["result"]["close"]
        (transfer / "close-confirmed.json").write_text(json.dumps(closed))
        self.strip_review(transfer, phase)
        return batch, transfer

    def strip_review(self, transfer, phase):
        for name in ("review-binding.json", "review-approved.json", "checkpoint-requested.json"):
            (transfer / name).unlink(missing_ok=True)
        state = json.loads((transfer / "state.json").read_text())
        state["phase"] = phase
        state.pop("next_step", None)
        (transfer / "state.json").write_text(json.dumps(state))

    def launched(self, batch):
        rows = self.wait(batch, lambda rows: any(r.get("error") or r["phase"] == "launched" for r in rows))
        row, = rows.values()
        self.assertEqual(row["phase"], "launched", row)
        self.finished_worker(batch)
        return row

    def test_closed_legacy_archive_requires_review_and_never_recaptures_source(self):
        batch, transfer = self.legacy("checkpointed")
        archive = (transfer / "snapshot.zip").read_bytes()
        (transfer / "handoff.md").write_text("Different loose note, not the archived checkpoint.\n")
        (self.source / "story").write_text("Later harmless source edit.\n")
        self.cli("_worker", batch)
        self.assertEqual(json.loads((transfer / "state.json").read_text())["phase"], "awaiting-review-closed")
        self.assertFalse((transfer / "review-approved.json").exists())
        self.assertFalse((self.root / "launches").exists())
        result = self.cli("review", batch.name, payload=b"yes\n")
        self.assertIn(b"Source is already closed", result.stdout)
        self.assertIn(self.sentinel.splitlines()[0].encode(), result.stdout)
        self.assertNotIn(b"Different loose note", result.stdout)
        row = self.launched(batch)
        from pathlib import Path
        self.assertEqual((Path(row["path"]) / "story").read_text(), "unstaged\n")
        self.assertEqual((transfer / "snapshot.zip").read_bytes(), archive)
        self.assertEqual((self.root / "closed").read_text().splitlines(), ["test-terminal"])
        self.assertEqual((self.root / "sent").read_text().splitlines(), ["test-terminal"])

    def test_review_can_recover_close_receipt_before_phase_save_and_refuse(self):
        batch, transfer = self.legacy("checkpointing")
        result = self.cli("review", batch.name, payload=b"no\n")
        self.assertIn(b"Source is already closed", result.stdout)
        self.cli("_worker", batch)
        row = json.loads((transfer / "state.json").read_text())
        self.assertEqual(row["phase"], "review-declined")
        self.assertIn("Source was already closed", row["error"])
        self.assertFalse((self.root / "launches").exists())
        self.assertEqual(len((self.root / "closed").read_text().splitlines()), 1)

    def test_missing_receipt_and_missing_archive_fail_without_new_operations(self):
        batch, transfer = self.legacy()
        receipt = transfer / "close-confirmed.json"
        saved = receipt.read_bytes()
        receipt.unlink()
        self.assertIn(b"close is unconfirmed", self.cli("review", batch.name, payload=b"yes\n", success=False).stderr)
        receipt.write_bytes(saved)
        (transfer / "snapshot.zip").unlink()
        self.assertIn(b"snapshot is missing", self.cli("review", batch.name, payload=b"yes\n", success=False).stderr)
        self.assertFalse((self.root / "launches").exists())
        self.assertFalse((transfer / "review-approved.json").exists())
        self.assertEqual(len((self.root / "sent").read_text().splitlines()), 1)

    def test_legacy_request_without_close_receipt_is_not_resent(self):
        batch, transfer = self.prepared()
        self.strip_review(transfer, "checkpointing")
        self.cli("_worker", batch)
        self.assertIn("Previous checkpoint request result is unknown", json.loads((transfer / "state.json").read_text())["error"])
        self.assertEqual(len((self.root / "sent").read_text().splitlines()), 1)
        self.assert_source_open()

    def test_invalid_close_receipt_or_reopened_source_blocks_recovery(self):
        batch, transfer = self.legacy()
        file = transfer / "close-confirmed.json"
        original = json.loads(file.read_text())
        for change in ({"ptyKilled": False}, {"handle": "other-fixture"}, {"ptyStopVerdict": "unknown"}):
            file.write_text(json.dumps(dict(original, **change)))
            result = self.cli("review", batch.name, payload=b"yes\n", success=False)
            self.assertIn(b"close receipt is invalid", result.stderr)
        file.write_text(json.dumps(original))
        next(self.root.glob("closed-*")).unlink()
        result = self.cli("review", batch.name, payload=b"yes\n", success=False)
        self.assertIn(b"legacy recovery will not close it", result.stderr)
        self.assertFalse((transfer / "review-approved.json").exists())
        self.assertEqual(len((self.root / "closed").read_text().splitlines()), 1)

    def test_completed_source_record_is_kept_without_review_or_launch(self):
        batch, transfer = self.prepared()
        self.cli("review", batch.name, payload=b"yes\n")
        self.launched(batch)
        self.strip_review(transfer, "launched")
        before = (transfer / "state.json").read_bytes()
        self.cli("review", batch.name, payload=b"yes\n")
        self.cli("_worker", batch)
        self.assertEqual((transfer / "state.json").read_bytes(), before)
        self.assertFalse((transfer / "review-binding.json").exists())
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)

    def test_previously_delivered_legacy_transfer_reuses_receipt_without_restore(self):
        batch, transfer = self.prepared()
        self.cli("review", batch.name, payload=b"yes\n")
        row = self.launched(batch)
        from pathlib import Path
        destination_file = Path(row["path"]) / "story"
        destination_file.write_text("Harmless destination work after launch.\n")
        self.strip_review(transfer, "snapshotted")
        self.cli("review", batch.name, payload=b"yes\n")
        self.launched(batch)
        self.assertEqual(destination_file.read_text(), "Harmless destination work after launch.\n")
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)
        self.assertEqual(len((self.root / "closed").read_text().splitlines()), 1)

    def test_uncertain_destination_launch_is_not_repeated_by_legacy_recovery(self):
        batch, transfer = self.prepared()
        (self.root / "lose-launch-reply").touch()
        self.cli("review", batch.name, payload=b"yes\n")
        self.wait(batch, lambda rows: any(r.get("error") for r in rows))
        self.finished_worker(batch)
        self.strip_review(transfer, "snapshotted")
        self.cli("review", batch.name, payload=b"yes\n")
        rows = self.wait(batch, lambda rows: any("launching result is unknown" in r.get("error", "") for r in rows))
        self.finished_worker(batch)
        self.assertTrue(rows)
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)
        self.assertEqual(len((self.root / "closed").read_text().splitlines()), 1)

    def test_edited_destination_fields_after_approval_stop_before_any_remote_call(self):
        batch, transfer = self.prepared()
        (self.root / "codex").write_text("#!/bin/sh\nexit 1\n")
        self.cli("review", batch.name, payload=b"yes\n")
        self.wait(batch, lambda rows: any(r.get("error") for r in rows))
        self.finished_worker(batch)
        (self.root / "codex").write_text("#!/bin/sh\nexit 0\n")
        # Install the recorder after the expected prerequisite check. In
        # loopback CI that check itself legitimately uses SSH.
        ssh = self.root / "ssh"
        ssh.write_text('#!/bin/sh\nprintf attempted > "$OFFLOAD_FIXTURE/remote-attempt"\nexit 99\n')
        ssh.chmod(0o700)
        config_path = batch / "config.json"
        original = config_path.read_text()
        edits = [(False, "ssh_host", "uncontacted-fixture"),
                 (False, "remote_script", "/unexecuted/helper"),
                 (False, "orca_environment", "uncontacted-environment"),
                 (False, "orca_receiver", "/unexecuted/receiver"),
                 (True, "remote_repo_id", "other-fixture"),
                 (True, "remote_repo_path", "/uncontacted/repository"),
                 (True, "agent", "claude")]
        for item, key, value in edits:
            with self.subTest(field=key):
                config = json.loads(original)
                (config["workspaces"][0] if item else config)[key] = value
                config_path.write_text(json.dumps(config))
                self.cli("_worker", batch)
                self.assertIn("reviewed destination configuration changed", json.loads((transfer / "state.json").read_text())["error"])
                self.assert_source_open()
                self.assertFalse((self.root / "remote-attempt").exists())
        config_path.write_text(original)

    def test_destination_change_during_review_cannot_be_approved(self):
        batch, transfer = self.prepared()
        proc = subprocess.Popen([*self.program, "review", batch.name], env=self.env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        output = b""
        while not output.endswith(b"Enter leaves it pending: "):
            chunk = proc.stdout.read(1)
            self.assertTrue(chunk, output)
            output += chunk
        file = batch / "config.json"
        config = json.loads(file.read_text())
        config["workspaces"][0]["remote_repo_id"] = "different-fixture"
        file.write_text(json.dumps(config))
        _, error = proc.communicate(b"yes\n", timeout=10)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"reviewed destination configuration changed", error)
        self.assertFalse((transfer / "review-approved.json").exists())
        self.assert_source_open()
