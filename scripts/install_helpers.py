#!/usr/bin/env python3
"""Install matching Orca Offload CI helpers on this computer and one SSH host."""

import argparse
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

REPO = "fcostaoliveira/orca-offload"
ARCHIVE = "orca-offload.tar.gz"
MAX_BINARY = 128 * 1024 * 1024


def run(args, **kwargs):
    return subprocess.run(args, check=True, timeout=180, **kwargs)


def platform_id(system, machine):
    os_name = {"Linux": "Linux", "Darwin": "macOS"}.get(system)
    arch = {"x86_64": "X64", "aarch64": "ARM64", "arm64": "ARM64"}.get(machine)
    if not os_name or not arch:
        raise ValueError(f"No helper build for {system} {machine}.")
    return f"{os_name}-{arch}"


def select_run(revision):
    if revision and not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("--revision requires a full 40-character lowercase commit SHA.")
    command = ["gh", "run", "list", "--repo", REPO, "--workflow", "rust.yml",
               "--event", "push", "--status", "success", "--limit", "1", "--json", "databaseId,headSha"]
    command.extend(["--commit", revision] if revision else ["--branch", "main"])
    try:
        runs = json.loads(run(command, stdout=subprocess.PIPE).stdout)
    except FileNotFoundError as error:
        raise ValueError("Install GitHub CLI (gh) on the source, then run gh auth login.") from error
    except subprocess.CalledProcessError as error:
        raise ValueError(f"Could not read Rust builds from {REPO}. Check gh auth status and "
                         "sign in with gh auth login if needed.") from error
    if not runs:
        raise ValueError("Build unavailable. Wait for a successful Rust push run for "
                         + (revision or "main") + " in " + REPO + ".")
    result = runs[0]
    sha = result["headSha"]
    run_id = result["databaseId"]
    if (not re.fullmatch(r"[0-9a-f]{40}", sha) or (revision and sha != revision)
            or type(run_id) is not int or run_id < 1):
        raise ValueError("GitHub returned an unexpected revision or run ID.")
    return str(run_id), sha


def digest(path):
    with path.open("rb") as source:
        checksum = hashlib.sha256()
        for block in iter(lambda: source.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()


def unpack(folder, revision, target):
    try:
        manifest = json.loads((folder / "manifest.json").read_text())
    except FileNotFoundError as error:
        raise ValueError("This artifact predates verified installation. Select a revision whose "
                         "Rust workflow publishes manifest.json.") from error
    if manifest["revision"] != revision or manifest["target"] != target:
        raise ValueError("Downloaded helper revision or platform does not match the selected run.")
    archive = folder / ARCHIVE
    if digest(archive) != manifest["archive_sha256"]:
        raise ValueError("Downloaded archive failed its SHA-256 check.")
    binary = folder / "verified-helper"
    with tarfile.open(archive, "r|gz") as tar:
        member = tar.next()
        if (member is None or member.name != "orca-offload" or not member.isreg()
                or not 0 < member.size <= MAX_BINARY):
            raise ValueError("Unexpected file in helper archive.")
        with binary.open("xb") as out, tar.extractfile(member) as source:
            shutil.copyfileobj(source, out)
        if tar.next() is not None:
            raise ValueError("Unexpected additional file in helper archive.")
    if digest(binary) != manifest["binary_sha256"]:
        raise ValueError("Unpacked helper failed its SHA-256 check.")
    return binary


REMOTE_INSTALL = r"""
set -eu
dir="$HOME/.local/bin"
mkdir -p "$dir"
tmp=$(mktemp "$dir/.orca-offload.XXXXXXXX")
trap 'rm -f "$tmp"' EXIT
cat > "$tmp"
if command -v sha256sum >/dev/null 2>&1; then
    actual=$(sha256sum < "$tmp")
else
    actual=$(shasum -a 256 < "$tmp")
fi
test "${actual%% *}" = EXPECTED_SHA || { echo 'Destination SHA-256 mismatch' >&2; exit 1; }
chmod 755 "$tmp"
test "$("$tmp" --revision)" = EXPECTED_REVISION || { echo 'Destination build revision mismatch' >&2; exit 1; }
test ! -d "$dir/orca-offload"
mv -f "$tmp" "$dir/orca-offload"
"""


def install(host, revision=None):
    if not re.fullmatch(r"(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*@)?[a-zA-Z0-9][a-zA-Z0-9.:%_-]*", host):
        raise ValueError("Provide an SSH alias or user@host. Configure custom ports in SSH config.")
    run_id, sha = select_run(revision)
    ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
           "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes", "-o", "ForwardX11=no",
           "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "UpdateHostKeys=no",
           "-o", "PermitLocalCommand=no", "-o", "ConnectTimeout=8", "--", host]
    local = platform_id(platform.system(), platform.machine())
    machine = run([*ssh, "uname -s && uname -m"],
                  stdout=subprocess.PIPE, text=True).stdout.splitlines()
    if len(machine) != 2:
        raise ValueError("Expected the destination to report its OS and CPU architecture.")
    remote = platform_id(*machine)
    print(f"Installing {sha} (Rust run {run_id}): source {local}, {host} {remote}.", flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        binaries = {}
        for target in dict.fromkeys([local, remote]):
            folder = Path(tmp, target)
            folder.mkdir()
            run(["gh", "run", "download", run_id, "--repo", REPO, "--name",
                 f"orca-offload-{target}", "--dir", str(folder)])
            binaries[target] = unpack(folder, sha, target)
        directory = Path.home() / ".local/bin"
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=directory) as stage:
            local_binary = Path(stage, "orca-offload")
            shutil.copyfile(binaries[local], local_binary)
            local_binary.chmod(0o755)
            actual_revision = run([str(local_binary), "--revision"],
                                  stdout=subprocess.PIPE, text=True).stdout.strip()
            if actual_revision != sha:
                raise ValueError("Source build revision mismatch.")
            destination = directory / "orca-offload"
            if destination.is_dir():
                raise ValueError(f"Expected an executable at {destination}, found a directory.")
            with binaries[remote].open("rb") as source:
                command = REMOTE_INSTALL.replace("EXPECTED_SHA", digest(binaries[remote]))
                command = command.replace("EXPECTED_REVISION", sha)
                run([*ssh, "sh -c " + shlex.quote(command)], stdin=source)
            os.replace(local_binary, destination)
    print(f"Installed {sha} at ~/.local/bin/orca-offload on both machines.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", help="SSH destination configured on the source machine")
    parser.add_argument("--revision", help="full commit SHA of a successful Rust push build (default: newest successful main build)")
    args = parser.parse_args()
    try:
        install(args.host, args.revision)
    except (ValueError, OSError, KeyError, tarfile.TarError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Installation failed: {error}\n")


if __name__ == "__main__":
    main()
