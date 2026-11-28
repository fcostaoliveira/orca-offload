"""Destination agent receipts must identify the worktree restored by the transfer."""
import json
import os
import unittest

import test_offload


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires the native helper")
class ReceiptIdentityTest(unittest.TestCase):
    setUp = test_offload.OffloadTests.setUp
    cli = test_offload.OffloadTests.cli
    git = test_offload.OffloadTests.git
    command = test_offload.OffloadTests.command
    write_config = test_offload.OffloadTests.write_config
    start = test_offload.OffloadTests.start
    wait = test_offload.OffloadTests.wait

    def test_positive_receipt_for_another_workspace_requires_review(self):
        config = self.root / "orca.json"
        settings = json.loads(config.read_text())
        settings["receiptWorkspace"] = "other-repo::/other-worktree"
        config.write_text(json.dumps(settings))
        batch = self.start()
        records = self.wait(batch, lambda rows: any(row.get("error") or row["phase"] == "launched"
                                                    for row in rows))
        transfer = next(iter(records))
        self.assertNotEqual(records[transfer]["phase"], "launched")
        saved = self.server_home / ".orca-offload" / "incoming" / transfer / "state.json"
        receipt = json.loads(saved.read_text())
        self.assertEqual(receipt["phase"], "delivery-review")
        self.assertNotEqual(receipt["worktree_id"], receipt["launch"]["worktreeId"])
        self.cli("retry", batch.name)
        self.wait(batch, lambda rows: any("delivery-review result is unknown" in row.get("error", "")
                                          for row in rows))
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)
