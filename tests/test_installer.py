import hashlib
import io
import json
import os
import shlex
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from scripts import install_helpers as installer


REVISION = "a" * 40
BINARY = f'#!/bin/sh\n[ "$1" = --revision ] && echo "{REVISION}"\n'.encode()


def package(folder, target, payload=BINARY, name="orca-offload"):
    archive = folder / installer.ARCHIVE
    with tarfile.open(archive, "w:gz") as output:
        member = tarfile.TarInfo(name)
        member.size = len(payload)
        output.addfile(member, io.BytesIO(payload))
    manifest = {"revision": REVISION, "target": target, "archive_sha256": installer.digest(archive),
                "binary_sha256": hashlib.sha256(payload).hexdigest()}
    (folder / "manifest.json").write_text(json.dumps(manifest))
    return manifest


class InstallerTests(unittest.TestCase):
    def test_supported_architectures_and_unsupported_os(self):
        for system, machine, expected in [("Darwin", "x86_64", "macOS-X64"),
                                          ("Darwin", "arm64", "macOS-ARM64"),
                                          ("Linux", "x86_64", "Linux-X64"),
                                          ("Linux", "aarch64", "Linux-ARM64")]:
            self.assertEqual(installer.platform_id(system, machine), expected)
        with self.assertRaises(ValueError):
            installer.platform_id("Linux", "mips")

    def test_invalid_ssh_destination_never_invokes_subprocess(self):
        with patch.object(installer, "run") as run:
            for host in ["-V", "host;id", "user@host\nfoo", ""]:
                with self.assertRaises(ValueError):
                    installer.install(host)
            run.assert_not_called()

    def test_explicit_revision_selects_successful_push_including_feature_branch(self):
        with patch.object(installer, "run") as run:
            run.return_value.stdout = json.dumps([{"databaseId": 15, "headSha": REVISION}])
            self.assertEqual(installer.select_run(REVISION), ("15", REVISION))
            args = run.call_args.args[0]
            for flag, value in [("--repo", installer.REPO), ("--workflow", "rust.yml"),
                                ("--event", "push"), ("--status", "success"),
                                ("--commit", REVISION)]:
                self.assertEqual(args[args.index(flag) + 1], value)
            self.assertNotIn("--branch", args)
            with self.assertRaises(ValueError):
                installer.select_run("b" * 40)
            self.assertEqual(installer.select_run(None), ("15", REVISION))
            default_args = run.call_args.args[0]
            self.assertEqual(default_args[default_args.index("--branch") + 1], "main")

    def test_gh_diagnostics(self):
        for error, hint in [(FileNotFoundError("gh"), "Install GitHub CLI"),
                            (subprocess.CalledProcessError(4, ["gh"]), "gh auth login")]:
            with patch.object(installer, "run", side_effect=error), self.assertRaisesRegex(ValueError, hint):
                installer.select_run(None)
        with patch.object(installer, "run") as run:
            run.return_value.stdout = "[]"
            with self.assertRaisesRegex(ValueError, "Wait for a successful Rust push"):
                installer.select_run(REVISION)

    def test_rejects_corrupt_or_mismatched_artifacts(self):
        for key, value in [("revision", "b" * 40), ("target", "Linux-ARM64"),
                           ("archive_sha256", "0" * 64), ("binary_sha256", "0" * 64)]:
            with self.subTest(key=key), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                manifest = package(folder, "Linux-X64")
                manifest[key] = value
                (folder / "manifest.json").write_text(json.dumps(manifest))
                with self.assertRaises(ValueError):
                    installer.unpack(folder, REVISION, "Linux-X64")

    def test_archive_member_must_be_expected_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            package(folder, "Linux-X64", name="../escape")
            with self.assertRaises(ValueError):
                installer.unpack(folder, REVISION, "Linux-X64")

    def exercise_install(self, root, remote_arch="aarch64", failure=None):
        local_home, remote_home = root / "source home", root / "server home"
        for home in [local_home, remote_home]:
            bin_dir = home / ".local/bin"
            bin_dir.mkdir(parents=True)
            (bin_dir / "orca-offload").write_text("previous helper")
        downloaded = []

        def fake_run(args, **kwargs):
            if args[:3] == ["gh", "run", "list"]:
                return subprocess.CompletedProcess(args, 0, json.dumps([{"headSha": REVISION, "databaseId": 71}]))
            if args[:3] == ["gh", "run", "download"]:
                self.assertEqual(args[3], "71")
                target = args[args.index("--name") + 1].removeprefix("orca-offload-")
                downloaded.append(target)
                payload = BINARY
                if ((failure == "local_revision" and target == "Linux-X64") or
                        (failure == "remote_revision" and target == "Linux-ARM64")):
                    payload = BINARY.replace(REVISION.encode(), b"9" * 40)
                package(Path(args[-1]), target, payload)
                return subprocess.CompletedProcess(args, 0)
            if args[0] != "ssh":
                return subprocess.run(args, check=True, **kwargs)
            self.assertIn("StrictHostKeyChecking=yes", args)
            self.assertIn("BatchMode=yes", args)
            self.assertIn("ForwardAgent=no", args)
            for option in ("ControlMaster=no", "ControlPath=none", "UpdateHostKeys=no",
                           "ClearAllForwardings=yes", "ForwardX11=no", "PermitLocalCommand=no", "-T"):
                self.assertIn(option, args)
            if args[-1] == "uname -s && uname -m":
                return subprocess.CompletedProcess(args, 0, f"Linux\n{remote_arch}\n")
            if failure == "checksum":
                kwargs.pop("stdin")
                kwargs["input"] = b"corrupt transport"
            return subprocess.run(["sh", "-c", args[-1]], check=True,
                                  env={**os.environ, "HOME": str(remote_home)}, **kwargs)

        with patch.object(installer, "run", side_effect=fake_run), patch.object(
                installer.platform, "system", return_value="Linux"), patch.object(
                installer.platform, "machine", return_value="x86_64"), patch.object(
                Path, "home", return_value=local_home):
            if failure:
                exception = ValueError if failure == "local_revision" else subprocess.CalledProcessError
                with self.assertRaises(exception):
                    installer.install("server", REVISION)
            else:
                installer.install("server", REVISION)
        for home in [local_home, remote_home]:
            binary = home / ".local/bin/orca-offload"
            self.assertEqual(binary.read_bytes(), b"previous helper" if failure else BINARY)
            if not failure:
                self.assertTrue(os.access(binary, os.X_OK))
            self.assertEqual(list(binary.parent.iterdir()), [binary])
        return downloaded

    def test_one_revision_on_mixed_architectures(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.exercise_install(Path(tmp)), ["Linux-X64", "Linux-ARM64"])

    def test_identical_platform_reuses_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.exercise_install(Path(tmp), remote_arch="x86_64"), ["Linux-X64"])

    def test_remote_checksum_failure_preserves_installed_helpers(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_install(Path(tmp), failure="checksum")

    def test_wrong_embedded_revision_preserves_installed_helpers(self):
        for side in ["local_revision", "remote_revision"]:
            with self.subTest(side=side), tempfile.TemporaryDirectory() as tmp:
                self.exercise_install(Path(tmp), failure=side)

    @unittest.skipUnless(os.environ.get("OFFLOAD_CI_SSH_HOST"), "requires a loopback SSH fixture")
    def test_remote_installer_over_openssh(self):
        host = os.environ["OFFLOAD_CI_SSH_HOST"]
        checksum = hashlib.sha256(BINARY).hexdigest()
        # This HOME exists on both ends of the loopback connection and is unique to the test.
        with tempfile.TemporaryDirectory(prefix="offload install ") as home:
            command = installer.REMOTE_INSTALL.replace("EXPECTED_SHA", checksum).replace("EXPECTED_REVISION", REVISION)
            ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                   "--", host, f"env HOME={shlex.quote(home)} sh -c {shlex.quote(command)}"]
            subprocess.run(ssh, input=BINARY, check=True, timeout=15)
            installed = Path(home, ".local/bin/orca-offload")
            self.assertEqual(installed.read_bytes(), BINARY)
            failure = subprocess.run(ssh, input=b"damaged binary", capture_output=True, timeout=15)
            self.assertNotEqual(failure.returncode, 0)
            self.assertIn(b"SHA-256 mismatch", failure.stderr)
            self.assertEqual(installed.read_bytes(), BINARY)
