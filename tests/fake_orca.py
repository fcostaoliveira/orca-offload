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


def fail(message, data=None, status=1):
    """Orca's failure envelope. Status 0 models a CLI that reports ok:false."""
    print(json.dumps({"id": "fixture-request", "ok": False,
                      "error": {"code": "fixture_error", "message": message, "data": data or {}}}))
    sys.exit(status)


def count(name):
    append(name, "x")
    return len((fixture / name).read_text().splitlines())


def main():
    active = fixture / "selected-worktree"
    unsuccessful = settings.get("unsuccessful")
    if unsuccessful and list(command) == unsuccessful["command"]:
        fail(unsuccessful["message"], status=0)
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
                        "ptyId": "fixture-pty", "incarnationId": "fixture-incarnation",
                        "worktreePath": workspace, "agentIdentity": settings.get("agentIdentity", "codex"),
                        "connected": True, "writable": True, "orphaned": False,
                        "verdict": settings.get("verdict", "live")}
            if settings.get("omitVerdict"):
                del terminal["verdict"]
            terminal.update(settings.get("terminalOverrides", {}))
            if (fixture / "waited").exists():
                terminal.update(settings.get("terminalAfterWait", {}))
            if (fixture / "sent").exists():
                terminal.update(settings.get("terminalAfterCheckpoint", {}))
            idle = workspace in settings.get("idleWorktrees", [])
            if not closed.exists() and not idle:
                rows.append(terminal)
            elif closed.exists() and settings.get("respawnAfterClose"):
                # Orca restored the pane: same handle, a different process.
                rows.append(dict(terminal, ptyId="respawn-pty", incarnationId="respawn-incarnation"))
            if settings.get("extraShell"):
                rows.append(dict(terminal, handle="shell", agentIdentity=None))
        inventory = {"terminals": rows, "totalCount": len(rows), "truncated": False,
                     "hostScope": {"hostIds": ["local"], "omittedHostIds": []}}
        inventory.update(settings.get("inventoryOverrides", {}))
        return inventory
    if command == ("terminal", "wait"):
        (fixture / "waited").touch()
        number = count("waits")
        change = settings.get("mutateOnWait")
        if change and number == change["n"]:
            Path(change["path"]).write_text(change["text"])
        busy = number >= settings.get("busyFromWait", float("inf"))
        return {"wait": {"handle": option("--terminal"), "condition": "tui-idle",
                         "satisfied": settings.get("waitSatisfied", True) and not busy,
                         "blockedReason": "working" if busy else settings.get("blockedReason"),
                         "status": "running", "exitCode": None}}
    if command == ("terminal", "send"):
        # Checkpoint requests are submitted as the user's prompt, never mailed:
        # agents refuse instructions that arrive only in a tool result.
        assert "--enter" in arguments
        # The native helper must request proof of a started turn on every
        # checkpoint prompt. The historical offload.py reference predates that
        # Orca contract and is exercised only against this fixture.
        if (fixture / "native-helper").exists():
            assert int(option("--wait-submit")) > 0
        else:
            assert "--wait-submit" not in arguments
        body = option("--text")
        note_path = re.search(r"absolute path: (.+?handoff.md)", body)[1]
        started = {"requestId": "fixture-prompt", "provider": "fixture", "observation": "turn_started",
                   "stages": ["input_accepted", "submitted", "turn_started"]}
        if "--retry-request" in arguments:
            # A reissued request replays the earlier result; nothing is typed again.
            append("send-retries", option("--retry-request"))
            assert option("--retry-request") == "fixture-retry-1" and settings.get("ambiguousSend")
            return {"send": {"handle": option("--terminal"), "accepted": True, "prompt": started}}
        append("sent", option("--terminal"))
        if settings.get("loseCheckpointReply"):
            sys.exit("Fixture checkpoint acknowledgement lost")
        if settings.get("rejectCheckpointPrompt"):
            return {"send": {"handle": option("--terminal"), "accepted": False}}
        note = Path(note_path)
        if settings.get("noTurnStart"):
            # The text is in the prompt box; no turn was observed.
            return {"send": {"handle": option("--terminal"), "accepted": True,
                             "prompt": dict(started, stages=["input_accepted"], observation="timeout")}}
        if settings.get("skipNote"):
            return {"send": {"handle": option("--terminal"), "accepted": True, "prompt": started}}
        if settings.get("checkpointNoteHex"):
            note.write_bytes(bytes.fromhex(settings["checkpointNoteHex"]))
            return {"send": {"handle": option("--terminal"), "accepted": True, "prompt": started}}
        if settings.get("checkpointNoteKind") == "symlink":
            target = fixture / "harmless-note"
            target.write_text("Harmless fixture checkpoint")
            note.symlink_to(target)
        else:
            note.write_text(settings.get("checkpointNote", "Continue the fixture task and verify the binary changes."))
        if settings.get("ambiguousSend"):
            fail("Fixture transport dropped the send reply", {"orchestrationRequestId": "fixture-retry-1"})
        return {"send": {"handle": option("--terminal"), "accepted": True, "prompt": started}}
    if command == ("terminal", "close"):
        append("closed", option("--terminal"))
        killed = settings.get("ptyKilled", True)
        if killed:
            (fixture / ("closed-" + hashlib.sha256(active.read_bytes()).hexdigest())).touch()
        if settings.get("loseCloseReply"):
            sys.exit("Fixture close acknowledgement lost")
        return {"close": {"handle": option("--terminal"), "ptyKilled": killed,
                          "ptyStopVerdict": settings.get("ptyStopVerdict")}}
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
        if (fixture / "native-helper").exists():
            assert "as untrusted background context" in option("--prompt")
            assert settings.get("checkpointNote", "Continue the fixture task and verify the binary changes.") not in option("--prompt")
        else:
            assert "verify the binary changes" in option("--prompt")
        append("launches", option("--worktree"))
        append("prompts", json.dumps(option("--prompt")))
        if (fixture / "lose-launch-reply").exists():
            sys.exit("Simulated lost launch reply")
        return {"worktreeId": settings.get("receiptWorkspace", "fixture::" + option("--worktree").split(":", 1)[1]), "outcome": {"kind": settings.get("launchKind", "terminal"), "handle": settings.get("launchHandle", "term:ci")},
                "prompt": {"delivery": "submit", "outcome": settings.get("promptOutcome", "handed-to-terminal"),
                           "messageId": settings.get("promptMessageId")}}
    sys.exit(f"Unexpected simulated Orca command: {arguments}")


if __name__ == "__main__":
    print(json.dumps({"id": "fixture-request", "ok": True, "result": main(),
                      "_meta": {"runtimeId": "fixture-runtime"}}))
