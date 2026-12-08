"""Small honest archives exercise size/identity checks; no large expansion fixtures."""
import hashlib
import io
import json
import os
import sys
import unittest
import warnings
from zipfile import ZipFile, ZIP_DEFLATED

import test_offload


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires the native helper")
class ArchiveBoundaries(unittest.TestCase):
    setUp = test_offload.OffloadTests.setUp
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    write_config = test_offload.OffloadTests.write_config
    start = test_offload.OffloadTests.start
    wait = test_offload.OffloadTests.wait

    def reject_archive(self, payload, expected):
        transfer = "a" * 32
        result = self.command(sys.executable, str(self.server), "_receive", transfer,
                              "fixture", str(self.repo), hashlib.sha256(payload).hexdigest(),
                              payload=payload, success=False)
        self.assertIn(expected, result.stderr.decode())
        self.assertFalse((self.root / "launches").exists())
        self.assertFalse((self.root / f"offload-{transfer[:16]}").exists())

    def test_manifest_size_boundary_rejected_before_parsing(self):
        payload = io.BytesIO()
        with ZipFile(payload, "w", ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", b" " * (8 * 1024 * 1024 + 1))
        self.reject_archive(payload.getvalue(), "manifest exceeds limit")

    def test_duplicate_archive_member_is_rejected(self):
        payload = io.BytesIO()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with ZipFile(payload, "w", ZIP_DEFLATED) as archive:
                archive.writestr("manifest.json", b"{}")
                archive.writestr("manifest.json", b"{}")
        self.reject_archive(payload.getvalue(), "duplicate ZIP member")

    def test_completed_transfer_identity_cannot_be_reused_for_another_request(self):
        batch = self.start()
        records = self.wait(batch, lambda rows: any(row.get("error") or row["phase"] == "launched" for row in rows))
        transfer, record = next(iter(records.items()))
        self.assertEqual(record["phase"], "launched", record)
        payload = (batch / transfer / "snapshot.zip").read_bytes()
        digest = hashlib.sha256(payload).hexdigest()
        before = (self.server_home / ".orca-offload/incoming" / transfer / "state.json").read_bytes()
        for repo, root, checksum in (("other-fixture", str(self.repo), digest),
                                     ("fixture", str(self.source), digest),
                                     ("fixture", str(self.repo), "0" * 64)):
            with self.subTest(repo=repo, root=root, checksum=checksum):
                result = self.command(sys.executable, str(self.server), "_receive", transfer,
                                      repo, root, checksum, payload=payload, success=False)
                self.assertIn(b"transfer id collision", result.stderr)
                self.assertEqual((self.server_home / ".orca-offload/incoming" / transfer / "state.json").read_bytes(), before)
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)
