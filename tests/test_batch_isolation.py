"""Exercise retry coalescing and workspace ownership with a held worker lock."""
import fcntl
import json
import os
import time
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

    def wait_file(self, file):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if file.exists():
                return
            time.sleep(.02)
        self.fail(f"Fixture barrier did not appear: {file}")

    def test_normal_review_retry_overlap_keeps_the_retry(self):
        self.approve_fixture_checkpoints = False
        second = self.root / "second source"
        self.git(self.root, "clone", str(self.source), str(second))
        unavailable = self.root / "unavailable repository path"
        self.write_config(self.item, dict(self.item, source=str(second),
                                          remote_repo_path=str(unavailable), include_untracked=[]))
        # The synthetic receiver captures one failed prerequisite response and
        # holds it while the source still owns worker.lock. No production hook.
        script = self.server.read_text()
        gate = f'''
from pathlib import Path
import subprocess, time
fixture = Path({str(self.root)!r})
if sys.argv[1:2] == ["_base"] and sys.argv[2] == {str(unavailable)!r} and (fixture / "hold-base").exists():
    (fixture / "hold-base").unlink()
    reply = subprocess.run([{self.program[0]!r}, *sys.argv[1:]], capture_output=True)
    (fixture / "base-held").touch()
    deadline = time.monotonic() + 15
    while not (fixture / "release-base").exists():
        if time.monotonic() > deadline:
            sys.exit("Fixture barrier timed out")
        time.sleep(.02)
    sys.stdout.buffer.write(reply.stdout)
    sys.stderr.buffer.write(reply.stderr)
    sys.exit(reply.returncode)
'''
        self.server.write_text(script.replace("os.execv(", gate + "\nos.execv("))
        batch = self.start()
        self.wait(batch, lambda rows: len(list(rows)) == 2
                  and any(r["phase"] == "awaiting-review" for r in rows)
                  and any(r.get("error") for r in rows))
        with (batch / "worker.lock").open("a") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
        (self.root / "hold-base").touch()
        self.cli("review", batch.name, payload=b"yes\n")
        self.wait_file(self.root / "base-held")
        # This is the tagged failure's normal entry point: one item is launched,
        # another has its old error, and Review's detached pass is still active.
        rows = [json.loads(p.read_text()) for p in batch.glob("*/state.json")]
        self.assertTrue(any(r["phase"] == "launched" for r in rows), rows)
        unavailable.symlink_to(self.repo, target_is_directory=True)
        started = time.monotonic()
        self.cli("retry", batch.name)
        self.assertLess(time.monotonic() - started, 2, "Retry waited for the active worker")
        # Hold the failed response long enough for the old nonblocking worker
        # to exit on contention; the fixed worker waits on the kernel lock.
        time.sleep(.3)
        (self.root / "release-base").touch()
        self.wait(batch, lambda rows: any(r["phase"] == "awaiting-review" for r in rows))
        with (batch / "worker.lock").open("a") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
        self.cli("review", batch.name, payload=b"yes\n")
        self.wait(batch, lambda rows: sum(r["phase"] == "launched" for r in rows) == 2)
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 2)
        self.assertEqual(len((self.root / "sent").read_text().splitlines()), 2)
        self.assertEqual(len((self.root / "closed").read_text().splitlines()), 2)

    def test_explicit_retries_are_durable_coalesced_and_do_not_approve(self):
        self.approve_fixture_checkpoints = False
        batch = self.client_home / ".orca-offload/batches" / uuid.uuid4().hex
        batch.mkdir(parents=True)
        config = json.loads(self.config.read_text())
        transfer = uuid.uuid4().hex
        config["workspaces"][0]["id"] = transfer
        (batch / "config.json").write_text(json.dumps(config))
        with (batch / "worker.lock").open("a") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            for _ in range(3):
                started = time.monotonic()
                self.cli("retry", batch.name)
                self.assertLess(time.monotonic() - started, 2)
            requested = json.loads((batch / "worker-request.json").read_text())
            self.assertFalse((batch / "worker-claimed.json").exists())
            self.assertFalse((batch / transfer).exists())
            time.sleep(.1)
        self.wait(batch, lambda rows: any(r["phase"] == "awaiting-review" for r in rows))
        # A queued worker can also be replayed as a process after completion;
        # the same claimed generation must never run another pass.
        self.cli("_worker-queued", batch)
        claimed = json.loads((batch / "worker-claimed.json").read_text())
        self.assertEqual(claimed, dict(id=requested["id"], finished=True))
        self.assertEqual(len((self.root / "sent").read_text().splitlines()), 1)
        self.assertFalse((self.root / "closed").exists())
        self.assertFalse((self.root / "launches").exists())

    def test_claimed_uncertain_pass_needs_a_new_explicit_request(self):
        batch = self.client_home / ".orca-offload/batches" / uuid.uuid4().hex
        batch.mkdir(parents=True)
        config = json.loads(self.config.read_text())
        transfer = uuid.uuid4().hex
        config["workspaces"][0]["id"] = transfer
        (batch / "config.json").write_text(json.dumps(config))
        request = uuid.uuid4().hex
        (batch / "worker-request.json").write_text(json.dumps(dict(id=request)))
        (batch / "worker-claimed.json").write_text(json.dumps(dict(id=request, finished=False)))
        self.cli("_worker-queued", batch)
        self.assertFalse((batch / transfer).exists())
        self.assertFalse((self.root / "sent").exists())
        self.approve_fixture_checkpoints = False
        self.cli("retry", batch.name)
        self.wait(batch, lambda rows: any(r["phase"] == "awaiting-review" for r in rows))
        self.assertNotEqual(json.loads((batch / "worker-request.json").read_text())["id"], request)
        self.assertEqual(len((self.root / "sent").read_text().splitlines()), 1)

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
