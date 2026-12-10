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
            'test -e "$HOME/ssh-down" && { echo "Connection refused" >&2; exit 255; }\n'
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

    def saved(self):
        return json.loads((self.home / ".orca-offload" / "hosts.json").read_text())

    def test_failed_map_leaves_saved_mappings_unchanged(self):
        failed = self.cli("map", "environment:a", "denied", success=False)
        self.assertIn("not saved", failed.stderr)
        self.assertFalse((self.home / ".orca-offload" / "hosts.json").exists())
        self.cli("map", "environment:a", "working")
        before = self.saved()
        self.assertEqual(before["environment:a"], {"name": "Lab", "ssh_host": "working", "verified": True})
        self.cli("map", "environment:a", "denied", success=False)
        self.assertEqual(self.saved(), before)

    def test_target_saved_while_unreachable_is_never_picked_without_confirmation(self):
        down = self.home / "ssh-down"
        down.touch()
        added = self.cli("add", "Home Linux", "builder@typo", success=False)
        self.assertIn("unverified", added.stderr)
        reply = json.loads(added.stdout)
        self.assertEqual((reply["saved"], reply["verified"]), (True, False))
        self.assertEqual(self.saved()[reply["id"]]["verified"], False)
        # The mistyped target now resolves to some reachable, authorized host.
        down.unlink()
        row = self.rows()[2]
        self.assertEqual((row["ssh"]["code"], row["verified"]), ("ok", False))
        listing = self.cli()
        self.assertIn("saved without a passing check", listing.stderr)
        unconfirmed = self.cli("pick", input_text="3\n", success=False)
        self.assertEqual(unconfirmed.stdout, "")
        self.assertIn("Confirm SSH target for Home Linux", unconfirmed.stderr)
        self.assertEqual(self.saved()[reply["id"]]["verified"], False)
        confirmed = self.cli("pick", input_text="3\n\n")
        self.assertEqual(confirmed.stdout.strip(), "builder@typo")
        self.assertEqual(self.saved()[reply["id"]]["verified"], True)
        self.assertEqual(self.cli("pick", input_text="3\n").stdout.strip(), "builder@typo")

    def test_failed_retry_in_picker_keeps_a_verified_target(self):
        self.cli("map", "environment:a", "working")
        (self.home / "ssh-down").touch()
        retry = self.cli("pick", input_text="2\nreplacement\n", success=False)
        self.assertNotIn("Saved as unverified", retry.stderr)
        self.assertEqual(self.saved(), {"environment:a": {"name": "Lab", "ssh_host": "working", "verified": True}})
        # With nothing verified to protect, the entry is kept for a retry.
        retry = self.cli("pick", input_text="m\nPhone\nbuilder@phone\n", success=False)
        self.assertIn("Saved as unverified", retry.stderr)
        phone, = [m for k, m in self.saved().items() if k.startswith("phone:")]
        self.assertEqual(phone, {"name": "Phone", "ssh_host": "builder@phone", "verified": False})

    def test_mapping_saved_before_verification_was_recorded_needs_confirmation(self):
        state = self.home / ".orca-offload"
        state.mkdir(mode=0o700)
        (state / "hosts.json").write_text(json.dumps({"environment:a": {"name": "Lab", "ssh_host": "builder"}}))
        self.assertIs(self.rows()[1]["verified"], False)
        pick = self.cli("pick", input_text="2\n\n")
        self.assertIn("Confirm SSH target", pick.stderr)
        self.assertEqual(pick.stdout.strip(), "builder")
        self.assertIs(self.saved()["environment:a"]["verified"], True)

    def test_listing_strips_control_characters_from_saved_targets(self):
        state = self.home / ".orca-offload"
        state.mkdir(mode=0o700)
        (state / "hosts.json").write_text(json.dumps(
            {"environment:a": {"name": "Lab", "ssh_host": "\u001b[31mbuilder\u0007"}}))
        listing = self.cli().stderr
        self.assertNotIn("\x1b", listing)
        self.assertNotIn("\x07", listing)
        self.assertIn("[31mbuilder", listing)
