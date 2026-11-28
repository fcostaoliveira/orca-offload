"""Exercise retry coalescing and workspace ownership with a held worker lock."""
import fcntl
import json
import os
import unittest
import uuid

import test_offload


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires the native helper")
class BatchIsolationTests(unittest.TestCase):
    setUp = test_offload.OffloadTests.setUp
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    write_config = test_offload.OffloadTests.write_config
    start = test_offload.OffloadTests.start
    wait = test_offload.OffloadTests.wait

    def test_held_batch_coalesces_retry_and_allows_an_independent_batch(self):
        batch = self.client_home / ".orca-offload" / "batches" / uuid.uuid4().hex
        batch.mkdir(parents=True)
        transfer = uuid.uuid4().hex
        config = json.loads(self.config.read_text())
        config["workspaces"][0]["id"] = transfer
        (batch / "config.json").write_text(json.dumps(config))

        with (batch / "worker.lock").open("a") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX)
            self.cli("_worker", batch)
            self.assertFalse((batch / transfer).exists())
            self.cli("start", self.config, success=False)

            second = self.root / "independent-source"
            self.git(self.root, "clone", str(self.source), str(second))
            self.write_config(dict(self.item, source=str(second), include_untracked=[]))
            independent = self.start()
            self.wait(independent, lambda rows: any(r["phase"] == "launched" for r in rows))
            self.assertFalse((batch / transfer).exists())
