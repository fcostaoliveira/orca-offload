"""Exercise the connection checker through the installed native CLI."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest


BINARY = os.environ.get("OFFLOAD_TEST_BINARY")
OK_ORCA = '{"ok":true,"result":{"runtime":{"state":"ready","reachable":true}}}'


@unittest.skipUnless(BINARY, "requires the native helper")
class DoctorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = dict(
            os.environ,
            HOME=tmp.name,
            PATH=f"{tmp.name}:{os.environ['PATH']}",
            ORCA_BIN=str(self.root / "orca"),
            ORCA_STATUS=OK_ORCA,
            THIS_REVISION=subprocess.run([BINARY, "--revision"], capture_output=True, text=True,
                                         check=True).stdout.strip(),
        )
        self.fixture("git", 'printf "%s\\n" "${SOURCE_GIT:-git version 2.31.0}"')
        self.fixture("orca", 'printf "%s\\n" "$ORCA_STATUS"')
        self.fixture("ssh", r"""
for arg; do printf '%s\n' "$arg" >> "$HOME/ssh-args"; done
if test -n "${SSH_ERROR:-}"; then
  printf '%s\n' "$SSH_ERROR" >&2
  exit 255
fi
case "$arg" in
  'id -un') printf '%s\n' "worker";;
  'git --version') printf '%s\n' "${REMOTE_GIT:-git version 2.31.0 (Apple Git-128)}";;
  'orca status --json') printf '%s\n' "${REMOTE_ORCA:-$ORCA_STATUS}";;
  'codex login status') echo 'sensitive-fixture' >&2; exit "${CODEX_STATUS:-0}";;
  *"/.local/bin/orca-offload' --revision")
    test "${HELPER_STATUS:-0}" = 0 || { echo "sh: orca-offload: not found" >&2; exit "$HELPER_STATUS"; }
    printf '%s\n' "${REMOTE_HELPER:-$THIS_REVISION}";;
  *HOME*) printf '%s' "${REMOTE_HOME:-/Users/test user}";;
  *) exit 99;;
