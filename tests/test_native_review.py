"""Native CLI regressions for failures found during the POC review."""
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import unittest
import uuid
from zipfile import ZIP_DEFLATED, ZipFile

import test_offload


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires the native helper")
class NativeReviewTests(unittest.TestCase):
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

    def assert_rejected_before_source_close(self):
        batch = self.start()
        self.wait(batch, lambda rows: any(row.get("error") or row["phase"] == "launched"
                                          for row in rows))
        self.assertFalse((self.root / "closed").exists(), "source session was closed")
        self.assertFalse((self.root / "launches").exists(), "destination agent was launched")
        records = [json.loads(path.read_text()) for path in batch.glob("*/state.json")]
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0].get("error"), records)

    def test_missing_selected_file_keeps_source_alive(self):
        self.item["include_untracked"] = ["absent-file"]
        self.write_config(self.item)
        self.assert_rejected_before_source_close()

    def test_assume_unchanged_dirty_file_keeps_source_alive(self):
        self.git(self.source, "update-index", "--assume-unchanged", "binary")
        self.assert_rejected_before_source_close()

    def test_wrong_registered_repository_keeps_source_alive(self):
        other = self.root / "different-clone"
        self.git(self.root, "clone", str(self.source), str(other))
        # Both clones share an origin URL. The registry ID must match the path.
        self.settings(repos={"id:fixture": str(other)})
        self.assert_rejected_before_source_close()

    def test_unsatisfied_wait_keeps_source_alive(self):
        self.settings(waitSatisfied=False)
        self.assert_rejected_before_source_close()

    def test_other_provider_terminal_is_left_open(self):
        self.settings(agentIdentity="claude")
        self.assert_rejected_before_source_close()

    def test_undelivered_handoff_is_never_reported_as_launched(self):
        self.settings(promptOutcome="not-delivered")
        batch = self.start()
        self.wait(batch, lambda rows: any(row.get("error") or row["phase"] == "launched"
                                          for row in rows))
        record = json.loads(next(batch.glob("*/state.json")).read_text())
        self.assertNotEqual(record["phase"], "launched")
        self.assertTrue(record.get("error"))
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)

    def test_failed_restore_retry_preserves_destination_edits(self):
        # Obtain a real snapshot and replace its second patch to interrupt
        # restoration after the receiver has already mutated tracked files.
        batch = self.start()
        records = self.wait(batch, lambda rows: any(row["phase"] == "launched" for row in rows))
        successful_transfer = next(iter(records))
        original = batch / successful_transfer / "snapshot.zip"
        corrupt = io.BytesIO()
        with ZipFile(original) as source, ZipFile(corrupt, "w", ZIP_DEFLATED) as dest:
            for name in source.namelist():
                data = b"Invalid Git patch\n" if name == "unstaged.patch" else source.read(name)
                dest.writestr(name, data)

        transfer = uuid.uuid4().hex
        payload = corrupt.getvalue()
        receive = [sys.executable, str(self.server), "_receive", transfer, "fixture",
                   str(self.repo), hashlib.sha256(payload).hexdigest()]
        self.command(*receive, payload=payload, success=False)
        state = self.server_home / ".orca-offload" / "incoming" / transfer / "state.json"
        self.assertFalse(any(p.name in {"bundle", "staged.patch", "unstaged.patch", "verify", "budget.json"}
                             or p.name.startswith(("restore-", "incoming-upload-"))
                             for p in state.parent.iterdir()))
        target = Path(json.loads(state.read_text())["path"])
        sentinel = target / "story"
        sentinel.write_text("changed by developer after partial restore\n")
        self.command(*receive, payload=payload, success=False)
        self.assertEqual(sentinel.read_text(), "changed by developer after partial restore\n")
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)
