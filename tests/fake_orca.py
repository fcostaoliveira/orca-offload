#!/usr/bin/env python3
"""Test double for the Orca process boundary. Git and the filesystem are real."""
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
    if command == ("terminal", "list"):
        terminal = {"handle": "test-terminal", "executionHostId": "local"}
        return {"terminals": [terminal], "hostScope": {"hostIds": ["local"]}}
    if command == ("terminal", "wait"):
        return {"idle": True}
    if command == ("terminal", "send"):
        note_path = re.search(r"absolute path: (.+?handoff.md)", option("--text"))[1]
        Path(note_path).write_text("Continue the fixture task and verify the binary changes.")
        return {}
    if command == ("terminal", "close"):
        append("closed", option("--terminal"))
        return {}
    if command == ("worktree", "create"):
        name = option("--name")
        repo = settings["repos"][option("--repo")]
        subprocess.run(["git", "-C", repo, "worktree", "add", "-b", name,
                        str(fixture / name)], check=True, stdout=sys.stderr)
        return {"worktree": {"path": str(fixture / name)}}
    if command == ("worktree", "show"):
        return {"worktree": {"path": str(fixture / option("--worktree").split(":", 1)[1])}}
    if command == ("agent", "launch"):
        assert option("--agent") == "codex"
        assert "verify the binary changes" in option("--prompt")
        append("launches", option("--worktree"))
        if (fixture / "lose-launch-reply").exists():
            sys.exit("Simulated lost launch reply")
        return {"outcome": {"kind": "terminal"}}
    sys.exit(f"Unexpected simulated Orca command: {arguments}")


if __name__ == "__main__":
    print(json.dumps(main()))
