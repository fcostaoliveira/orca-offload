"""Deterministic fixture teardown barriers; no live processes or source sessions."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

import fixture_lifecycle
import test_offload


class FixtureLifecycleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="lifecycle tests ")
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name)
        self.root = self.parent / "fixture"
        self.batch = self.root / "client-home/.orca-offload/batches" / ("a" * 32)
        self.batch.mkdir(parents=True)
        (self.root / "native-helper").touch()

    def write(self, name, value, batch=None):
        (batch or self.batch).joinpath(name).write_text(json.dumps(value))

    def test_registered_cleanup_waits_after_visible_error_until_pass_finishes(self):
        # Exercise the actual central registration inherited by NativeReviewTests.
        case = test_offload.OffloadTests("test_bad_untracked_selection_fails_preview")
        case.setUp()
        self.addCleanup(case.doCleanups)
        (case.root / "native-helper").touch()
        batch = case.client_home / ".orca-offload/batches" / ("b" * 32)
        item = batch / ("c" * 32)
        item.mkdir(parents=True)
        self.write("worker-request.json", {"id": "request"}, batch)
        self.write("worker-claimed.json", {"id": "request", "finished": False}, batch)
        (item / "state.json").write_text(json.dumps({"phase": "checkpointing", "error": "Harmless missing fixture file"}))
        blocked = threading.Event()
        real_flock = fcntl.flock

        def observed_flock(file, flags):
            try:
                return real_flock(file, flags)
            except BlockingIOError:
                blocked.set()
                raise

        with (batch / "worker.lock").open("a") as owner:
            real_flock(owner, fcntl.LOCK_EX)
            with mock.patch.object(fixture_lifecycle.fcntl, "flock", side_effect=observed_flock):
                with ThreadPoolExecutor(max_workers=1) as pool:
                    result = pool.submit(case.doCleanups)
                    try:
                        self.assertTrue(blocked.wait(2), "registered cleanup did not wait for the worker")
                        self.assertFalse(result.done())
                        self.assertTrue(case.root.exists())
                        # The pass's final write comes after its per-item error.
                        self.write("worker-claimed.json", {"id": "request", "finished": True}, batch)
                    finally:
                        real_flock(owner, fcntl.LOCK_UN)
                    self.assertTrue(result.result(timeout=2))
        self.assertFalse(case.root.exists())

    def test_unstarted_detached_request_must_claim_before_cleanup(self):
        self.write("worker-request.json", {"id": "new"})
        waiting = threading.Event()
        original_read = fixture_lifecycle._read_receipt

        def observed_read(file):
            result = original_read(file)
            if file.name == "worker-claimed.json" and result is None:
                waiting.set()
            return result

        with mock.patch.object(fixture_lifecycle, "_read_receipt", side_effect=observed_read):
            with ThreadPoolExecutor(max_workers=1) as pool:
                result = pool.submit(fixture_lifecycle.cleanup_fixture, self.root, 2)
                self.assertTrue(waiting.wait(1), "cleanup did not inspect the detached request")
                self.assertFalse(result.done())
                self.assertTrue(self.root.exists())
                with (self.batch / "worker.lock").open("a") as owner:
                    fcntl.flock(owner, fcntl.LOCK_EX)
                    self.write("worker-claimed.json", {"id": "new", "finished": True})
                result.result(timeout=2)
        self.assertFalse(self.root.exists())

    def test_lock_stays_held_during_directory_removal(self):
        real_remove = fixture_lifecycle.shutil.rmtree

        def checked_remove(root):
            # Late detached processes still use the original absolute path and
            # must not recreate its lock on a new inode during removal.
            self.assertFalse(self.root.exists())
            with self.assertRaises(FileNotFoundError):
                (self.batch / "worker.lock").open("a")
            retired_batch = root / self.batch.relative_to(self.root)
            with (retired_batch / "worker.lock").open("a") as contender:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            real_remove(root)

        with mock.patch.object(fixture_lifecycle.shutil, "rmtree", side_effect=checked_remove):
            fixture_lifecycle.cleanup_fixture(self.root)
        self.assertFalse(self.root.exists())

    def test_uncertain_abandoned_and_review_states_are_not_replayed_or_edited(self):
        self.write("worker-request.json", {"id": "uncertain"})
        self.write("worker-claimed.json", {"id": "uncertain", "finished": False})
        self.write("state.json", {"phase": "awaiting-review"})
        abandoned = self.batch.parent / ("d" * 32)
        abandoned.mkdir()
        self.write("worker-request.json", {"id": "unclaimed"}, abandoned)
        self.write("abandoned.json", {"batch_id": abandoned.name}, abandoned)
        records = {file: file.read_bytes() for file in self.root.rglob("*.json")}
        with fixture_lifecycle.settled_fixture_workers(self.root, timeout=.1):
            self.assertEqual({file: file.read_bytes() for file in records}, records)
            self.assertFalse((abandoned / "worker-claimed.json").exists())
        self.assertTrue(self.root.exists())

    def test_timeout_preserves_active_fixture_with_bounded_diagnostics(self):
        self.write("worker-request.json", {"id": "waiting"})
        (self.batch / "worker.log").write_text("Harmless diagnostic.\n" * 2000)
        with (self.batch / "worker.lock").open("a") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX)
            with self.assertRaises(AssertionError) as failure:
                fixture_lifecycle.cleanup_fixture(self.root, timeout=.05)
            self.assertTrue(self.root.exists())
            self.assertIn("Retained fixture", str(failure.exception))
            self.assertIn("Worker still holds", str(failure.exception))
            self.assertIn("worker-request.json", str(failure.exception))
            self.assertLess(len(str(failure.exception)), 8400)

    def test_linked_batch_is_not_followed_outside_fixture(self):
        external = self.parent / "unrelated"
        external.mkdir()
        sentinel = external / "sentinel"
        sentinel.write_text("Keep unrelated state")
        (self.batch.parent / ("e" * 32)).symlink_to(external, target_is_directory=True)
        fixture_lifecycle.cleanup_fixture(self.root)
        self.assertEqual(sentinel.read_text(), "Keep unrelated state")
        self.assertFalse((external / "worker.lock").exists())
