"""Native receive retains receipts, but no extracted snapshot intermediates."""
import hashlib
import json
import os
import sys
import unittest
import uuid

import test_offload


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires native helper")
class IncomingTests(unittest.TestCase):
    setUp = test_offload.OffloadTests.setUp
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    write_config = test_offload.OffloadTests.write_config
    start = test_offload.OffloadTests.start
    wait = test_offload.OffloadTests.wait

    def test_completed_transfer_retains_receipt_without_restore_temporary_files(self):
        batch = self.start()
        rows = self.wait(batch, lambda rows: any(row.get("error") or row["phase"] == "launched"
                                                for row in rows))
        transfer, record = next(iter(rows.items()))
        self.assertEqual(record["phase"], "launched", record)
        directory = self.server_home / ".orca-offload/incoming" / transfer
        self.assertEqual(json.loads((directory / "state.json").read_text())["phase"], "launched")
        for entry in directory.iterdir():
            self.assertNotIn(entry.name, {"bundle", "staged.patch", "unstaged.patch", "verify", "budget.json"})
            self.assertFalse(entry.name.startswith(("restore-", "incoming-upload-")))

    def test_invalid_small_upload_does_not_accumulate_empty_directories(self):
        payload = b"Harmless non-archive fixture"
        for _ in range(3):
            transfer = uuid.uuid4().hex
            self.command(sys.executable, str(self.server), "_receive", transfer,
                         "fixture", str(self.repo), hashlib.sha256(payload).hexdigest(),
                         payload=payload, success=False)
            self.assertFalse((self.server_home / ".orca-offload/incoming" / transfer).exists())
        self.assertFalse((self.root / "launches").exists())
