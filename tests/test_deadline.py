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

    def test_unbounded_timeout_is_rejected_before_launching_rpc(self):
        self.env["ORCA_OFFLOAD_RPC_TIMEOUT_SECONDS"] = "3601"
        result = self.cli("preview", self.config, success=False)
        self.assertIn(b"between 1 and 3600", result.stderr)

    def test_stalled_remote_base_leaves_session_open_and_next_item_launches(self):
        self.env["ORCA_OFFLOAD_RPC_TIMEOUT_SECONDS"] = "5"
        stalled = self.root / "stalled source"
        self.git(self.root, "clone", str(self.source), str(stalled))
        destination = str(self.root / "stalled destination")
        body = self.server.read_text()
        stall = self.root / "stall-base"
        stall.touch()
        # Stall this item's read-only preflight exactly once, then fail fast, so
        # only one RPC in the whole test depends on the short deadline. Bound the
        # fixture independently: a disconnected SSH client cannot reap a remote PID.
        self.server.write_text(body.replace(
            "import os, runpy, sys",
            "import os, runpy, sys, time\n"
            f"if sys.argv[1:3] == ['_base', {destination!r}]:\n"
            f"    if os.path.exists({str(stall)!r}): time.sleep(12)\n"
            "    sys.exit('fixture destination offline')",
        ))
        self.write_config(dict(self.item, source=str(stalled), remote_repo_path=destination,
                               include_untracked=[]), self.item)
        self.approve_fixture_checkpoints = False
        batch = self.start()
        # Pass 1: the stalled item hits the deadline; the healthy item still checkpoints.
        self.wait(batch, lambda rows: any("RPC deadline exceeded" in row.get("error", "")
                                          for row in rows)
                  and any(row["phase"] == "awaiting-review" for row in rows))
        self.assertFalse((self.root / "closed").exists())
        # Pass 2 runs with production deadlines and no stall: nothing left to race.
        stall.unlink()
        del self.env["ORCA_OFFLOAD_RPC_TIMEOUT_SECONDS"]
        self.approve_fixture_checkpoints = True
        self.wait(batch, lambda rows: any(row["phase"] == "launched" for row in rows))
        self.assertEqual(len((self.root / "closed").read_text().splitlines()), 1)
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)
