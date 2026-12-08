"""Public release packaging and the actual POSIX installer, without network or Orca writes."""
import hashlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest

from scripts import package_release
from test_installer import package as native_package, REVISION

INSTALLER = package_release.ROOT / "install.sh"


class ReleaseInstall(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="offload release ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.assets = self.root / "assets"
        self.home = self.root / "home with spaces"
        self.home.mkdir()
        artifacts = self.root / "artifacts"
        for target in package_release.TARGETS:
            folder = artifacts / f"orca-offload-{target}"
            folder.mkdir(parents=True)
            native_package(folder, target)
        package_release.package(artifacts, self.assets, REVISION, "v0.2.0")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        curl = self.bin / "curl"
        curl.write_text("#!/usr/bin/env python3\nimport os, pathlib, shutil, sys\n"
                        "url = next(x for x in sys.argv if x.startswith('https://'))\n"
                        "out = sys.argv[sys.argv.index('-o')+1]\n"
                        "shutil.copyfile(pathlib.Path(os.environ['TEST_ASSETS']) / url.rsplit('/',1)[1], out)\n")
        curl.chmod(0o755)
        uname = self.bin / "uname"
        uname.write_text('#!/bin/sh\ncase "$1" in -s) echo "$TEST_OS";; -m) echo "$TEST_ARCH";; esac\n')
        uname.chmod(0o755)
        self.env = dict(os.environ, HOME=str(self.home), TEST_ASSETS=str(self.assets),
                        TEST_OS="Linux", TEST_ARCH="x86_64", PATH=str(self.bin)+os.pathsep+os.environ["PATH"])

    def run_install(self, success=True):
        result = subprocess.run(["sh", str(self.assets / "install.sh"), "--no-setup"],
                                env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result

    def assert_installed(self):
        binary = self.home / ".local/bin/orca-offload"
        self.assertEqual(subprocess.check_output([str(binary), "--revision"], text=True).strip(), REVISION)
        receiver = self.home / ".local/share/orca-offload/receiver"
        self.assertTrue(receiver.is_symlink())
        for name in package_release.RECEIVER_FILES:
            self.assertEqual((receiver / name).read_bytes(), (package_release.ROOT / "receiver" / name).read_bytes())

    def test_all_four_targets_install_and_repeat_without_compilers(self):
        for system, arch in [("Linux", "x86_64"), ("Linux", "aarch64"),
                             ("Darwin", "arm64"), ("Darwin", "x86_64")]:
            with self.subTest(system=system, arch=arch):
                self.env.update(TEST_OS=system, TEST_ARCH=arch)
                self.run_install()
                self.run_install()
                self.assert_installed()

    def test_publisher_pins_installer_and_lists_checksums(self):
        self.assertIn("offload_version=v0.2.0\n", (self.assets / "install.sh").read_text())
        checksums = (self.assets / "SHA256SUMS").read_text().splitlines()
        self.assertEqual(len(checksums), 6)
        for line in checksums:
            digest, name = line.split()
            self.assertEqual(hashlib.sha256((self.assets / name).read_bytes()).hexdigest(), digest)

    def test_corrupt_download_preserves_existing_install(self):
        self.run_install()
        binary = self.home / ".local/bin/orca-offload"
        before = binary.read_bytes()
        (self.assets / "orca-offload-Linux-X64.tar.gz").write_bytes(b"corrupt")
        self.run_install(success=False)
        self.assertEqual(binary.read_bytes(), before)

    def test_wrong_revision_never_installs(self):
        (self.assets / "REVISION").write_text("b"*40+"\n")
        self.assertIn("revision mismatch", self.run_install(success=False).stderr)
        self.assertFalse((self.home / ".local/bin/orca-offload").exists())

    def test_nonregular_archive_member_is_rejected_even_with_matching_checksum(self):
        archive = self.assets / "orca-offload-Linux-X64.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            names = ["LICENSE", "orca-offload"] + [f"receiver/{n}" for n in package_release.RECEIVER_FILES]
            for name in names:
                info = tarfile.TarInfo(name)
                if name == "orca-offload":
                    info.type = tarfile.SYMTYPE
                    info.linkname = "/bin/sh"
                    tar.addfile(info)
                else:
                    info.size = 1
                    tar.addfile(info, io.BytesIO(b"x"))
        (self.assets / "SHA256SUMS").write_text(hashlib.sha256(archive.read_bytes()).hexdigest()+"  "+archive.name+"\n")
        self.assertIn("non-regular", self.run_install(success=False).stderr)
        self.assertFalse((self.home / ".local/bin/orca-offload").exists())

    def test_two_distinct_fingerprints_on_one_line_stop_install(self):
        orca = self.bin / "fake-orca"
        orca.write_text("#!/bin/sh\necho 'ap1-fixtureA and ap1-fixtureB'\nexit 3\n")
        orca.chmod(0o755)
        result = subprocess.run(["sh", str(self.assets / "install.sh")],
                                env=dict(self.env, ORCA_CLI_COMMAND=str(orca)),
                                capture_output=True, text=True, timeout=15, start_new_session=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not load the receiver", result.stderr)
        self.assertNotIn("ap1-fixture", result.stdout + result.stderr)

    def test_setup_never_approves_receiver_without_person(self):
        orca = self.bin / "fake-orca"
        orca.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/orca-calls"\n'
                        'echo \'{"error":{"code":"approval_required","data":{"command":"orca plugin dev load receiver --approve ap1-example"}}}\'\nexit 3\n')
        orca.chmod(0o755)
        env = dict(self.env, ORCA_CLI_COMMAND=str(orca))
        result = subprocess.run(["sh", str(self.assets / "install.sh")], env=env,
                                capture_output=True, text=True, timeout=15, start_new_session=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("receiver is not enabled", result.stdout)
        self.assertNotIn("--approve", (self.home / "orca-calls").read_text())
        self.assert_installed()

    def test_extra_and_duplicate_regular_members_are_rejected(self):
        archive = self.assets / "orca-offload-Linux-X64.tar.gz"
        original = archive.read_bytes()
        for name in ("unexpected-fixture.txt", "LICENSE"):
            with self.subTest(name=name):
                with tarfile.open(fileobj=io.BytesIO(original), mode="r:gz") as source:
                    with tarfile.open(archive, "w:gz") as target:
                        for member in source:
                            target.addfile(member, source.extractfile(member))
                        extra = tarfile.TarInfo(name)
                        extra.size = 7
                        target.addfile(extra, io.BytesIO(b"fixture"))
                (self.assets / "SHA256SUMS").write_text(hashlib.sha256(archive.read_bytes()).hexdigest()+"  "+archive.name+"\n")
                self.assertIn("Unexpected release archive contents", self.run_install(success=False).stderr)
                self.assertFalse((self.home / ".local/bin/orca-offload").exists())