esac
""")

    def fixture(self, name, body):
        script = self.root / name
        script.write_text("#!/bin/sh\n" + body + "\n")
        script.chmod(0o755)

    def doctor(self, target="worker@build", success=False, **env):
        result = subprocess.run(
            [BINARY, "doctor", target, "--json"],
            capture_output=True, text=True, env={**self.env, **env}, timeout=10,
        )
        self.assertEqual(result.returncode == 0, success, result.stderr)
        self.assertNotIn("sensitive-fixture", result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["ready"], success)
        return report, {c["check"]: c for c in report["checks"]}

    def test_ready_and_strictly_read_only(self):
        report, checks = self.doctor(success=True)
        self.assertEqual(report["remote_home"], "/Users/test user")
        self.assertIn("worker", checks["ssh"]["detail"])
        args = (self.root / "ssh-args").read_text().splitlines()
        for opt in ("BatchMode=yes", "StrictHostKeyChecking=yes", "UpdateHostKeys=no",
                    "ForwardAgent=no", "ClearAllForwardings=yes", "ControlMaster=no",
                    "ControlPath=none", "ForwardX11=no", "PermitLocalCommand=no", "-T", "--"):
            self.assertIn(opt, args)
        self.assertNotIn("destination_codex", checks)  # Agent is checked after workspace selection.

    def test_ssh_diagnoses_trust_auth_and_network(self):
        for diagnostic, code, expected in [
            ("debug1: Server host key: ssh-ed25519 SHA256:abcd\nHost key verification failed.",
             "unknown_host_key", "SHA256:abcd"),
            ("REMOTE HOST IDENTIFICATION HAS CHANGED!", "changed_host_key", "verify"),
            ("worker@build: Permission denied (publickey).", "authentication", "worker"),
            ("Could not resolve hostname build", "resolve", "alias"),
            ("Connection timed out", "unreachable", "network"),
        ]:
            with self.subTest(code=code):
                report, checks = self.doctor(SSH_ERROR=diagnostic)
                self.assertIsNone(report["remote_home"])
                ssh = checks["ssh"]
                self.assertEqual(ssh["code"], code)
                self.assertIn(expected, ssh["detail"] + ssh["next_step"])
                self.assertEqual(checks["destination_orca"]["status"], "skipped")
        self.assertNotIn("codex login status", (self.root / "ssh-args").read_text())

    def test_report_all_runtime_failures_together(self):
        _, checks = self.doctor(REMOTE_GIT="git version 2.30.9", SOURCE_GIT="oops",
                                REMOTE_ORCA='{"ok":true,"result":{"runtime":{"state":"stale_bootstrap","reachable":false}}}', CODEX_STATUS="1")
        for key in ("source_git", "destination_git", "destination_orca"):
            self.assertEqual(checks[key]["status"], "fail")
            self.assertTrue(checks[key]["next_step"])
        self.assertEqual(checks["source_orca"]["status"], "pass")
        self.assertEqual(checks["destination_git"]["code"], "git_version")
        self.assertEqual(checks["destination_orca"]["code"], "runtime_unavailable")
        self.assertNotIn("destination_codex", checks)

    def test_agent_login_is_checked_only_for_selected_agent(self):
        self.doctor(success=True, CODEX_STATUS="127")
        for agent, binary, refused in (("codex", "codex", "agent_login_required"),
                                       ("claude", "claude", "agent_login_required"),
                                       ("mistral-vibe", "vibe", "agent_unavailable")):
            for status, expected in ((0, "ok"), (1, refused), (127, "command_missing")):
                self.fixture(binary, f"echo sensitive-fixture >&2; exit {status}")
                reply = subprocess.run([BINARY, "_agent-doctor", agent], env=self.env,
                                       capture_output=True, text=True, check=True)
                check = json.loads(reply.stdout)
                self.assertEqual(check["agent"], agent)
                self.assertEqual(check["code"], expected)
                self.assertNotIn("sensitive-fixture", reply.stdout + reply.stderr)

    def test_destination_helper_is_probed_at_the_path_a_handoff_runs(self):
        _, checks = self.doctor(success=True)
        self.assertEqual(checks["destination_helper"]["code"], "ok")
        self.assertIn("'/Users/test user/.local/bin/orca-offload' --revision",
                      (self.root / "ssh-args").read_text().splitlines())
        for env, code in ((dict(HELPER_STATUS="127"), "helper_missing"),
                          (dict(REMOTE_HELPER="another-revision"), "helper_revision")):
            with self.subTest(code=code):
                _, checks = self.doctor(**env)
                helper = checks["destination_helper"]
                self.assertEqual((helper["status"], helper["code"]), ("fail", code))
                self.assertIn("orca-offload install-helpers worker@build", helper["next_step"])
                self.assertEqual(checks["destination_orca"]["status"], "pass")
        _, checks = self.doctor(REMOTE_HOME="relative/path")
        self.assertEqual(checks["destination_helper"]["status"], "skipped")
        _, checks = self.doctor(SSH_ERROR="Connection timed out")
        self.assertEqual(checks["destination_helper"]["status"], "skipped")

    def test_exit_255_is_a_lost_connection_only_when_ssh_itself_failed(self):
        base = (self.root / "ssh").read_text()
        # ssh passes a remote command's own 255 through and logs it at DEBUG1.
        self.fixture("ssh", base.split("\n", 1)[1].replace(
            "'orca status --json')", "'orca status --json') echo 'debug1: Exit status 255' >&2; exit 255;;\n  'unused')"))
        _, checks = self.doctor()
        self.assertEqual(checks["destination_orca"]["code"], "runtime_unavailable")
        self.fixture("ssh", base.split("\n", 1)[1].replace(
            "'orca status --json')", "'orca status --json') echo 'Connection reset by peer' >&2; exit 255;;\n  'unused')"))
        _, checks = self.doctor()
        self.assertEqual(checks["destination_orca"]["code"], "connection_lost")
        # A source command has no SSH session to lose.
        self.fixture("orca", "exit 255")
        _, checks = self.doctor()
        self.assertEqual(checks["source_orca"]["code"], "runtime_unavailable")

    def test_unavailable_home_blocks_setup(self):
        report, checks = self.doctor(REMOTE_HOME="relative/path")
        self.assertIsNone(report["remote_home"])
        self.assertEqual(checks["destination_home"]["code"], "home_unavailable")

    def test_invalid_destinations_do_not_invoke_ssh(self):
        for target in ("-oProxyCommand=bad", "orca://pair?code=secret", "local-test",
                       "user@build;echo", "one@two@three"):
            with self.subTest(target=target):
                _, checks = self.doctor(target)
                self.assertEqual(checks["ssh"]["code"], "invalid_target")
        self.assertFalse((self.root / "ssh-args").exists())

    @unittest.skipUnless(os.environ.get("OFFLOAD_CI_SSH_HOST"), "requires loopback SSH")
    def test_loopback_real_key_and_account(self):
        target = os.environ["OFFLOAD_CI_SSH_HOST"]
        ssh = shlex.quote(shutil.which("ssh"))
        self.fixture("ssh", f'exec {ssh} "$@"')
        result = subprocess.run(
            [BINARY, "doctor", target, "--json"], capture_output=True, text=True,
            env=self.env, timeout=30,
        )
        report = json.loads(result.stdout)
        checks = {c["check"]: c for c in report["checks"]}
        self.assertEqual(checks["ssh"]["status"], "pass", checks["ssh"])
        self.assertEqual(checks["destination_git"]["status"], "pass")
        self.assertTrue(Path(report["remote_home"]).is_absolute())

        empty_hosts = self.root / "no-known-hosts"
        empty_hosts.touch()
        self.fixture("ssh", f'exec {ssh} -o UserKnownHostsFile={shlex.quote(str(empty_hosts))} '
                     '-o GlobalKnownHostsFile=/dev/null "$@"')
        _, checks = self.doctor(target)
        self.assertEqual(checks["ssh"]["code"], "unknown_host_key")
        self.assertIn("SHA256:", checks["ssh"]["detail"])
        self.assertEqual(empty_hosts.read_bytes(), b"")
