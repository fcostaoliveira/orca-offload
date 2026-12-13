"""Pin the Orca CLI call budget of one whole paired `offload-here --follow`.

Every simulated Orca invocation of every process of the command (arguments,
with the `--data` payload reduced to its op and first argument) is appended to
one log. The bounds below fail when a later change adds a call: `host list` is
asked once per process per environment, the picker's terminal inventory is
passed to Preview, and a destination agent check that passed less than a
minute earlier in the same batch is not repeated.
"""
import json
import os
import subprocess
import unittest

import test_offload
import test_pairing

RECEIVER = test_pairing.RECEIVER

# One `host list` per process: the offload command itself and each of the two
# worker passes. A failed check is never remembered.
MAX_HOST_LIST = 3
# The picker's inventory is reused by Preview; the re-checks that prove the
# source terminal is still the same session right before it is closed remain.
MAX_TERMINAL_LIST = 7
# Preview and the awaiting-review worker pass run the check — the last run
# before the source terminal is closed is kept; the checkpointing pass drops its
# repeat because Preview's pass was recorded in the batch seconds earlier.
MAX_AGENT_DOCTOR = 2
# Every remaining call of the whole handoff, upload chunks and polls excluded.
MAX_TOTAL = 48

LOG = "orca-call-log"

# Appended at the top of the fake Orca's main(): log this invocation, with the
# --data payload replaced by "op=<op> arg=<first arg>" so receiver jobs are
# identifiable without recording their payloads.
HOOK = '''def main():
    logged = list(arguments)
    if "--data" in logged:
        i = logged.index("--data")
        try:
            data = json.loads(logged[i + 1])
            tag = "op=" + str(data.get("op"))
            if isinstance(data.get("args"), list) and data["args"]:
                tag += " arg=" + str(data["args"][0])
            logged[i + 1] = tag
        except Exception:
            logged[i + 1] = "<opaque>"
    with (fixture / "''' + LOG + '''").open("a") as log:
        print(" ".join(logged), file=log)
'''


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires native helper")
class CallBudgetTests(unittest.TestCase):
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    start = test_offload.OffloadTests.start
    wait = test_offload.OffloadTests.wait
    write_config = test_offload.OffloadTests.write_config

    def setUp(self):
        test_pairing.PairingTests.setUp(self)
        text = self.orca.read_text()
        self.assertEqual(text.count("def main():"), 1)
        self.orca.write_text(text.replace("def main():", HOOK))
        # offload-here hands off the current workspace.
        self.settings.update(control=str(self.source), worktrees=[])
        (self.root / "orca.json").write_text(json.dumps(self.settings))

    def paired(self, **extra):
        return test_pairing.PairingTests.paired(self, **extra)

    def calls(self):
        return (self.root / LOG).read_text().splitlines()

    def test_paired_offload_here_follow_stays_within_the_orca_call_budget(self):
        self.cli("pair", "Mac mini", RECEIVER)
        (self.root / LOG).unlink(missing_ok=True)
        result = self.cli("offload-here", "--follow", payload=b"\nyes\nyes\n")
        self.assertIn("Launched on the destination", result.stdout.decode())
        calls = self.calls()
        host_list = sum(1 for c in calls if c.startswith("host list"))
        terminal_list = sum(1 for c in calls if c.startswith("terminal list"))
        agent_doctor = sum(1 for c in calls if "arg=_agent-doctor" in c)
        chunk_or_poll = sum(1 for c in calls if "op=chunk" in c or "op=poll" in c)
        total = len(calls) - chunk_or_poll
        print("\n".join(calls))
        print(
            f"host list: {host_list}, terminal list: {terminal_list}, "
            f"_agent-doctor: {agent_doctor}, "
            f"total without chunk/poll: {total} ({len(calls)} calls logged)"
        )
        self.assertLessEqual(host_list, MAX_HOST_LIST)
        self.assertLessEqual(terminal_list, MAX_TERMINAL_LIST)
        self.assertLessEqual(agent_doctor, MAX_AGENT_DOCTOR)
        self.assertLessEqual(total, MAX_TOTAL)

    def test_session_context_names_the_paired_destination_without_an_orca_call(self):
        self.cli("pair", "Mac mini", RECEIVER)
        (self.root / LOG).unlink(missing_ok=True)
        result = self.cli("offload-here", "--follow", payload=b"\nyes\nyes\n")
        self.assertIn("Launched on the destination", result.stdout.decode())
        before = self.calls()
        # The batch recorded the destination's display name when it was queued,
        # so a session start reads it there instead of running `host list`.
        context = subprocess.run(
            [*self.program, "session-context"],
            env=self.env, cwd=self.source, capture_output=True, timeout=25,
        )
        self.assertEqual(context.returncode, 0, context.stderr)
        text = context.stdout.decode()
        self.assertIn("was handed off to Mac mini", text)
        self.assertEqual(self.calls(), before)


if __name__ == "__main__":
    unittest.main()
