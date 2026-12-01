"""Exercise the native Create test workspace action at the Orca CLI boundary."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


FAKE_ORCA = '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
root = Path(os.environ["REHEARSAL_FIXTURE"])
args = sys.argv[1:]
with (root / "calls").open("a") as log:
    print(json.dumps(args), file=log)
settings = json.loads((root / "settings").read_text())
cmd = args[:2]
assert args[-1] == "--json"
path = str(root / "worktree")
worktree = {"id": "workspace-123", "path": path}
if cmd == ["worktree", "create"]:
    if settings.get("lost_reply"):
        sys.exit("lost reply")
    result = {"worktree": worktree}
elif cmd == ["worktree", "show"]:
    assert args[args.index("--worktree") + 1] == "id:workspace-123"
    result = {"worktree": worktree}
elif cmd == ["terminal", "list"]:
    assert args[args.index("--worktree") + 1] == "path:" + path
    terminals = [{"handle": "t1", "worktreePath": path,
                  "agentIdentity": settings.get("agent", "codex"), "executionHostId": settings.get("host", "local")}]
    if settings.get("starting") or (settings.get("delayed") and not (root / "started").exists()):
        (root / "started").touch()
        terminals = []
    result = {"hostScope": {"hostIds": ["local"], "omittedHostIds": []},
              "terminals": terminals, "truncated": False, "totalCount": len(terminals)}
elif cmd == ["terminal", "read"]:
    assert args[args.index("--terminal") + 1] == "t1" and "--screen" in args
    result = {"terminal": {"handle": "t1", "status": "running",
              "source": settings.get("screen", "screen"), "tail": settings["lines"]}}
else:
    sys.exit("Unexpected command: " + str(args))
print(json.dumps({"ok": True, "result": result}))
'''


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires the native helper")
class RehearsalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        orca = self.root / "orca"
        orca.write_text(FAKE_ORCA)
        orca.chmod(0o755)
        self.env = dict(os.environ, HOME=temp.name, ORCA_BIN=str(orca), REHEARSAL_FIXTURE=temp.name)

    def command(self, *args, check=True, **settings):
        (self.root / "settings").write_text(json.dumps(settings))
        return subprocess.run([os.environ["OFFLOAD_TEST_BINARY"], "create-test-workspace", *args],
                              env=self.env, capture_output=True, text=True, check=check)

    def calls(self):
        return [json.loads(line) for line in (self.root / "calls").read_text().splitlines()]

    def test_create_surfaces_trust_then_inspects_same_workspace(self):
        output = json.loads(self.command("fixture", delayed=True, lines=["Do you trust the contents", "of this folder?"]).stdout)
        self.assertEqual(output["status"], "trust_prompt")
        self.assertEqual(output["terminal"], "t1")
        self.assertIn("Orca Mobile", output["next_step"])
        create = self.calls()[0]
        for flag, value in [("--repo", "id:fixture"), ("--agent", "codex"), ("--setup", "skip"), ("--surface", "terminal")]:
            self.assertEqual(create[create.index(flag) + 1], value)
        self.assertRegex(create[create.index("--name") + 1], r"^offload-test-[a-f0-9]{12}$")
        output = json.loads(self.command("--inspect", output["worktree_id"], lines=["Codex ready"]).stdout)
        self.assertEqual(output["status"], "no_trust_prompt_detected")
        self.assertEqual(sum(c[:2] == ["worktree", "create"] for c in self.calls()), 1)
        self.assertFalse(any(c[:2] == ["terminal", "send"] for c in self.calls()))

    def test_claude_rehearsal_and_hook_review(self):
        output = json.loads(self.command("fixture", "--agent", "claude", agent="claude",
                                         lines=["Hooks need review", "Trust all and continue"]).stdout)
        self.assertEqual(output["agent"], "claude")
        self.assertEqual(output["status"], "trust_prompt")
        create = self.calls()[0]
        self.assertEqual(create[create.index("--agent") + 1], "claude")

    def test_inspect_requires_current_screen(self):
        for options in [dict(starting=True), dict(host="other"), dict(screen="screen-unavailable")]:
            with self.subTest(options=options):
                output = json.loads(self.command("--inspect", "workspace-123", lines=["Trust this folder?"], **options).stdout)
                self.assertEqual(output["status"], "starting" if options.get("starting") else "inspect_terminal")
                self.assertTrue(output["detail"])

    def test_lost_reply_identifies_workspace_without_creating_again(self):
        result = self.command(check=False, lost_reply=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("offload-test-", result.stderr)
        self.assertIn("--inspect", result.stderr)
        self.assertEqual(len(self.calls()), 1)
