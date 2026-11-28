"""Bound a responsive connection whose remote RPC stops making progress."""
import os
import unittest

import test_offload


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires the native helper")
class RpcDeadlineTests(unittest.TestCase):
    setUp = test_offload.OffloadTests.setUp
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    write_config = test_offload.OffloadTests.write_config
    start = test_offload.OffloadTests.start
    wait = test_offload.OffloadTests.wait

    def test_stalled_remote_base_leaves_session_open_and_next_item_launches(self):
        self.env["ORCA_OFFLOAD_RPC_TIMEOUT_SECONDS"] = "5"
        stalled = self.root / "stalled source"
        self.git(self.root, "clone", str(self.source), str(stalled))
        destination = str(self.root / "stalled destination")
        body = self.server.read_text()
        # Stall only the first item's read-only preflight. Bound the fixture
        # independently because a disconnected SSH client cannot reap a remote PID.
        self.server.write_text(body.replace(
            "import os, runpy, sys",
            "import os, runpy, sys, time\n"
            f"if sys.argv[1:3] == ['_base', {destination!r}]: time.sleep(12)",
        ))
        self.write_config(dict(self.item, source=str(stalled), remote_repo_path=destination,
                               include_untracked=[]), self.item)
        batch = self.start()
        self.wait(batch, lambda rows: any("RPC deadline exceeded" in row.get("error", "")
                                          for row in rows)
                  and any(row["phase"] == "launched" for row in rows))
        self.assertEqual(len((self.root / "closed").read_text().splitlines()), 1)
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)
