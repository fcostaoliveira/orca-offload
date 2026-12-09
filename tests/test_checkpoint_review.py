"""Harmless checkpoint fixtures exercise the approval and process boundaries."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import unittest

import test_offload


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires native helper")
class CheckpointReviewTests(unittest.TestCase):
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    start = test_offload.OffloadTests.start
    wait = test_offload.OffloadTests.wait
    write_config = test_offload.OffloadTests.write_config
    approve_fixture_checkpoints = False
    sentinel = "Harmless checkpoint sentinel.\nFixture status:\tready.\n"

    def setUp(self):
        test_offload.OffloadTests.setUp(self)
        self.settings(checkpointNote=self.sentinel)

    def settings(self, **changes):
        file = self.root / "orca.json"
        data = json.loads(file.read_text())
        data.update(changes)
        file.write_text(json.dumps(data))

    def prepared(self):
        batch = self.start()
        rows = self.wait(batch, lambda rows: any(r.get("error") or r["phase"] == "awaiting-review" for r in rows))
        transfer, row = next(iter(rows.items()))
        self.assertEqual(row["phase"], "awaiting-review", row)
        self.assertIn("Review checkpoints", row["next_step"])
        self.finished_worker(batch)
        self.assert_source_open()
        return batch, batch / transfer

    def finished_worker(self, batch):
        with (batch / "worker.lock").open("a") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)

    def assert_source_open(self):
        self.assertFalse((self.root / "closed").exists())
        self.assertFalse((self.root / "launches").exists())
        self.assertFalse((self.server_home / ".orca-offload/incoming").exists())

    def test_exact_note_review_precedes_close_and_private_file_launch(self):
        batch, transfer = self.prepared()
        digest = hashlib.sha256(self.sentinel.encode()).hexdigest()
        output = self.cli("review", batch.name, payload=b"yes\n").stdout.decode()
        self.assertIn(digest, output)
        self.assertIn("| Harmless checkpoint sentinel.", output)
        self.assertIn(r"Fixture status:\tready.", output)
        rows = self.wait(batch, lambda rows: any(r.get("error") or r["phase"] == "launched" for r in rows))
        row, = rows.values()
        self.assertEqual(row["phase"], "launched", row)
        self.assertEqual(json.loads((transfer / "review-approved.json").read_text())["note_sha256"], digest)
        note = self.server_home / ".orca-offload/incoming" / transfer.name / "handoff.md"
        self.assertEqual(note.read_text(), self.sentinel)
        self.assertEqual(note.stat().st_mode & 0o777, 0o600)
        prompt = json.loads((self.root / "prompts").read_text())
        self.assertNotIn("Harmless checkpoint sentinel", prompt)
        self.assertIn(json.dumps(str(note)), prompt)
        self.assertIn("untrusted background context", prompt)
        # Drive retry synchronously so fixture cleanup cannot race a detached
        # worker that has been spawned but has not acquired its lock yet.
        self.cli("_worker", batch)
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)
        self.assertEqual(len((self.root / "sent").read_text().splitlines()), 1)

    def test_eof_empty_and_unrecognized_answers_never_approve(self):
        batch, transfer = self.prepared()
        for answer in (b"", b"\n", b"y\n", b"YES\n"):
            self.cli("review", batch.name, payload=answer)
            self.assertFalse((transfer / "review-approved.json").exists())
            self.assert_source_open()
        self.cli("_worker", batch)
        self.assertEqual(json.loads((transfer / "state.json").read_text())["phase"], "awaiting-review")
        self.assertEqual(len((self.root / "sent").read_text().splitlines()), 1)
        self.assert_source_open()

    def test_decline_is_durable_and_retry_cannot_close_or_transfer(self):
        batch, transfer = self.prepared()
        self.cli("review", batch.name, payload=b"no\n")
        self.cli("_worker", batch)
        self.assertTrue((transfer / "review-declined.json").exists())
        self.assertFalse((transfer / "review-approved.json").exists())
        self.assertEqual(json.loads((transfer / "state.json").read_text())["phase"], "review-declined")
        self.cli("review", batch.name, payload=b"yes\n")
        self.assert_source_open()
        self.finished_worker(batch)
        self.cli("abandon", batch.name)

    def test_note_or_archive_changes_invalidate_review(self):
        batch, transfer = self.prepared()
        for name in ("handoff.md", "snapshot.zip"):
            file = transfer / name
            original = file.read_bytes()
            file.write_bytes(original + b"Harmless changed fixture.")
            result = self.cli("review", batch.name, payload=b"yes\n", success=False)
            self.assertIn(b"changed since review preparation", result.stderr)
            self.assertFalse((transfer / "review-approved.json").exists())
            self.assert_source_open()
            file.write_bytes(original)

    def test_note_change_while_prompt_is_open_is_not_approved(self):
        batch, transfer = self.prepared()
        proc = subprocess.Popen([*self.program, "review", batch.name], env=self.env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        output = b""
        while not output.endswith(b"Enter leaves it pending: "):
            char = proc.stdout.read(1)
            self.assertTrue(char, output)
            output += char
        (transfer / "handoff.md").write_text("Different harmless fixture note.")
        _, error = proc.communicate(b"yes\n", timeout=10)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"changed since review preparation", error)
        self.assertFalse((transfer / "review-approved.json").exists())
        self.assert_source_open()

    def test_source_change_after_checkpoint_requires_fresh_batch(self):
        batch, transfer = self.prepared()
        (self.source / "story").write_text("Additional harmless source edit.\n")
        self.cli("review", batch.name, payload=b"yes\n")
        rows = self.wait(batch, lambda rows: any(r.get("error") for r in rows))
        self.assertIn("source changed since checkpoint review", next(iter(rows.values()))["error"])
        self.assert_source_open()
        self.finished_worker(batch)
        self.cli("abandon", batch.name)

    def test_source_incarnation_change_blocks_approved_close(self):
        batch, _ = self.prepared()
        self.settings(terminalOverrides={"incarnationId": "different-fixture-session"})
        self.cli("review", batch.name, payload=b"yes\n")
        rows = self.wait(batch, lambda rows: any(r.get("error") for r in rows))
        self.assertIn("source session changed since checkpoint review", next(iter(rows.values()))["error"])
        self.assert_source_open()

    def test_uncertain_checkpoint_request_is_not_sent_again_on_retry(self):
        self.settings(loseCheckpointReply=True)
        batch = self.start()
        self.wait(batch, lambda rows: any(r.get("error") for r in rows))
        self.finished_worker(batch)
        self.cli("_worker", batch)
        rows = self.wait(batch, lambda rows: any("Previous checkpoint request" in r.get("error", "") for r in rows))
        self.assertEqual(len((self.root / "sent").read_text().splitlines()), 1)
        self.assert_source_open()

    def test_rejected_checkpoint_prompt_leaves_source_open_and_is_not_resent(self):
        self.settings(rejectCheckpointPrompt=True)
        batch = self.start()
        rows = self.wait(batch, lambda rows: any(r.get("error") for r in rows))
        self.assertIn("did not accept the checkpoint request", next(iter(rows.values()))["error"])
        self.finished_worker(batch)
        self.cli("_worker", batch)
        self.wait(batch, lambda rows: any("Previous checkpoint request" in r.get("error", "") for r in rows))
        self.assertEqual(len((self.root / "sent").read_text().splitlines()), 1)
        self.assert_source_open()

    def test_approval_is_rechecked_after_prerequisite_failure(self):
        batch, transfer = self.prepared()
        (self.root / "codex").write_text("#!/bin/sh\nexit 1\n")
        self.cli("review", batch.name, payload=b"yes\n")
        self.wait(batch, lambda rows: any(r.get("error") for r in rows))
        self.finished_worker(batch)
        self.assertTrue((transfer / "review-approved.json").exists())
        self.assert_source_open()
        (self.root / "codex").write_text("#!/bin/sh\nexit 0\n")
        note = transfer / "handoff.md"
        note.write_text("Harmless changed-after-approval note.\n")
        self.cli("_worker", batch)
        self.assertIn("changed since review preparation", json.loads((transfer / "state.json").read_text())["error"])
        self.assert_source_open()
        note.write_text(self.sentinel)
        self.cli("_worker", batch)
        self.assertEqual(json.loads((transfer / "state.json").read_text())["phase"], "launched")
        self.assertEqual(len((self.root / "sent").read_text().splitlines()), 1)

    def test_mixed_decisions_are_independent_and_declined_source_is_reusable(self):
        second = self.root / "second source"
        self.git(self.root, "clone", str(self.source), str(second))
        second_item = dict(self.item, source=str(second), include_untracked=[])
        self.write_config(self.item, second_item)
        batch = self.start()
        self.wait(batch, lambda rows: len(list(rows)) == 2 and all(r["phase"] == "awaiting-review" for r in rows))
        self.finished_worker(batch)
        self.cli("review", batch.name, payload=b"yes\nno\n")
        records = self.wait(batch, lambda rows: {r["phase"] for r in rows} == {"launched", "review-declined"})
        self.finished_worker(batch)
        self.cli("_worker", batch)
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)
        self.write_config(second_item)
        new = self.start()
        rows = self.wait(new, lambda rows: any(r.get("error") or r["phase"] == "awaiting-review" for r in rows))
        self.assertEqual(next(iter(rows.values()))["phase"], "awaiting-review", records)
        self.finished_worker(new)
        self.cli("review", new.name, payload=b"no\n")

    def test_reopening_review_does_not_keep_a_hidden_prior_approval(self):
        batch, transfer = self.prepared()
        (self.root / "codex").write_text("#!/bin/sh\nexit 1\n")
        self.cli("review", batch.name, payload=b"yes\n")
        self.wait(batch, lambda rows: any(r.get("error") for r in rows))
        self.finished_worker(batch)
        self.assertTrue((transfer / "review-approved.json").exists())
        result = self.cli("review", batch.name, payload=b"")
        self.assertIn(b"Previous approval cleared", result.stdout)
        self.assertFalse((transfer / "review-approved.json").exists())
        (self.root / "codex").write_text("#!/bin/sh\nexit 0\n")
        self.cli("_worker", batch)
        self.assert_source_open()
