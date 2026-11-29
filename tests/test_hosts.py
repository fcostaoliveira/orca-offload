"""Exercise destination discovery through the installed CLI before a config exists."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires native helper")
class Hosts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.hosts = self.home / "inventory"
        self.orca = self.home / "orca"
        self.orca.write_text(
            '#!/bin/sh\ntest "$*" = "host list --json" || exit 1\ncat "$INVENTORY"\n'
        )
        self.orca.chmod(0o755)
        ssh = self.home / "ssh"
        ssh.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$@" >> "$HOME/ssh.log"\n'
            'case " $* " in *" denied "*) echo "Permission denied" >&2; exit 255;; esac\n'
            'echo builder\n'
        )
        ssh.chmod(0o755)
        self.env = dict(os.environ, HOME=str(self.home), ORCA_BIN=str(self.orca),
                        INVENTORY=str(self.hosts), PATH=f'{self.home}:{os.environ["PATH"]}')
        self.inventory([
            {"kind": "local", "id": "local", "name": "this machine"},
            {"kind": "ssh", "id": "a", "name": "Lab", "connected": True},
            {"kind": "environment", "id": "a", "name": "Lab"},
        ])

    def inventory(self, hosts):
        self.hosts.write_text(json.dumps({"ok": True, "result": {"hosts": hosts}}))

    def cli(self, *args, input_text="", success=True):
        run = subprocess.run([self.env["OFFLOAD_TEST_BINARY"], "hosts", *args],
                             input=input_text, env=self.env, capture_output=True,
                             text=True, timeout=15)
        self.assertEqual(run.returncode == 0, success, run.stderr)
        return run

    def rows(self):
        return json.loads(self.cli("--json").stdout)["hosts"]

    def test_same_name_distinct_ids_and_an_orca_connection_needs_a_mapping(self):
        rows = self.rows()
        self.assertEqual([row["id"] for row in rows], ["ssh:a", "environment:a"])
        self.assertEqual([row["ssh"]["code"] for row in rows], ["missing_mapping"] * 2)
        self.assertFalse((self.home / "ssh.log").exists())
        self.cli("map", "environment:a", "builder@build-server")
        rows = self.rows()
        self.assertEqual(rows[0]["ssh"]["code"], "missing_mapping")
        self.assertEqual(rows[1]["ssh"]["code"], "ok")
        self.assertEqual(self.cli("pick", input_text="2\n").stdout.strip(), "builder@build-server")
        argv = (self.home / "ssh.log").read_text().splitlines()
        self.assertIn("StrictHostKeyChecking=yes", argv)
        self.assertIn("BatchMode=yes", argv)
        self.assertNotIn("Lab", argv)

    def test_unique_exact_ssh_alias_can_be_selected_and_pinned(self):
        config_dir = self.home / ".ssh"
        config_dir.mkdir()
        (config_dir / "config").write_text("Host *\n  User test\nHost lab\n  HostName linux.example\n")
        self.inventory([{"kind": "ssh", "id": "x", "name": "lab"},
                        {"kind": "environment", "id": "y", "name": "server"}])
        host, server = self.rows()
        self.assertEqual(host["ssh"]["code"], "ok")
        self.assertEqual(host["suggested_ssh_host"], "lab")
        self.assertNotIn("ssh_host", host)
        self.assertEqual(server["ssh"]["code"], "missing_mapping")
        pick = self.cli("pick", input_text="1\n\n")
        self.assertIn("Confirm SSH target", pick.stderr)
        self.assertEqual(pick.stdout.strip(), "lab")
        self.assertEqual(self.rows()[0]["ssh_host"], "lab")

    def test_display_name_collision_cannot_suggest_an_alias(self):
        config_dir = self.home / ".ssh"
        config_dir.mkdir()
        (config_dir / "config").write_text("Host Lab\n")
        self.assertTrue(all(row["ssh"]["code"] == "missing_mapping" for row in self.rows()))
        self.assertFalse((self.home / "ssh.log").exists())

    def test_mobile_only_host_can_be_selected_after_inventory_failure(self):
        self.hosts.write_text("unexpected Orca reply")
        listing = json.loads(self.cli("--json").stdout)
        self.assertIn("orca host list", listing["discovery_warning"])
        pick = self.cli("pick", input_text="m\nHome Linux\nbuilder@home-linux\n")
        self.assertIn("My host is missing", pick.stderr)
        self.assertEqual(pick.stdout.strip(), "builder@home-linux")
        self.assertEqual(self.rows()[0]["kind"], "phone")
        self.assertEqual(self.cli("pick", input_text="1\n").stdout.strip(), "builder@home-linux")

    def test_failed_ssh_can_be_corrected_from_same_picker(self):
        output = self.cli("pick", input_text="2\ndenied\n2\nworking\n")
        self.assertIn("rejected", output.stderr)
        self.assertEqual(output.stdout.strip(), "working")
        self.assertEqual(self.rows()[1]["ssh_host"], "working")

    def test_removed_pairing_disappears_and_local_test_is_refused(self):
        self.cli("map", "environment:a", "working")
        self.inventory([])
        self.assertEqual(self.rows(), [])
        self.cli("add", "invalid host", "local-test", success=False)
        self.assertEqual(self.rows(), [])
        self.cli("pick", input_text="", success=False)

    def test_invalid_destination_is_never_saved_or_executed(self):
        self.cli("add", "Invalid", "-oProxyCommand=false", success=False)
        self.assertFalse((self.home / "ssh.log").exists())
        self.assertFalse((self.home / ".orca-offload" / "hosts.json").exists())
