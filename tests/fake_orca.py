#!/usr/bin/env python3
"""Test double for the Orca process boundary. Git and the filesystem are real."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

arguments = sys.argv[1:]
command = tuple(arguments[:2])
fixture = Path(os.environ["OFFLOAD_FIXTURE"])
settings = json.loads((fixture / "orca.json").read_text())


def option(flag):
    return arguments[arguments.index(flag) + 1]


def append(name, value):
    with (fixture / name).open("a") as output:
        print(value, file=output)


def main():
    active = fixture / "selected-worktree"
    if command == ("repo", "show"):
        selector = option("--repo")
        return {"repo": {"id": selector.split(":", 1)[1], "path": settings["repos"][selector]}}
    if command == ("terminal", "list"):
        if "--worktree" in arguments:
            workspaces = [option("--worktree").split(":", 1)[1]]
            active.write_text(workspaces[0])
        else:
            workspaces = settings["worktrees"]
        rows = []
        for workspace in workspaces:
            closed = fixture / ("closed-" + hashlib.sha256(workspace.encode()).hexdigest())
            terminal = {"handle": "test-terminal", "executionHostId": "local",
                        "worktreePath": workspace, "agentIdentity": settings.get("agentIdentity", "codex"),
                        "connected": True, "writable": True, "orphaned": False,
                        "verdict": settings.get("verdict", "live")}
            if settings.get("omitVerdict"):
                del terminal["verdict"]
            terminal.update(settings.get("terminalOverrides", {}))
            idle = workspace in settings.get("idleWorktrees", [])
            if not closed.exists() and not idle:
                rows.append(terminal)
            if settings.get("extraShell"):
                rows.append(dict(terminal, handle="shell", agentIdentity=None))
        return {"terminals": rows, "totalCount": len(rows), "truncated": False,
                "hostScope": {"hostIds": ["local"], "omittedHostIds": []}}
    if command == ("terminal", "wait"):
        return {"wait": {"handle": option("--terminal"), "condition": "tui-idle",
                         "satisfied": settings.get("waitSatisfied", True),
                         "status": "running", "exitCode": None}}
    if command in (("terminal", "send"), ("orchestration", "send")):
        append("sent", option("--terminal") if command[0] == "terminal" else option("--to"))
        body = option("--text") if command[0] == "terminal" else Path(option("--body-file")).read_text()
        note_path = re.search(r"absolute path: (.+?handoff.md)", body)[1]
        Path(note_path).write_text("Continue the fixture task and verify the binary changes.")
        return {}
    if command == ("terminal", "close"):
        append("closed", option("--terminal"))
        (fixture / ("closed-" + hashlib.sha256(active.read_bytes()).hexdigest())).touch()
        return {"close": {"handle": option("--terminal"), "ptyKilled": True}}
    if command == ("worktree", "create"):
        name = option("--name")
        repo = settings["repos"][option("--repo")]
        subprocess.run(["git", "-C", repo, "worktree", "add", "-b", name,
                        str(fixture / name)], check=True, stdout=sys.stderr)
        return {"worktree": {"path": str(fixture / name), "id": "fixture::" + str(fixture / name)}}
    if command == ("worktree", "show"):
        selector = option("--worktree")
        workspace = (Path(selector.removeprefix("id:fixture::")) if selector.startswith("id:fixture::")
                     else fixture / selector.split(":", 1)[1])
        return {"worktree": {"path": str(workspace), "id": "fixture::" + str(workspace)}}
    if command == ("agent", "launch"):
        assert option("--agent") == settings.get("agentIdentity", "codex")
        append("launched-agents", option("--agent"))
        assert "verify the binary changes" in option("--prompt")
        append("launches", option("--worktree"))
        append("prompts", json.dumps(option("--prompt")))
        if (fixture / "lose-launch-reply").exists():
            sys.exit("Simulated lost launch reply")
        return {"worktreeId": settings.get("receiptWorkspace", "fixture::" + option("--worktree").split(":", 1)[1]), "outcome": {"kind": "terminal", "handle": "term:ci"},
                "prompt": {"delivery": "submit", "outcome": settings.get("promptOutcome", "handed-to-terminal")}}
    sys.exit(f"Unexpected simulated Orca command: {arguments}")


if __name__ == "__main__":
    print(json.dumps({"id": "fixture-request", "ok": True, "result": main(),
                      "_meta": {"runtimeId": "fixture-runtime"}}))
