"""Synthetic Orca receipts exercise source safety decisions, never a live runtime."""
import json
import os
import unittest

import test_offload


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires the native helper")
class SourceContract(unittest.TestCase):
    setUp = test_offload.OffloadTests.setUp
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    write_config = test_offload.OffloadTests.write_config
    start = test_offload.OffloadTests.start
    wait = test_offload.OffloadTests.wait

    def settings(self, **changes):
        config = self.root / "orca.json"
        data = json.loads(config.read_text())
        data.update(changes)
        config.write_text(json.dumps(data))

    def reject(self, expected, close_requested=False):
        batch = self.start()
        records = self.wait(batch, lambda rows: any(row.get("error") or row["phase"] == "launched" for row in rows))
        record = next(iter(records.values()))
        self.assertIn(expected, record.get("error", ""))
        self.assertFalse((self.root / "launches").exists())
        self.assertEqual((self.root / "closed").exists(), close_requested)
        self.assertFalse(list(batch.glob("*/close-confirmed.json")))

    def test_pty_change_after_idle_keeps_source_open(self):
        self.settings(terminalAfterWait={"ptyId": "replacement-fixture-pty"})
        self.reject("source session changed")

    def test_incarnation_change_after_checkpoint_keeps_source_open(self):
        self.settings(terminalAfterCheckpoint={"incarnationId": "replacement-fixture-incarnation"})
        self.reject("source session changed since checkpoint review")

    def test_closed_pane_without_process_is_not_checkpointed(self):
        # Orca lists a closed pane's handle as connected without a process; input
        # would start a replacement session.
        self.settings(terminalOverrides={"ptyId": None, "incarnationId": None})
        self.reject("has no running process")
        self.assertFalse((self.root / "sent").exists())

    def test_blocked_idle_keeps_source_open(self):
        self.settings(blockedReason="fixture permission prompt")
        self.reject("source agent is not ready")

    def test_incomplete_inventory_keeps_source_open(self):
        for override in ({"truncated": True}, {"totalCount": 2},
                         {"hostScope": {"hostIds": [], "omittedHostIds": []}},
                         {"hostScope": {"hostIds": ["local"], "omittedHostIds": ["local"]}}):
            with self.subTest(override=override):
                self.setUp()
                self.settings(inventoryOverrides=override)
                self.reject("incomplete source terminal inventory")

    def test_unconfirmed_close_does_not_transfer(self):
        self.settings(ptyKilled=False)
        self.reject("source PTY stop is unconfirmed", close_requested=True)

    def test_stop_verdict_does_not_transfer(self):
        self.settings(ptyStopVerdict="fixture stop uncertain")
        self.reject("source PTY stop is unconfirmed", close_requested=True)

    def test_invalid_checkpoint_text_keeps_source_open(self):
        for text, error in ((" ", "invalid checkpoint"), ("fixture\0note", "invalid checkpoint"),
                            ("x" * 64001, "expected a regular checkpoint")):
            with self.subTest(length=len(text)):
                self.setUp()
                self.settings(checkpointNote=text)
                self.reject(error)

    def test_checkpoint_symlink_keeps_source_open(self):
        self.settings(checkpointNoteKind="symlink")
        self.reject("expected a regular checkpoint")

    def test_structured_journal_receipt_is_recognized(self):
        self.settings(launchKind="structured", promptOutcome="journaled", promptMessageId="fixture-message")
        batch = self.start()
        records = self.wait(batch, lambda rows: any(row.get("error") or row["phase"] == "launched" for row in rows))
        self.assertEqual(next(iter(records.values()))["phase"], "launched")
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)

    def test_structured_receipt_without_message_requires_review(self):
        self.settings(launchKind="structured", promptOutcome="journaled")
        batch = self.start()
        records = self.wait(batch, lambda rows: any(row.get("error") or row["phase"] == "launched" for row in rows))
        self.assertIn("without confirming checkpoint delivery", next(iter(records.values()))["error"])
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)
