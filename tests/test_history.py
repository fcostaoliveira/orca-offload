"""Black-box coverage of Git transfer scope and origin credential handling."""
import json
import os
import unittest
from zipfile import ZipFile

import test_offload


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires the native helper")
class HistoryTests(unittest.TestCase):
    setUp = test_offload.OffloadTests.setUp
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    write_config = test_offload.OffloadTests.write_config
    start = test_offload.OffloadTests.start
    wait = test_offload.OffloadTests.wait

    def test_remote_ahead_needs_no_history_bundle(self):
        self.git(self.repo, "fetch", "origin", "HEAD")
        self.git(self.repo, "merge", "--ff-only", "FETCH_HEAD")
        self.git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                 "commit", "--allow-empty", "-m", "Destination-only commit")
        batch = self.start()
        records = self.wait(batch, lambda rows: any(row.get("error") or row["phase"] == "launched"
                                                   for row in rows))
        transfer, row = next(iter(records.items()))
        self.assertEqual(row["phase"], "launched", row)
        with ZipFile(batch / transfer / "snapshot.zip") as archive:
            self.assertNotIn("commits.bundle", archive.namelist())

    def test_unrelated_registered_repo_refused_before_checkpoint(self):
        other = self.root / "unrelated"
        self.git(self.root, "init", str(other))
        self.git(other, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                 "commit", "--allow-empty", "-m", "Unrelated root")
        self.git(other, "remote", "add", "origin", str(self.source))
        (self.root / "orca.json").write_text(json.dumps({"repos": {"id:fixture": str(other)}}))
        self.write_config(dict(self.item, remote_repo_path=str(other)))
        batch = self.start()
        records = self.wait(batch, lambda rows: any(row.get("error") for row in rows))
        self.assertIn("shared Git history", next(iter(records.values()))["error"])
        self.assertFalse((self.root / "closed").exists())

    def test_credential_bearing_origin_refused_without_echo(self):
        # All URL variants are local configuration data; none is contacted.
        for suffix in ["fixture-secret@example.test/repo", "example.test/repo?key=fixture-secret",
                       "example.test/repo#fixture-secret"]:
            with self.subTest(suffix=suffix):
                self.git(self.source, "remote", "set-url", "origin", "https://" + suffix)
                reply = self.cli("preview", self.config, success=False)
                self.assertIn(b"Git origin", reply.stderr)
                self.assertNotIn(b"fixture-secret", reply.stdout + reply.stderr)
                self.assertFalse((self.root / "sent").exists())
