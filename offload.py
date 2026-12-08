#!/usr/bin/env python3
"""Historical reference for isolated fixtures; use the native helper for handoffs."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile

os.umask(0o077)
STATE = Path.home() / ".orca-offload"
IDENTIFIER = re.compile(r"[0-9a-f]{32}")


def run(*args, cwd=None, data=None):
    result = subprocess.run(args, cwd=cwd, input=data, capture_output=True, timeout=360)
    if result.returncode:
        error = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(error or f"{args[0]} exited {result.returncode}")
    return result.stdout


def git(path, *args, data=None):
    return run("git", "-C", str(path), *args, data=data)


def orca(*args, cwd=None):
    reply = subprocess.run([os.environ.get("ORCA_BIN", "orca"), *args, "--json"],
                           cwd=cwd, capture_output=True, timeout=360)
    try:
        envelope = json.loads(reply.stdout)
    except ValueError:
        envelope = {}
    if not isinstance(envelope, dict):
        raise ValueError("Invalid Orca CLI response")
    if reply.returncode or envelope.get("ok") is not True:
        message = (envelope.get("error") or {}).get("message")
        raise RuntimeError(message or reply.stderr.decode(errors="replace").strip()
                           or "Orca CLI returned an unsuccessful response")
    if not isinstance(envelope.get("result"), dict):
        raise ValueError("Orca CLI response has no result object")
    return envelope["result"]


def write_json(path, value):
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(value, indent=2) + "\n")
    pending.replace(path)


def read_json(path):
    return json.loads(path.read_text())


def workspace_id(value):
    if not IDENTIFIER.fullmatch(value):
        raise ValueError("Invalid transfer ID")
    return value


def remote(config, *args, data=None):
    remote_script = config["remote_script"]
    command = ["python3", remote_script, *map(str, args)]
    if config.get("ssh_host") == "local-test":
        return run(*command, data=data)
    return run("ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ForwardAgent=no", "-o", "ForwardX11=no", "-o", "ClearAllForwardings=yes",
               "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "UpdateHostKeys=no",
               "-o", "PermitLocalCommand=no", "-o", "ConnectTimeout=10",
               "--", config["ssh_host"], shlex.join(command), data=data)


def read_untracked(root, name, available):
    relative = safe_relative(name)
    if name not in available:
        raise ValueError(f"Selected file is absent or ignored: {name}")
    path = root / relative
    if path.resolve() != path or not path.is_file():
        raise ValueError(f"Expected a regular file without symlink parents: {name}")
    return path


def patches(root):
    options = ("--binary", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color")
    return (git(root, "diff", "--cached", *options, "HEAD"),
            git(root, "diff", *options))


def snapshot(item, base, archive, note=""):
    root = Path(item["source"]).resolve()
    if Path(git(root, "rev-parse", "--show-toplevel").decode().strip()) != root:
        raise ValueError("Source must be a Git worktree root")
    if git(root, "ls-files", "--unmerged") or b"160000 " in git(root, "ls-files", "--stage"):
        raise ValueError("Unmerged files and submodules are outside this POC")
    head = git(root, "rev-parse", "HEAD").decode().strip()
    staged, unstaged = patches(root)
    available = set(os.fsdecode(git(root, "ls-files", "--others", "--exclude-standard", "-z")).split("\0"))
    files = {}
    for name in item.get("include_untracked", []):
        path = read_untracked(root, name, available)
        files[name] = (path.read_bytes(), path.stat().st_mode & 0o777)

    manifest = {"head": head, "base": base, "note": note,
                "origin": git(root, "remote", "get-url", "origin").decode().strip(),
                "untracked": [{"name": name, "mode": mode, "sha256": digest(content)}
                              for name, (content, mode) in files.items()]}
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
        output.writestr("manifest.json", json.dumps(manifest))
        output.writestr("staged.patch", staged)
        output.writestr("unstaged.patch", unstaged)
        for index, (content, _) in enumerate(files.values()):
            output.writestr(f"files/{index}", content)
        if head != base:
            with tempfile.TemporaryDirectory() as temporary:
                bundle = Path(temporary) / "commits.bundle"
                revision = ["HEAD"]
                known = subprocess.run(["git", "-C", str(root), "cat-file", "-e", f"{base}^{{commit}}"],
                                       capture_output=True).returncode == 0
                if known:
                    revision.append(f"^{base}")
                try:
                    git(root, "bundle", "create", str(bundle), *revision)
                except RuntimeError:
                    if not known or git(root, "rev-list", "HEAD", f"^{base}").strip():
                        raise
                    git(root, "bundle", "create", str(bundle), "HEAD")
                output.write(bundle, "commits.bundle")
    return sorted(available - {""} - files.keys())


def digest(content):
    return hashlib.sha256(content).hexdigest()


def checkpoint(item, directory):
    """Get a fresh note via the explicitly selected local Codex terminal."""
    handle = item["terminal"]
    selector = "path:" + item["source"]
    context = orca("terminal", "list", "--worktree", selector)
    terminals = context["terminals"]
    scope = context.get("hostScope", {})
    if "local" not in scope.get("hostIds", []) or scope.get("omittedHostIds"):
        raise ValueError("Orca could not enumerate all execution hosts")
    close_intent = directory / "close-requested.json"
    if not terminals and close_intent.exists():
        return (directory / "handoff.md").read_text().strip()
    # Only the nominated terminal may be writing in the source workspace.
    if len(terminals) != 1 or terminals[0].get("executionHostId") != "local":
        raise ValueError("Expected exactly one verified local terminal. Close extra panes first.")
    terminal = terminals[0]
    if handle not in (terminal.get("handle"), terminal.get("id"), terminal.get("terminalId")):
        raise ValueError("Configured terminal handle no longer matches this workspace")
    note = directory / "handoff.md"
    if not note.exists():
        prompt = (f"Prepare a handoff for this task at a safe stopping point. Stop any jobs you "
                  f"started. Write the goal, constraints, changes, test results, open issues and next "
                  f"action to this exact absolute path: {note}. Write it atomically if possible. "
                  "After writing it, end your turn and await transfer.")
        orca("terminal", "wait", "--terminal", handle, "--for", "tui-idle",
             "--timeout-ms", "300000")
        orca("terminal", "send", "--terminal", handle, "--text", prompt, "--enter")
        deadline = time.monotonic() + 300
        while not note.is_file():
            if time.monotonic() >= deadline:
                raise RuntimeError("Checkpoint timed out. Check the local Codex terminal.")
            time.sleep(1)
    orca("terminal", "wait", "--terminal", handle, "--for", "tui-idle",
         "--timeout-ms", "300000")
    content = note.read_text().strip()
    if not content or len(content) > 16000 or "\x00" in content:
        raise ValueError("Checkpoint must contain 1–16,000 text characters")
    write_json(close_intent, {"terminal": handle})
    orca("terminal", "close", "--terminal", handle)
    return content


def is_git_metadata_component(name):
    # Git v2.52.0 utf8.c: next_hfs_char/is_hfs_dotgit. This is a narrow
    # metadata-name check, not Unicode normalization or general case folding.
    ignored = "\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u206a\u206b\u206c\u206d\u206e\u206f\ufeff"
    spelling = "".join(c for c in name if c not in ignored)
    return spelling.isascii() and spelling.lower() == ".git"


def safe_relative(name):
    if not isinstance(name, str) or "\0" in name:
        raise ValueError("Invalid untracked path")
    relative = Path(name)
    if (relative.is_absolute() or any(part in ("", ".", "..") or is_git_metadata_component(part)
                                      for part in name.split("/"))):
        raise ValueError("Invalid untracked path")
    return relative


def target_file(root, name):
    relative = safe_relative(name)
    target = root / relative
    if target.resolve() != target:
        raise ValueError("Refusing a symlink destination")
    return target


def restore(root, archive, directory):
    with zipfile.ZipFile(archive) as source:
        manifest = json.loads(source.read("manifest.json"))
        head = manifest["head"]
        if not re.fullmatch(r"[0-9a-f]{40,64}", head):
            raise ValueError("Invalid Git object ID")
        if git(root, "remote", "get-url", "origin").decode().strip() != manifest["origin"]:
            raise ValueError("Source and destination origin URLs differ")
        if "commits.bundle" in source.namelist():
            bundle = directory / "commits.bundle"
            bundle.write_bytes(source.read("commits.bundle"))
            git(root, "fetch", "--no-tags", str(bundle), "HEAD")
            if git(root, "rev-parse", "FETCH_HEAD").decode().strip() != head:
                raise ValueError("Unexpected bundle HEAD")

        git(root, "reset", "--hard", head)
        for filename, flags in [("staged.patch", ["--index"]), ("unstaged.patch", [])]:
            patch = source.read(filename)
            if patch:
                git(root, "apply", *flags, "--check", "-", data=patch)
                git(root, "apply", *flags, "-", data=patch)
        if patches(root) != (source.read("staged.patch"), source.read("unstaged.patch")):
            raise ValueError("Restored Git changes differ from the checkpoint")
        for index, entry in enumerate(manifest["untracked"]):
            target = target_file(root, entry["name"])
            if git(root, "ls-files", "--", entry["name"]):
                raise ValueError(f"Untracked path collides with index: {entry['name']}")
            content = source.read(f"files/{index}")
            if digest(content) != entry["sha256"]:
                raise ValueError("Untracked file checksum mismatch")
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                if not target.is_file() or target.read_bytes() != content:
                    raise ValueError(f"Untracked path collides: {entry['name']}")
            else:
                with target.open("xb") as output:
                    output.write(content)
            target.chmod(entry["mode"])
    return manifest["note"]


def receive(transfer, repo_id, repo_path, expected):
    directory = STATE / "incoming" / workspace_id(transfer)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = directory / "state.json"
        status = read_json(record) if record.exists() else {}
        if status and (status["sha256"], status["repo_id"], status["repo_path"]) != (expected, repo_id, repo_path):
            raise ValueError("Transfer ID already belongs to a different payload or repo")
        if status.get("phase") == "launched":
            return status
        if status.get("phase") in ("creating", "launching"):
            raise RuntimeError(f"Previous {status['phase']} result is unknown. Check Orca before retrying.")
        archive = directory / "snapshot.zip"
        content = sys.stdin.buffer.read()
        if digest(content) != expected:
            raise ValueError("Incomplete or mismatched upload")
        archive.write_bytes(content)
        name = f"offload-{transfer[:16]}"
        if not status:
            with zipfile.ZipFile(archive) as source:
                manifest = json.loads(source.read("manifest.json"))
            origin = git(repo_path, "remote", "get-url", "origin").decode().strip()
            if origin != manifest["origin"]:
                raise ValueError("Configured repositories have different origin URLs")
            status = {"phase": "creating", "sha256": expected, "repo_id": repo_id,
                      "repo_path": repo_path, "workspace": name}
            write_json(record, status)
            orca("worktree", "create", "--repo", f"id:{repo_id}", "--name", name, "--setup", "skip")
            result = orca("worktree", "show", "--worktree", f"name:{name}")
            row = result.get("worktree", result)
            root = Path(row["path"]).resolve()
            if root == Path(repo_path).resolve():
                raise ValueError("Orca returned the main checkout")
            if git(root, "status", "--porcelain") or (root / ".git").is_dir():
                raise ValueError("Expected a clean linked worktree from Orca")
            if git(root, "rev-parse", "--path-format=absolute", "--git-common-dir") != git(repo_path, "rev-parse", "--path-format=absolute", "--git-common-dir"):
                raise ValueError("Orca returned a worktree from a different repository")
            status.update(phase="created", path=str(root))
            write_json(record, status)
        root = Path(status["path"])
        note = restore(root, archive, directory)
        status["phase"] = "launching"
        write_json(record, status)
        launch = orca("agent", "launch", "--worktree", f"path:{root}", "--agent", "codex",
                      "--prompt", f"Continue the transferred task from this checkpoint.\n\n{note}")
        status.update(phase="launched", launch=launch)
        write_json(record, status)
        return status


def remote_base(config, item):
    metadata = json.loads(remote(config, "_base", item["remote_repo_path"]))
    origin = git(item["source"], "remote", "get-url", "origin").decode().strip()
    if origin != metadata["origin"]:
        raise ValueError("Configured repositories have different origin URLs")
    return metadata["head"]


def estimate(config, items):
    sample = os.urandom(2 * 1024 * 1024)
    start = time.monotonic()
    if remote(config, "_probe", data=sample).decode().strip() != str(len(sample)):
        raise RuntimeError("Destination did not acknowledge the throughput probe")
    speed = len(sample) / max(time.monotonic() - start, 0.001)
    total = 0
    with tempfile.TemporaryDirectory() as temporary:
        archive = Path(temporary) / "preview.zip"
        for item in items:
            base = remote_base(config, item)
            excluded = snapshot(item, base, archive)
            size = archive.stat().st_size
            total += size
            print(f"{item['source']}: {size:,} bytes, ~{size / speed:.2f}s transfer")
            if excluded:
                print("  Untracked files excluded: " + ", ".join(repr(name) for name in excluded))
    print(f"Batch: {total:,} bytes at {speed / 1e6:.1f} MB/s, ~{total / speed:.2f}s transfer")
    print("Checkpoint, SSH setup per upload, restore and launch time are additional.")


def process(batch):
    config = read_json(batch / "config.json")
    with (STATE / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for item in config["workspaces"]:
            directory = batch / item["id"]
            directory.mkdir(exist_ok=True)
            record = directory / "state.json"
            status = read_json(record) if record.exists() else {"phase": "queued"}
            if status["phase"] == "launched":
                continue
            try:
                if status["phase"] == "queued":
                    base = remote_base(config, item)
                    status.update(phase="checkpointing", base=base)
                    write_json(record, status)
                if status["phase"] == "checkpointing":
                    checkpoint(item, directory)
                    status.update(phase="checkpointed")
                    write_json(record, status)
                archive = directory / "snapshot.zip"
                if status["phase"] == "checkpointed":
                    snapshot(item, status["base"], archive, (directory / "handoff.md").read_text())
                    status.update(phase="snapshotted", bytes=archive.stat().st_size)
                    write_json(record, status)
                content = archive.read_bytes()
                write_json(record, status)
                started = time.monotonic()
                result = json.loads(remote(config, "_receive", item["id"], item["remote_repo_id"],
                                           item["remote_repo_path"], digest(content), data=content))
                status.update(phase="launched", workspace=result["workspace"], path=result["path"],
                              upload_restore_launch_seconds=round(time.monotonic() - started, 2))
                status.pop("error", None)
            except Exception as error:
                status["error"] = str(error)
            write_json(record, status)


def dispatch(batch):
    with (batch / "worker.log").open("ab") as output:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "_worker", str(batch)],
                         stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["preview", "start", "status", "retry", "_worker",
                                           "_probe", "_base", "_receive"])
    parser.add_argument("values", nargs="*")
    parser.add_argument("--json", action="store_true", help="Output status as JSON")
    args = parser.parse_args()
    values = args.values
    if args.action == "_probe":
        print(len(sys.stdin.buffer.read()))
        return
    if args.action == "_base":
        print(json.dumps({
            "head": git(values[0], "rev-parse", "HEAD").decode().strip(),
            "origin": git(values[0], "remote", "get-url", "origin").decode().strip(),
        }))
        return
    if args.action == "_receive":
        print(json.dumps(receive(*values)))
        return
    if args.action == "_worker":
        process(Path(values[0]))
        return
    STATE.mkdir(exist_ok=True)
    if args.action in ("preview", "start"):
        config = read_json(Path(values[0]).expanduser())
        items = config["workspaces"]
        paths = [str(Path(item["source"]).expanduser().resolve()) for item in items]
        if not paths or len(set(paths)) != len(paths):
            raise ValueError("Configure at least one workspace and list each source only once")
        for item, path in zip(items, paths):
            item["source"] = path
        if args.action == "preview":
            estimate(config, items)
            return
        with (STATE / "batches.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for previous in (STATE / "batches").glob("*/config.json"):
                old = read_json(previous)
                for item in old["workspaces"]:
                    if item["source"] in paths:
                        old_status = previous.parent / item["id"] / "state.json"
                        if not old_status.exists() or read_json(old_status)["phase"] != "launched":
                            raise ValueError(f"Existing batch {previous.parent.name} owns {item['source']}. Use status or retry.")
            batch = STATE / "batches" / uuid.uuid4().hex
            batch.mkdir(parents=True)
            for item in items:
                item["id"] = uuid.uuid4().hex
            write_json(batch / "config.json", config)
            write_json(STATE / "latest.json", batch.name)
            dispatch(batch)
            print(f"Queued batch {batch.name}")
        return
    batch_id = workspace_id(values[0] if values else read_json(STATE / "latest.json"))
    batch = STATE / "batches" / batch_id
    config = read_json(batch / "config.json")
    if args.action == "retry":
        dispatch(batch)
        print(f"Queued retry for {batch_id}")
        return
    rows = []
    for item in config["workspaces"]:
        record = batch / item["id"] / "state.json"
        status = read_json(record) if record.exists() else {"phase": "queued"}
        rows.append({"source": item["source"], **status})
    if args.json:
        print(json.dumps({"batch_id": batch_id, "workspaces": rows}))
        return
    print(f"Batch {batch_id}")
    for row in rows:
        print(row["source"], json.dumps({key: value for key, value in row.items()
                                         if key != "source"}, ensure_ascii=True))


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyError, IndexError, subprocess.TimeoutExpired) as error:
        sys.exit(str(error))
