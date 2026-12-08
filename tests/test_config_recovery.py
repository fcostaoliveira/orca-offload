"""Explicit release of failed pre-close batches."""
import fcntl
import os
import unittest

import test_offload


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires native helper")
class ConfigRecovery(unittest.TestCase):
    setUp = test_offload.OffloadTests.setUp
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    write_config = test_offload.OffloadTests.write_config
    start = test_offload.OffloadTests.start
    wait = test_offload.OffloadTests.wait

    def test_abandon_before_close_then_start_corrected_batch(self):
        self.write_config(dict(self.item, remote_repo_id="nonexistent"))
        batch = self.start()
        self.wait(batch, lambda rows: any(row.get("error") for row in rows))
        self.assertFalse((self.root / "closed").exists())
        with (batch / "worker.lock").open("a") as worker:
            fcntl.flock(worker, fcntl.LOCK_EX)
            busy = self.cli("abandon", batch.name, success=False)
            self.assertIn(b"batch is still running", busy.stderr)
            self.assertFalse((batch / "abandoned.json").exists())
        self.cli("abandon", batch.name)
        self.cli("retry", batch.name, success=False)
        self.write_config(self.item)
        corrected = self.start()
        self.wait(corrected, lambda rows: any(row["phase"] == "launched" for row in rows))
        with (corrected / "worker.lock").open("a") as worker:
            fcntl.flock(worker, fcntl.LOCK_EX)
        complete = self.cli("abandon", corrected.name, success=False)
        self.assertIn(b"batch is already complete", complete.stderr)
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)
