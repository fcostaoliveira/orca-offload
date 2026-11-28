#!/usr/bin/env python3
"""Exercise a configured, disposable batch against real Orca and Codex runtimes."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

OFFLOAD = Path(__file__).resolve().parents[1] / "offload.py"


def offload(*args, timeout=120):
    native = os.environ.get("OFFLOAD_TEST_BINARY")
    helper = [native] if native else [sys.executable, str(OFFLOAD)]
    return subprocess.check_output(
        [*helper, *map(str, args)], text=True, timeout=timeout
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--execute", action="store_true",
                        help="Run the disposable handoff and close the configured source sessions")
    parser.add_argument("--timeout", type=int, default=900)
    args = parser.parse_args()
    print(offload("preview", args.config), end="", flush=True)
    if not args.execute:
        return
    batch_id = offload("start", args.config).split()[-1]
    print(f"Testing batch {batch_id}", flush=True)
    deadline = time.monotonic() + args.timeout
    last_status = None
    while time.monotonic() < deadline:
        status = json.loads(offload("status", batch_id, "--json", timeout=15))
        if status != last_status:
            print(json.dumps(status, indent=2), flush=True)
            last_status = status
        items = status["workspaces"]
        if any(item.get("error") for item in items):
            sys.exit(f"Live batch {batch_id} reported a failure")
        if items and all(item["phase"] == "launched" for item in items):
            return
        time.sleep(2)
    sys.exit(f"Live batch {batch_id} did not finish within {args.timeout}s")


if __name__ == "__main__":
    main()
