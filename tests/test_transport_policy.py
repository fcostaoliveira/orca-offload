"""Benign argument/configuration tests; no remote host or installed helper is used."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import unittest
from unittest.mock import patch

import offload
import test_offload


POLICY = ("BatchMode=yes", "StrictHostKeyChecking=yes", "UpdateHostKeys=no",
          "ControlMaster=no", "ControlPath=none", "ClearAllForwardings=yes",
          "ForwardAgent=no", "ForwardX11=no", "PermitLocalCommand=no")


class ReferencePolicyTests(unittest.TestCase):
    def test_examples_select_native_receiver(self):
        root = Path(__file__).resolve().parents[1]
        for name in ("config.example.json", "config.native.example.json"):
            config = json.loads((root / name).read_text())
            self.assertIn("remote_binary", config)
            self.assertNotIn("remote_script", config)

    def test_reference_ssh_arguments_and_local_fixture(self):
        config = {"ssh_host": "builder", "remote_script": "/fixture/helper with spaces.py"}
        with patch.object(offload, "run", return_value=b"ok") as run:
            self.assertEqual(offload.remote(config, "_probe", data=b"test"), b"ok")
            args = run.call_args.args
            for option in POLICY:
                self.assertIn(option, args)
            self.assertIn("-T", args)
            self.assertEqual(args[-2], "builder")
            self.assertEqual(args[-3], "--")
            self.assertEqual(shlex.split(args[-1]), ["python3", config["remote_script"], "_probe"])
            config["ssh_host"] = "local-test"
            offload.remote(config, "_probe")
            self.assertEqual(run.call_args.args, ("python3", config["remote_script"], "_probe"))


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires native helper")
class NativeTransportPolicyTests(unittest.TestCase):
    setUp = test_offload.OffloadTests.setUp
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    write_config = test_offload.OffloadTests.write_config

    def capture_ssh(self, host):
        script = self.root / "ssh"
        script.write_text("#!/usr/bin/env python3\nimport json, os, sys\n"
                          "from pathlib import Path\n"
                          "Path(os.environ['OFFLOAD_FIXTURE'], 'ssh-args').write_text(json.dumps(sys.argv[1:]))\n"
                          "sys.exit(1)\n")
        script.chmod(0o700)
        config = json.loads(self.config.read_text())
        config["ssh_host"] = host
        self.config.write_text(json.dumps(config))
        return self.cli("preview", self.config, success=False)

    def test_invalid_ssh_hosts_fail_before_invocation(self):
        for host in ("", " ", "-option", "one@two@three", "host name", "name\nline", "user@", "[broken]"):
            with self.subTest(host=host):
                reply = self.capture_ssh(host)
                self.assertIn(b"invalid ssh_host", reply.stderr)
                self.assertFalse((self.root / "ssh-args").exists())

    def test_valid_alias_account_ipv6_and_pinned_connection_options(self):
        for host in ("build-alias", "worker@build.example.test", "worker@[::1]", "::1"):
            with self.subTest(host=host):
                self.capture_ssh(host)
                args = json.loads((self.root / "ssh-args").read_text())
                for option in POLICY:
                    self.assertIn(option, args)
                self.assertIn("-T", args)
                self.assertEqual(args[-3:-1], ["--", host])
                self.assertNotIn("-F", args)

    @unittest.skipUnless(shutil.which("ssh"), "requires OpenSSH config inspection")
    def test_effective_policy_preserves_user_identity_and_routing(self):
        self.capture_ssh("fixture-alias")
        args = json.loads((self.root / "ssh-args").read_text())
        config = self.root / "ssh-config"
        config.write_text("Host fixture-alias\n"
                          "  HostName fixture.example.test\n  User fixture-user\n  Port 2222\n"
                          "  IdentityFile /fixture/identity\n  ProxyJump fixture-jump\n"
                          "  ControlMaster auto\n  ControlPath /fixture/control\n"
                          "  ForwardAgent yes\n  ForwardX11 yes\n  RequestTTY force\n"
                          "  StrictHostKeyChecking accept-new\n  UpdateHostKeys yes\n"
                          "  LocalForward 9876 localhost:9876\n")
        # -G only prints effective config; it does not connect or execute a proxy.
        result = subprocess.run([shutil.which("ssh"), "-G", "-F", str(config), *args[:-1]],
                                capture_output=True, text=True, check=True, timeout=5)
        settings = dict(line.split(" ", 1) for line in result.stdout.splitlines())
        for key, value in {"hostname": "fixture.example.test", "user": "fixture-user", "port": "2222",
                           "identityfile": "/fixture/identity", "proxyjump": "fixture-jump",
                           "controlmaster": "false", "forwardagent": "no", "forwardx11": "no",
                           "stricthostkeychecking": "true", "updatehostkeys": "false",
                           "clearallforwardings": "yes", "requesttty": "false"}.items():
            self.assertEqual(settings[key], value, key)
        self.assertEqual(settings.get("controlpath", "none"), "none")
        self.assertNotIn("localforward", settings)

    def test_local_test_config_remains_available(self):
        config = json.loads(self.config.read_text())
        config["ssh_host"] = "local-test"
        self.config.write_text(json.dumps(config))
        self.assertIn(b"Batch:", self.cli("preview", self.config).stdout)


if __name__ == "__main__":
    unittest.main()
