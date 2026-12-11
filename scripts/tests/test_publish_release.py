"""The release publisher against a recording stand-in for gh; no network."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "publish_release.sh"
GH = r"""#!/usr/bin/env python3
import json, os, pathlib, shutil, sys
root = pathlib.Path(os.environ["FIXTURE"])
state_file = root / "state.json"
state = json.loads(state_file.read_text())
args = sys.argv[1:]
with (root / "calls").open("a") as calls:
    calls.write(json.dumps(args) + "\n")
command = args[1]
if command in state.get("fail", []):
    state["fail"].remove(command)
    state_file.write_text(json.dumps(state))
    sys.exit(f"fixture {command} failure")
if command == "view":
    if state.get("outage"):
        sys.exit("HTTP 502: fixture outage")
    if "draft" not in state:
        sys.exit("release not found")
    print("true" if state["draft"] else "false")
elif command == "create":
    if "draft" in state:
        sys.exit("a release with the same tag name already exists")
    assert "--draft" in args and "--verify-tag" in args
    state.update(draft=True, assets=sorted(pathlib.Path(a).name for a in args[3:args.index("--draft")]))
elif command == "upload":
    assert state["draft"] and "--clobber" in args
    state["assets"] = sorted(set(state.get("assets", [])) | {pathlib.Path(a).name for a in args[3:-1]})
elif command == "edit":
    assert args[3:] == ["--draft=false", "--latest"]
    state["draft"] = False
elif command == "download":
    target = pathlib.Path(args[args.index("--dir") + 1])
    target.mkdir(parents=True)
    (target / "SHA256SUMS").write_text(state["sums"])
state_file.write_text(json.dumps(state))
"""


class PublishRelease(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="publish release ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.release = self.root / "release dir"
        self.release.mkdir()
        for name in ("SHA256SUMS", "install.sh", "orca-offload-Linux-X64.tar.gz"):
            (self.release / name).write_text(f"fixture {name}\n")
        (self.root / "bin").mkdir()
        gh = self.root / "bin/gh"
        gh.write_text(GH)
        gh.chmod(0o755)
        self.state({})

    def state(self, value=None):
        path = self.root / "state.json"
        if value is not None:
            path.write_text(json.dumps(value))
        return json.loads(path.read_text())

    def publish(self, success=True):
        env = dict(os.environ, FIXTURE=str(self.root),
                   PATH=str(self.root / "bin") + os.pathsep + os.environ["PATH"])
        result = subprocess.run(["sh", str(SCRIPT), "v9.9.9", str(self.release)], env=env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result

    def commands(self):
        calls = self.root / "calls"
        seen = [json.loads(line)[1] for line in calls.read_text().splitlines()]
        calls.unlink()
        return seen

    def test_first_run_creates_a_draft_then_publishes(self):
        self.publish()
        self.assertEqual(self.commands(), ["view", "create", "edit"])
        self.assertEqual(self.state()["draft"], False)
        self.assertEqual(self.state()["assets"], sorted(p.name for p in self.release.iterdir()))

    def test_rerun_after_each_interrupted_step_finishes_the_same_release(self):
        for failing, rerun in (("create", ["view", "create", "edit"]),
                               ("edit", ["view", "upload", "edit"])):
            with self.subTest(failing=failing):
                self.state({"fail": [failing]})
                self.assertIn(f"fixture {failing} failure", self.publish(success=False).stderr)
                self.commands()
                self.publish()
                self.assertEqual(self.commands(), rerun)
                self.assertEqual(self.state()["draft"], False)
                self.assertEqual(self.state()["assets"], sorted(p.name for p in self.release.iterdir()))

    def test_rerun_after_publication_changes_nothing(self):
        self.state({"draft": False, "sums": (self.release / "SHA256SUMS").read_text()})
        self.assertIn("nothing to do", self.publish().stdout)
        self.assertEqual(self.commands(), ["view", "download"])

    def test_public_assets_are_never_replaced(self):
        self.state({"draft": False, "sums": "another build\n"})
        self.assertIn("never replaced", self.publish(success=False).stderr)
        self.assertEqual(self.commands(), ["view", "download"])

    def test_an_api_failure_is_not_treated_as_a_missing_release(self):
        self.state({"outage": True})
        self.assertIn("fixture outage", self.publish(success=False).stderr)
        self.assertEqual(self.commands(), ["view"])

    def test_empty_release_directory_is_refused(self):
        (self.release / "SHA256SUMS").unlink()
        self.assertIn("no SHA256SUMS", self.publish(success=False).stderr)
        self.assertFalse((self.root / "calls").exists())
