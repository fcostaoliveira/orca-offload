"""Exercise the Mobile setup command against Orca's newline-delimited Unix RPC."""
import errno
import json
import os
from pathlib import Path
import socketserver
import subprocess
import tempfile
import threading
import unittest


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires native helper")
class Mobile(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.cli_path = str(Path(os.environ["OFFLOAD_TEST_BINARY"]).resolve())
        self.env = dict(os.environ, HOME=tmp.name, ORCA_USER_DATA_PATH=tmp.name)
        self.commands = [{"id": "keep-user-command", "label": "My command"}]
        self.requests = []
        self.refuse = None
        self.reply_id = None

    def cli(self, *args, ok=True):
        r = subprocess.run([self.cli_path, *args], env=self.env, text=True,
                           capture_output=True, timeout=10)
        self.assertEqual(ok, r.returncode == 0, r.stderr)
        return r

    def serve(self):
        fixture = self

        class Rpc(socketserver.StreamRequestHandler):
            def handle(self):
                request = json.loads(self.rfile.readline())
                fixture.requests.append(request)
                response = {"id": fixture.reply_id or request["id"],
                            "_meta": {"runtimeId": "runtime"}, "ok": True}
                if request["authToken"] != "test-only":
                    response["ok"] = False
                elif request["method"] == "settings.updateTerminalQuickCommands":
                    change = request["params"]["mutation"]
                    command = change["command"]
                    if command["id"] == fixture.refuse or change["type"] != "upsert":
                        response["ok"] = False
                    else:
                        fixture.commands[:] = [c for c in fixture.commands
                                               if c["id"] != command["id"]]
                        fixture.commands.append(command)
                elif request["method"] != "settings.getTerminalQuickCommands":
                    response["ok"] = False
                response["result"] = {"terminalQuickCommands": fixture.commands}
                self.wfile.write(b'{"_keepalive":true}\n')
                self.wfile.write(json.dumps(response).encode() + b"\n")

        path = str(self.home / "orca.sock")
        try:
            server = socketserver.UnixStreamServer(path, Rpc)
        except PermissionError as exc:
            if exc.errno == errno.EPERM and not os.environ.get("CI"):
                self.skipTest("this executor prohibits Unix sockets")
            raise
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        p = self.home / "orca-runtime.json"
        p.write_text(json.dumps({"transports": [{"kind": "unix", "endpoint": path}],
                                 "runtimeId": "runtime", "authToken": "test-only"}))
        p.chmod(0o600)

    def test_actions_and_idempotent_install(self):
        self.serve()
        actions = json.loads(self.cli("mobile-actions", "--json").stdout)
        self.assertEqual([a["label"] for a in actions], ["Preview", "Offload selected", "Status", "Review checkpoints", "Offload this workspace"])
        self.assertEqual([a["command"] for a in actions], [
            f"'{self.home}/.local/bin/orca-offload' _quick '{self.home}/.orca-offload/executables.json' {sub}"
            for sub in ("setup", "start-selected", "status", "review", "offload-here")
        ])
        self.assertTrue(all(a["appendEnter"] for a in actions))
        self.cli("mobile-actions", "--install")
        self.assertEqual(self.commands[1:], actions)
        self.cli("mobile-actions", "--install")
        self.assertEqual(len(self.requests), 7)
        self.assertEqual(self.commands[0]["id"], "keep-user-command")

    def test_partial_install_retries_missing_actions(self):
        self.serve()
        self.refuse = "orca-offload-start"
        self.assertIn("manually", self.cli("mobile-actions", "--install", ok=False).stderr)
        self.assertEqual(len(self.commands), 2)
        self.refuse = None
        self.cli("mobile-actions", "--install")
        self.assertEqual(len(self.commands), 6)

    def test_wrong_response_id_and_insecure_metadata(self):
        self.serve()
        self.reply_id = "previous-request"
        self.cli("mobile-actions", "--install", ok=False)
        self.assertEqual(len(self.requests), 1)
        (self.home / "orca-runtime.json").chmod(0o644)
        self.cli("mobile-actions", "--install", ok=False)
        self.assertEqual(len(self.requests), 1)

    def test_manual_setup_available_offline(self):
        output = self.cli("mobile-actions").stdout
        for phrase in ("Preview", "Terminal Command", "Offload selected", "Status"):
            self.assertIn(phrase, output)
        self.cli("mobile-actions", "--unknown", ok=False)

    def test_destination_link_uses_bound_phone_identity_only_after_launch(self):
        batch_id = "a" * 32
        item = "b" * 32
        batch = self.home / ".orca-offload" / "batches" / batch_id
        (batch / item).mkdir(parents=True)
        (batch / "config.json").write_text(json.dumps(
            {"ssh_host": "my-server", "workspaces": [{"id": item, "source": "/src"}]}))
        path = batch / item / "state.json"
        receipt = {"phase": "launched", "workspace": "offload-123",
                   "worktree_id": "repo::/src/%?# a"}
        path.write_text(json.dumps(receipt))

        def row():
            return json.loads(self.cli("status", batch_id, "--json").stdout)["workspaces"][0]

        self.assertNotIn("url", row()["destination"])
        self.assertIn("offload-123", row()["destination"]["open_in_mobile"])
        self.cli("mobile-host", "my-server", "my-server", ok=False)
        self.cli("mobile-host", "my-server", "host-123456789")
        self.assertEqual(row()["destination"]["url"],
                         "orca://h/host-123456789/session/repo%3A%3A%2Fsrc%2F%25%3F%23%20a")
        del receipt["worktree_id"]
        path.write_text(json.dumps(receipt))
        self.assertNotIn("url", row()["destination"])
        path.write_text(json.dumps(dict(receipt, phase="queued")))
        self.assertNotIn("destination", row())
