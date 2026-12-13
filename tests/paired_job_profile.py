"""Count receiver requests for a complete one-workspace offload-here --follow."""
import argparse
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import sys


def profile_follow(fixture):
    fixture.direct_worker()
    fixture.settings.update(control=str(fixture.source), extraShell=True, worktrees=[])
    (fixture.root / "orca.json").write_text(json.dumps(fixture.settings))
    fixture.before_request('''        append("rpc-log", json.dumps([data["op"], data.get("id"), data.get("args", [None])[0], data.get("upload")]))
''')
    result = fixture.cli("offload-here", "--follow", payload=b"\nyes\nyes\n")
    fixture.assertIn(b"Launched on the destination", result.stdout)
    rows = [json.loads(line) for line in (fixture.root / "rpc-log").read_text().splitlines()]
    owners = {job: kind for op, job, kind, _ in rows if op == "run"}
    owners.update({upload: kind for op, _, kind, upload in rows if op == "run" and upload})
    counts = defaultdict(Counter)
    for op, identifier, _, _ in rows:
        counts["capacity" if op == "status" else owners[identifier]][op] += 1
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, default=Path(__file__).resolve().parents[1],
                        help="checkout with a matching release build, tests and receiver (default: this checkout)")
    args = parser.parse_args()
    checkout = args.checkout.resolve()
    os.environ["OFFLOAD_TEST_BINARY"] = str(checkout / "target/release/orca-offload")
    sys.path.insert(0, str(checkout / "tests"))
    from test_pairing import PairingTests

    fixture = PairingTests()
    try:
        fixture.setUp()
        counts = profile_follow(fixture)
        for group, ops in counts.items():
            print(group, sum(ops.values()), dict(ops))
        print("total", sum(sum(ops.values()) for ops in counts.values()))
    finally:
        fixture.doCleanups()
