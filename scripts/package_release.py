#!/usr/bin/env python3
"""Package verified native CI artifacts and the receiver as public release assets."""
import argparse
import re
import shutil
import tarfile
import tempfile
from pathlib import Path

try:
    from .install_helpers import unpack, digest
except ImportError:
    from install_helpers import unpack, digest

ROOT = Path(__file__).resolve().parents[1]
TARGETS = ("Linux-X64", "Linux-ARM64", "macOS-X64", "macOS-ARM64")
RECEIVER_FILES = ("orca-plugin.json", "worker.ts", "bridge.mjs", "pull.mjs", "runner.mjs")


def package(artifacts, output, revision, tag):
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Expected a full revision")
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.-]+)?", tag):
        raise ValueError("Expected a version tag")
    output.mkdir(parents=True, exist_ok=True)
    assets = []
    for target in TARGETS:
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            source = artifacts / f"orca-offload-{target}"
            for name in ("orca-offload.tar.gz", "manifest.json"):
                shutil.copyfile(source / name, stage / name)
            binary = unpack(stage, revision, target)
            archive = output / f"orca-offload-{target}.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                files = [(binary, "orca-offload"), (ROOT / "LICENSE", "LICENSE")]
                files.extend((ROOT / "receiver" / name, f"receiver/{name}") for name in RECEIVER_FILES)
                for file, name in files:
                    info = tar.gettarinfo(str(file), arcname=name)
                    info.mode = 0o755 if name == "orca-offload" else 0o644
                    info.uid = info.gid = info.mtime = 0
                    info.uname = info.gname = ""
                    with file.open("rb") as contents:
                        tar.addfile(info, contents)
            assets.append(archive)
    installer = output / "install.sh"
    installer.write_text((ROOT / "install.sh").read_text().replace("offload_version=latest\n", f"offload_version={tag}\n", 1))
    revision_file = output / "REVISION"
    revision_file.write_text(revision + "\n")
    assets.extend([installer, revision_file])
    (output / "SHA256SUMS").write_text("".join(f"{digest(file)}  {file.name}\n" for file in assets))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifacts", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("revision")
    parser.add_argument("tag")
    args = parser.parse_args()
    package(args.artifacts, args.output, args.revision, args.tag)
