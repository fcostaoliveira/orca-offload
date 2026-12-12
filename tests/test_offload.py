import hashlib
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from zipfile import ZipFile
from fixture_lifecycle import cleanup_fixture

SCRIPT = Path(__file__).resolve().parents[1] / "offload.py"
FAKE_ORCA = Path(__file__).with_name("fake_orca.py")


def setUpModule():
    if not os.environ.get("OFFLOAD_TEST_BINARY"):
        print(
            "Running the legacy Python suite. To enable the native helper tests, run "
            "cargo build --locked --release && OFFLOAD_TEST_BINARY=$PWD/target/release/orca-offload "
            "python3 -m unittest discover -s tests",
            file=sys.stderr,
        )


class OffloadTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="offload fixture ")).resolve()
        self.addCleanup(cleanup_fixture, self.root)
        self.client_home = self.root / "client-home"
        self.server_home = self.root / "server-home"
        self.client_home.mkdir()
        self.server_home.mkdir()
        self.orca = self.root / "orca"
        shutil.copyfile(FAKE_ORCA, self.orca)
        self.orca.chmod(0o700)
        self.env = dict(os.environ, HOME=str(self.client_home), ORCA_BIN=str(self.orca),
                        OFFLOAD_FIXTURE=str(self.root), GIT_CONFIG_NOSYSTEM="1",
                        GIT_CONFIG_GLOBAL=os.devnull)
        # Authentication is exercised at the subprocess boundary without using
        # the developer's credentials or requiring real agent installations.
        self.env["PATH"] = str(self.root) + os.pathsep + self.env["PATH"]
        for agent in ("codex", "claude", "vibe"):
            executable = self.root / agent
            executable.write_text("#!/bin/sh\nexit 0\n")
            executable.chmod(0o700)
        self.server = self.root / "server entry.py"
        binary = os.environ.get("OFFLOAD_TEST_BINARY")
        if binary:
            (self.root / "native-helper").touch()
        self.program = [str(Path(binary).resolve())] if binary else [sys.executable, str(SCRIPT)]
        self.server.write_text(
            "#!/usr/bin/env python3\nimport os, runpy, sys\n"
            f"os.environ.update(HOME={str(self.server_home)!r}, "
            f"ORCA_BIN={str(self.orca)!r}, OFFLOAD_FIXTURE={str(self.root)!r}, "
            f"PATH={self.env['PATH']!r}, "
            f"GIT_CONFIG_GLOBAL={os.devnull!r}, GIT_CONFIG_NOSYSTEM='1')\n"
            + (f"os.execv({self.program[0]!r}, [{self.program[0]!r}] + sys.argv[1:])\n" if binary
               else f"runpy.run_path({str(SCRIPT)!r}, run_name='__main__')\n")
        )

        self.server.chmod(0o700)
        self.source = self.root / "source"
        self.repo = self.root / "registered repository"
        self.git(self.root, "init", str(self.source))
        self.git(self.source, "config", "user.name", "Test fixture")
        self.git(self.source, "config", "user.email", "fixture@example.test")
        self.git(self.source, "config", "core.filemode", "true")
        (self.source / "story").write_text("base\n")
        (self.source / "binary").write_bytes(bytes(range(256)))
        (self.source / ".gitignore").write_text("ignored-secret\n")
        self.git(self.source, "add", ".")
        self.git(self.source, "commit", "-m", "Base")
        self.git(self.root, "clone", str(self.source), str(self.repo))
        self.git(self.source, "remote", "add", "origin", str(self.source))
        (self.source / "local commit").write_text("local commit")
        self.git(self.source, "add", "local commit")
        self.git(self.source, "commit", "-m", "Local commit")
        (self.source / "story").write_text("staged\n")
        self.git(self.source, "add", "story")
        (self.source / "story").write_text("unstaged\n")
        (self.source / "binary").write_bytes(bytes(reversed(range(256))))
        (self.source / "selected file").write_text("transfer me")
        (self.source / "selected file").chmod(0o700)
        (self.source / "excluded file").write_text("keep local")
        (self.source / "ignored-secret").write_text("keep local")
        (self.root / "orca.json").write_text(json.dumps({"repos": {"id:fixture": str(self.repo)}}))
        self.config = self.root / "config.json"
        self.item = {"source": str(self.source), "terminal": "test-terminal",
                     "remote_repo_id": "fixture", "remote_repo_path": str(self.repo),
                     "include_untracked": ["selected file"]}
        self.write_config(self.item)

    def command(self, *args, payload=None, success=True):
        result = subprocess.run(args, env=self.env, input=payload, capture_output=True, timeout=25)
        if success:
            self.assertEqual(result.returncode, 0, result.stderr.decode())
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout.decode())
        return result

    def git(self, root, *args):
        return self.command("git", "-C", str(root), *args).stdout

    def cli(self, *args, **kwargs):
        return self.command(*self.program, *map(str, args), **kwargs)

    def write_config(self, *items):
        self.config.write_text(json.dumps({
            "ssh_host": os.environ.get("OFFLOAD_CI_SSH_HOST", "local-test"),
            "remote_script": str(self.server),
            "workspaces": items,
        }))

    def start(self):
        batch_id = self.cli("start", self.config).stdout.decode().split()[-1]
        return self.client_home / ".orca-offload" / "batches" / batch_id

    def wait(self, batch, condition):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            records = {path.parent.name: json.loads(path.read_text())
                       for path in batch.glob("*/state.json")}
            if condition(records.values()):
                return records
            # Existing synthetic transfer tests explicitly approve their harmless
            # fixture checkpoints. Boundary tests turn this adapter off so they
            # can exercise missing approval, refusal and changed content.
            if os.environ.get("OFFLOAD_TEST_BINARY") and getattr(self, "approve_fixture_checkpoints", True):
                pending = [row for transfer, row in records.items()
                           if row["phase"] == "awaiting-review" and not row.get("error")
                           and not (batch / transfer / "review-approved.json").exists()]
                if pending:
                    with (batch / "worker.lock").open("a") as lock:
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            time.sleep(0.05)
                            continue
                    result = self.cli("review", batch.name, payload=b"yes\n" * len(pending))
                    self.assertIn(b"Approved checkpoints queued", result.stdout)
            time.sleep(0.05)
        self.fail(f"Batch timed out: {records}\n{(batch / 'worker.log').read_text()}")

    def test_preview_reports_bytes_and_excluded_paths_without_closing_agent(self):
        preview = self.cli("preview", self.config).stdout.decode()
        self.assertRegex(preview, r"Batch: [\d,]+ bytes at")
        self.assertIn("excluded file", preview)
        self.assertNotIn("ignored-secret", preview)
        self.assertFalse((self.root / "closed").exists())
        self.assertFalse((self.root / "launches").exists())

    def test_restore_and_replay_successful_upload(self):
        batch = self.start()
        records = self.wait(batch, lambda rows: any(row["phase"] == "launched" for row in rows))
        transfer, record = next(iter(records.items()))
        restored = Path(record["path"])
        self.assertEqual((restored / "story").read_text(), "unstaged\n")
        self.assertEqual(self.git(restored, "show", ":story"), b"staged\n")
        self.assertEqual((restored / "binary").read_bytes(), (self.source / "binary").read_bytes())
        self.assertEqual(self.git(restored, "rev-parse", "HEAD"),
                         self.git(self.source, "rev-parse", "HEAD"))
        self.assertEqual((restored / "selected file").stat().st_mode & 0o777, 0o700)
        self.assertFalse((restored / "excluded file").exists())
        self.assertFalse((restored / "ignored-secret").exists())

        payload = (batch / transfer / "snapshot.zip").read_bytes()
        reply = self.command(sys.executable, str(self.server), "_receive", transfer,
                             "fixture", str(self.repo), hashlib.sha256(payload).hexdigest(),
                             payload=payload)
        self.assertEqual(json.loads(reply.stdout)["phase"], "launched")
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)
        with ZipFile(batch / transfer / "snapshot.zip") as snapshot:
            bundle = snapshot.read("commits.bundle")
        base = self.git(self.repo, "rev-parse", "HEAD").strip()
        self.assertIn(b"-" + base + b" ", bundle.split(b"\n\n", 1)[0])

    def test_partial_batch_retries_only_failed_item(self):
        second = self.root / "second source"
        self.git(self.root, "clone", str(self.source), str(second))
        unavailable = self.root / "unavailable repository path"
        self.write_config(self.item, dict(self.item, source=str(second),
                                          remote_repo_path=str(unavailable), include_untracked=[]))
        batch = self.start()
        self.wait(batch, lambda rows: any(row.get("error") for row in rows)
                  and any(row["phase"] == "launched" for row in rows))
        unavailable.symlink_to(self.repo, target_is_directory=True)
        self.cli("retry", batch.name)
        self.wait(batch, lambda rows: sum(row["phase"] == "launched" for row in rows) == 2)
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 2)

    def test_ambiguous_agent_launch_cannot_launch_twice(self):
        (self.root / "lose-launch-reply").touch()
        batch = self.start()
        self.wait(batch, lambda rows: any("lost launch reply" in row.get("error", "") for row in rows))
        self.cli("retry", batch.name)
        self.wait(batch, lambda rows: any("launching result is unknown" in row.get("error", "")
                                          for row in rows))
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)

    def test_corrupted_payload_is_rejected_before_worktree_creation(self):
        reply = self.command(sys.executable, str(self.server), "_receive", "a" * 32,
                             "fixture", str(self.repo), hashlib.sha256(b"expected").hexdigest(),
                             payload=b"truncated", success=False)
        self.assertIn(b"Incomplete or mismatched upload", reply.stderr)
        self.assertFalse(list(self.root.glob("offload-*")))
        self.assertFalse((self.root / "launches").exists())

    def test_bad_untracked_selection_fails_preview(self):
        self.write_config(dict(self.item, include_untracked=["ignored-secret"]))
        reply = self.cli("preview", self.config, success=False)
        self.assertIn(b"absent or ignored", reply.stderr)
        self.assertFalse((self.root / "closed").exists())


if __name__ == "__main__":
    unittest.main()
