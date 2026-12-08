"""Receiver archive validation must finish before creating an Orca workspace."""
import hashlib
import io
import json
import os
import sys
import unittest
import uuid
import zipfile

import test_offload


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires the native helper")
class NativeArchiveTests(unittest.TestCase):
    setUp = test_offload.OffloadTests.setUp
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    write_config = test_offload.OffloadTests.write_config

    def assert_preflight_rejects(self, names, expected_error, *, bad_checksum=False, extra_members=0):
        head = self.git(self.repo, "rev-parse", "HEAD").decode().strip()
        origin = self.git(self.repo, "remote", "get-url", "origin").decode().strip()
        manifest = {"head": head, "base": head, "origin": origin, "note": "Resume the test",
                    "untracked": []}
        compressed = io.BytesIO()
        with zipfile.ZipFile(compressed, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("staged.patch", b"")
            archive.writestr("unstaged.patch", b"")
            for i, name in enumerate(names):
                content = str(i).encode()
                checksum = "0" * 64 if bad_checksum else hashlib.sha256(content).hexdigest()
                manifest["untracked"].append({"name": name, "mode": 0o644, "sha256": checksum})
                archive.writestr(f"files/{i}", content)
            for i in range(extra_members):
                archive.writestr(f"unused-{i}.txt", b"surplus")
            archive.writestr("manifest.json", json.dumps(manifest))

        transfer = uuid.uuid4().hex
        payload = compressed.getvalue()
        reply = self.command(sys.executable, str(self.server), "_receive", transfer,
                             "fixture", str(self.repo), hashlib.sha256(payload).hexdigest(),
                             payload=payload, success=False)
        self.assertIn(expected_error, reply.stderr.decode())
        self.assertFalse((self.root / f"offload-{transfer[:16]}").exists())
        self.assertFalse((self.server_home / ".orca-offload" / "incoming" / transfer / "state.json").exists())
        self.assertFalse((self.root / "launches").exists())

    def test_disallows_empty_and_dot_path_segments(self):
        for name in ("notes//today.md", "notes/./today.md"):
            with self.subTest(name=name):
                self.assert_preflight_rejects([name], "invalid file path")

    def test_file_directory_collision_preflight(self):
        self.assert_preflight_rejects(["notes/today.md", "notes"], "file/directory collision")

    def test_duplicate_file_preflight(self):
        self.assert_preflight_rejects(["notes", "notes"], "duplicate untracked path")

    def test_file_checksum_preflight(self):
        self.assert_preflight_rejects(["notes"], "file checksum mismatch", bad_checksum=True)

    def test_surplus_member_preflight(self):
        self.assert_preflight_rejects([], "unexpected or missing ZIP members", extra_members=1)

    def test_archive_member_count_limit(self):
        self.assert_preflight_rejects([], "too many ZIP members", extra_members=4096)

    def test_noncanonical_manifest_paths_are_rejected(self):
        for name, error in (("../fixture", "invalid file path"), (".GIT/fixture", "invalid file path"),
                            ("notes//fixture", "invalid archive path"), ("notes/./fixture", "invalid archive path")):
            with self.subTest(name=name):
                self.assert_preflight_rejects([name], error)
