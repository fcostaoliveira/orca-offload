#!/usr/bin/env python3
"""Exercise a configured disposable batch against real Orca and Codex runtimes."""
import argparse
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

OFFLOAD = Path(__file__).resolve().parents[1] / "offload.py"
RECEIPT = "orca-continuation-receipt.txt"


def offload(*args, timeout=120):
    native = os.environ.get("OFFLOAD_TEST_BINARY")
    helper = [native] if native else [sys.executable, str(OFFLOAD)]
    return subprocess.check_output(
        [*helper, *map(str, args)], text=True, timeout=timeout
    )


def source_clean(source):
    target = Path(source) / RECEIPT
    if os.path.lexists(target):
        raise ValueError(f"Proof file exists on the source: {target}")
    tracked = subprocess.check_output(
        ["git", "-C", source, "ls-files", "--", RECEIPT], timeout=10
    )
    if tracked:
        raise ValueError(f"Proof filename is tracked on the source: {target}")


def load_proof(config_path, plan_path):
    config = json.loads(config_path.read_text())
    host = config["ssh_host"]
    if not isinstance(host, str) or not host or host.startswith("-"):
        raise ValueError("Use an SSH host alias in the offload configuration")
    plan = json.loads(plan_path.read_text())
    sources = [str(Path(row["source"]).expanduser().resolve(strict=True))
               for row in config["workspaces"]]
    if not isinstance(plan, dict) or len(sources) != len(set(sources)) or set(plan) != set(sources):
        raise ValueError("Proof plan must map each canonical source worktree path to one nonce")
    if not plan or any(not isinstance(n, str) or not re.fullmatch("[0-9a-f]{32}", n)
                       for n in plan.values()) or len(set(plan.values())) != len(plan):
        raise ValueError("Use a distinct, freshly generated 32-digit lowercase hex nonce per worktree")
    for source in sources:
        source_clean(source)
    return host, plan


def verify_receipt(host, directory, expected, timeout):
    # Exit 3 means the agent has not created the file yet. All other failures
    # (including host-key/authentication failures) are reported to the operator.
    if not isinstance(directory, str) or not Path(directory).is_absolute():
        raise ValueError("Orca omitted an absolute destination worktree path")
    filename = shlex.quote(str(Path(directory) / RECEIPT))
    cmd = (f"p={filename}; if [ -L \"$p\" ]; then exit 4; fi; "
           'if [ ! -e "$p" ]; then exit 3; fi; '
           '[ -f "$p" ] || exit 4; head -c 34 < "$p"')
    result = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
         "-o", "ConnectTimeout=5", "--", host, cmd],
        capture_output=True, timeout=timeout
    )
    if result.returncode == 3:
        return False
    if result.returncode:
        raise ValueError(f"Could not verify {directory}: SSH exit {result.returncode}. "
                         + result.stderr.decode(errors="replace").strip())
    nonce = expected.encode("ascii")
    if result.stdout not in (nonce, nonce + b"\n"):
        raise ValueError(f"Wrong or incomplete continuation receipt in {directory}")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--execute", action="store_true",
                        help="Run the disposable handoff and close the configured source sessions")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--proof-plan", type=Path,
                        help="Require a fresh agent-written nonce per workspace (see tests/LIVE.md)")
    args = parser.parse_args()
    if args.timeout < 1:
        parser.error("--timeout must be positive")
    host, plan = load_proof(args.config, args.proof_plan) if args.proof_plan else (None, {})
    print(offload("preview", args.config), end="", flush=True)
    if not args.execute:
        return
    batch_id = offload("start", args.config).split()[-1]
    print(f"Testing batch {batch_id}", flush=True)
    deadline = time.monotonic() + args.timeout
    last_status = None
    confirmed = set()
    while time.monotonic() < deadline:
        status = json.loads(offload("status", batch_id, "--json", timeout=15))
        if status != last_status:
            print(json.dumps(status, indent=2), flush=True)
            last_status = status
        items = status["workspaces"]
        if any(item.get("error") for item in items):
            sys.exit(f"Live batch {batch_id} reported a failure")
        if items and all(item["phase"] == "launched" for item in items):
            if not plan:
                print("Orca acknowledged every launch. Agent continuation was not measured.")
                return
            if len(items) != len(plan) or {i["source"] for i in items} != set(plan):
                raise ValueError("Launched workspaces differ from the proof plan")
            directories = [item["path"] for item in items]
            if len(set(directories)) != len(directories):
                raise ValueError("Two sources report the same destination worktree")
            for item in items:
                source = item["source"]
                source_clean(source)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if source not in confirmed and verify_receipt(host, item["path"], plan[source],
                                                              min(15, remaining)):
                    confirmed.add(source)
                    print(f"Confirmed remote continuation in {item['path']}", flush=True)
            if confirmed == set(plan):
                return
        time.sleep(2)
    sys.exit(f"Live batch {batch_id} did not finish within {args.timeout}s")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
