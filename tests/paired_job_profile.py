"""Count receiver requests for a complete one-workspace offload-here --follow."""
import argparse
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import subprocess
import sys


def profile_follow(fixture, rpc_delay_ms=0):
    fixture.direct_worker()
    fixture.settings.update(control=str(fixture.source), extraShell=True, worktrees=[])
    (fixture.root / "orca.json").write_text(json.dumps(fixture.settings))
    # Record both the request and its actual reply. A slow helper can use the
    # whole run or poll wait on a loaded runner and legitimately need another RPC.
    old = '        return json.loads(result.stdout)["result"]'
    fixture.assertEqual(fixture.orca.read_text().count(old), 1)
    fixture.orca.write_text(fixture.orca.read_text().replace(old, '''        reply = json.loads(result.stdout)["result"]
        outcome = reply["result"]
        op = data["op"]
        expired = "waitMs" in data and (
            op == "run" and "result" not in outcome or op == "poll" and outcome.get("done") is False)
        # A read-only inline run that times out also needs explicit release.
        extra = (1 + int(data.get("releaseInline") is True)) if expired else 0
        append("rpc-log", json.dumps([op, data.get("id"), data.get("args", [None])[0], data.get("upload"), extra]))
        return reply'''))
    if rpc_delay_ms:
        # Simulate the CLI starting before the request reaches the receiver.
        fixture.before_request(f"        import time\n        time.sleep({rpc_delay_ms / 1000!r})\n")
    result = subprocess.run([*fixture.program, "offload-here", "--follow"], env=fixture.env,
                            input=b"\nyes\nyes\n", capture_output=True, timeout=120)
    fixture.assertEqual(result.returncode, 0, result.stderr)
    fixture.assertIn(b"Launched on the destination", result.stdout)
    rows = [json.loads(line) for line in (fixture.root / "rpc-log").read_text().splitlines()]
    owners = {job: kind for op, job, kind, _, _ in rows if op == "run"}
    owners.update({upload: kind for op, _, kind, upload, _ in rows if op == "run" and upload})
    counts = defaultdict(Counter)
    timeout_calls = Counter()
    for op, identifier, _, _, extra in rows:
        kind = "capacity" if op == "status" else owners[identifier]
        counts[kind][op] += 1
        timeout_calls[kind] += extra
    return counts, timeout_calls


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, default=Path(__file__).resolve().parents[1],
                        help="checkout with a matching release build, tests and receiver (default: this checkout)")
    parser.add_argument("--rpc-delay-ms", type=int, default=0,
                        help="additional startup delay per source receiver RPC, in milliseconds")
    args = parser.parse_args()
    if args.rpc_delay_ms < 0:
        parser.error("--rpc-delay-ms must be nonnegative")
    checkout = args.checkout.resolve()
    os.environ["OFFLOAD_TEST_BINARY"] = str(checkout / "target/release/orca-offload")
    sys.path.insert(0, str(checkout / "tests"))
    from test_pairing import PairingTests

    fixture = PairingTests()
    try:
        fixture.setUp()
        counts, _ = profile_follow(fixture, args.rpc_delay_ms)
        for group, ops in counts.items():
            print(group, sum(ops.values()), dict(ops))
        print("total", sum(sum(ops.values()) for ops in counts.values()))
    finally:
        fixture.doCleanups()
