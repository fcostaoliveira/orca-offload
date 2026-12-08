"""Paired transport through actual receiver processes, files and Git; no SSH."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import unittest
import uuid

import test_offload
import test_picker

DRIVER = Path(__file__).with_name("pairing_driver.mjs").resolve()
RECEIVER = DRIVER.parent.parent / "receiver"


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires native helper")
class PairingTests(unittest.TestCase):
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    start = test_offload.OffloadTests.start
    wait = test_offload.OffloadTests.wait
    write_config = test_offload.OffloadTests.write_config

    def setUp(self):
        test_picker.PickerTests.setUp(self)
        (self.root / "orca.json").write_text(json.dumps(self.settings))
        helper = self.server_home / ".local/bin/orca-offload"
        helper.parent.mkdir(parents=True)
        helper.symlink_to(self.server)
        original = self.orca.read_text()
        self.orca.write_text(original.replace("def main():", f'''def main():
    if command == ("host", "list"):
        return {{"hosts":[{{"kind":"environment","id":"env-fixture","name":"Mac mini"}}]}}
    if arguments[0] == "status":
        return {{"runtime":{{"state":"ready","reachable":True}}}}
    if arguments[:3] == ["plugin", "dev", "request"]:
        assert option("--environment") == "env-fixture", arguments
        assert arguments[3] == {str(RECEIVER)!r}, arguments
        assert arguments[4] == "offload.rpc", arguments
        if (fixture / "disconnect").exists():
            sys.exit("Paired server disconnected")
        data = json.loads(option("--data"))
        env = dict(os.environ, HOME={str(self.server_home)!r}, ORCA_CLI_COMMAND={str(self.orca)!r})
        result = subprocess.run(["node", {str(DRIVER)!r}], input=json.dumps(data),
                                capture_output=True, text=True, env=env, timeout=10)
        if data["op"] == "run" and (fixture / "lose-paired-reply").exists() and (
                not (fixture / "lose-paired-reply").read_text() or
                (fixture / "lose-paired-reply").read_text() == data["args"][0]):
            (fixture / "lose-paired-reply").unlink()
            sys.exit("Simulated lost paired acknowledgement")
        if result.returncode:
            sys.exit(result.stdout + result.stderr)
        return json.loads(result.stdout)["result"]
'''))
        self.config.write_text(json.dumps(self.paired(workspaces=[self.item])))
        self.env["PATH"] = str(self.root) + os.pathsep + self.env["PATH"]
        for executable, text in [("ssh", "echo Unexpected SSH >&2; exit 99"),
                                 ("codex", "exit 0")]:
            p = self.root / executable
            p.write_text("#!/bin/sh\n" + text + "\n")
            p.chmod(0o700)

    def paired(self, **extra):
        return dict(orca_environment="env-fixture", orca_receiver=str(RECEIVER), **extra)

    def request(self, request, success=True):
        env = dict(self.env, HOME=str(self.server_home), ORCA_CLI_COMMAND=str(self.orca))
        r = subprocess.run(["node", str(DRIVER)], env=env,
                           input=json.dumps(dict(protocol=1, **request)),
                           text=True, capture_output=True, timeout=10)
        self.assertEqual(r.returncode == 0, success, r.stdout + r.stderr)
        return json.loads(r.stdout)

    def poll(self, job):
        for _ in range(200):
            result = self.request(dict(op="poll", id=job))["result"]["result"]
            if result["done"]:
                return result
            time.sleep(.05)
        self.fail("Receiver job did not complete")

    def upload(self, payload):
        uid = uuid.uuid4().hex
        self.request(dict(op="begin", id=uid, size=len(payload), sha256=hashlib.sha256(payload).hexdigest()))
        for offset in range(0, len(payload), 32768):
            self.request(dict(op="chunk", id=uid, offset=offset, hex=payload[offset:offset+32768].hex()))
        self.request(dict(op="seal", id=uid))
        return uid

    def test_only_saved_host_ids_can_be_queued(self):
        config = self.paired(workspaces=[self.item])
        config["orca_environment"] = "fixture-unsaved-value"
        self.config.write_text(json.dumps(config))
        result = self.cli("start", self.config, success=False)
        self.assertIn(b"saved Orca environment ID", result.stderr)
        self.assertNotIn(b"fixture-unsaved-value", result.stderr)
        self.assertFalse((self.client_home / ".orca-offload/batches").exists())

    def test_pair_pins_id_checks_revision_and_invalidates_selection(self):
        state = self.client_home / ".orca-offload"
        state.mkdir()
        (state / "selected.json").write_text("{}")
        self.cli("pair", "Mac mini", RECEIVER)
        saved = json.loads((state / "paired-destination.json").read_text())
        self.assertEqual(saved, self.paired())
        self.assertFalse((state / "selected.json").exists())
        (state / "selected.json").write_text("{}")
        self.cli("pair", "--clear")
        self.assertFalse((state / "paired-destination.json").exists())
        self.assertFalse((state / "selected.json").exists())

    def test_pair_doctor_clears_remote_routing_before_calling_destination_cli(self):
        original = self.orca.read_text()
        self.orca.write_text(original.replace('if arguments[0] == "status":', '''if arguments[0] == "status":
        if os.environ.get("ORCA_ENVIRONMENT"):
            sys.exit("Unknown environment: " + os.environ["ORCA_ENVIRONMENT"])
        if os.environ.get("ORCA_PAIRING_CODE") or os.environ.get("ORCA_REMOTE_PAIRING"):
            sys.exit("Unexpected remote routing")'''))
        # Contaminate only the receiver's environment, not the source CLI route.
        text = self.orca.read_text()
        self.orca.write_text(text.replace('result = subprocess.run(["node",', '''env.update(ORCA_ENVIRONMENT="another-host", ORCA_PAIRING_CODE="secret",
                   ORCA_REMOTE_PAIRING="secret")
        result = subprocess.run(["node",'''))
        self.cli("pair", "Mac mini", RECEIVER)
        saved = json.loads((self.client_home / ".orca-offload/paired-destination.json").read_text())
        self.assertEqual(saved, self.paired())

    def test_paired_restore_preserves_index_and_launches_once(self):
        batch = self.start()
        records = self.wait(batch, lambda rows: any(row.get("error") or row["phase"] == "launched" for row in rows))
        record = next(iter(records.values()))
        self.assertEqual(record["phase"], "launched", record)
        root = Path(record["path"])
        self.assertEqual((root / "story").read_text(), "unstaged\n")
        self.assertEqual(self.git(root, "show", ":story"), b"staged\n")
        self.assertEqual((root / "binary").read_bytes(), (self.source / "binary").read_bytes())
        self.assertEqual((root / "selected file").read_text(), "transfer me")
        status = json.loads(self.cli("status", batch.name, "--json").stdout)
        self.assertEqual(status["workspaces"][0]["destination"]["orca_environment"], "env-fixture")
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)

    def test_paired_claude_preview_and_handoff_without_codex_login(self):
        self.settings.update(agentIdentity="claude", omitVerdict=True)
        (self.root / "orca.json").write_text(json.dumps(self.settings))
        (self.root / "codex").write_text("#!/bin/sh\nexit 127\n")
        self.item["agent"] = "claude"
        self.config.write_text(json.dumps(self.paired(workspaces=[self.item])))
        self.cli("pair", "Mac mini", RECEIVER)
        self.cli("preview", self.config)
        self.assertFalse((self.root / "sent").exists())
        batch = self.start()
        rows = self.wait(batch, lambda rows: any(r.get("error") or r["phase"] == "launched" for r in rows))
        self.assertEqual(next(iter(rows.values()))["phase"], "launched", rows)
        self.assertEqual((self.root / "launched-agents").read_text().splitlines(), ["claude"])

    def test_mobile_preview_then_start_selected_uses_saved_pairing(self):
        self.cli("pair", "Mac mini", RECEIVER)
        self.cli("doctor", "--paired", "--json")
        preview = self.cli("setup", payload=b"1\n\n")
        self.assertIn(b"Preview complete", preview.stdout)
        self.assertFalse((self.root / "closed").exists())
        self.assertFalse((self.root / "launches").exists())
        saved = json.loads((self.client_home / ".config/orca-offload/config.json").read_text())
        self.assertEqual(saved["orca_environment"], "env-fixture")
        self.assertEqual(saved["workspaces"][0]["include_untracked"], [])
        batch_id = self.cli("start-selected").stdout.decode().split()[-1]
        batch = self.client_home / ".orca-offload/batches" / batch_id
        rows = self.wait(batch, lambda rows: any(row.get("error") or row["phase"] == "launched" for row in rows))
        record = next(iter(rows.values()))
        self.assertEqual(record["phase"], "launched", record)
        self.cli("start-selected", success=False)

    def test_revision_mismatch_does_not_save_pairing(self):
        text = self.server.read_text()
        text = text.replace("import os, runpy, sys", "import os, runpy, sys\n"
                            "if sys.argv[1:] == ['_paired-doctor']:\n"
                            " print('{\"revision\":\"different\",\"checks\":[]}'); sys.exit(0)")
        self.server.write_text(text)
        result = self.cli("pair", "Mac mini", RECEIVER, success=False)
        self.assertIn(b"differs from this build", result.stdout)
        self.assertFalse((self.client_home / ".orca-offload/paired-destination.json").exists())

    def test_disconnected_pair_never_falls_back_or_closes_source(self):
        (self.root / "disconnect").touch()
        batch = self.start()
        rows = self.wait(batch, lambda rows: any(row.get("error") for row in rows))
        self.assertIn("no SSH fallback", next(iter(rows.values()))["error"])
        self.assertFalse((self.root / "closed").exists())

    def test_mixed_and_token_configuration_refused(self):
        for config in [self.paired(ssh_host="localhost"),
                       dict(self.paired(), orca_environment="local"),
                       dict(self.paired(), orca_environment="orca://pair?secret=x")]:
            config["workspaces"] = [self.item]
            self.config.write_text(json.dumps(config))
            self.cli("start", self.config, success=False)
        self.assertFalse((self.root / "closed").exists())

    def test_chunks_validate_order_duplicates_and_digest(self):
        uid = uuid.uuid4().hex
        self.request(dict(op="begin", id=uid, size=4, sha256=hashlib.sha256(b"abcd").hexdigest()))
        self.request(dict(op="chunk", id=uid, offset=1, hex=b"ab".hex()), success=False)
        chunk = dict(op="chunk", id=uid, offset=0, hex=b"ab".hex())
        self.request(chunk)
        self.request(chunk)
        self.request(dict(chunk, hex=b"zz".hex()), success=False)
        self.request(dict(op="seal", id=uid), success=False)
        self.request(dict(op="chunk", id=uid, offset=2, hex=b"cd".hex()))
        self.request(dict(op="seal", id=uid))
        self.request(dict(op="seal", id=uid))
        self.request(chunk, success=False)

    def test_receiver_rejects_shell_path_traversal_and_oversize(self):
        for request in [dict(op="begin", id="../escape", size=0, sha256="0"*64),
                        dict(op="begin", id=uuid.uuid4().hex, size=512*1024*1024+1, sha256="0"*64),
                        dict(op="run", id=uuid.uuid4().hex, args=["sh", "-c", "touch /tmp/unsafe"]),
                        dict(op="run", id=uuid.uuid4().hex, args=["start", "config.json"]),
                        dict(op="run", id=uuid.uuid4().hex, args=["--revision"], upload="../escape")]:
            self.request(request, success=False)

    def test_upload_checksum_and_reserved_quota_are_enforced(self):
        uid = uuid.uuid4().hex
        self.request(dict(op="begin", id=uid, size=4, sha256=hashlib.sha256(b"abcd").hexdigest()))
        self.request(dict(op="chunk", id=uid, offset=0, hex=b"xxxx".hex()))
        self.request(dict(op="seal", id=uid), success=False)
        self.request(dict(op="run", id=uuid.uuid4().hex, args=["_probe"], upload=uid), success=False)
        # Metadata and results share the quota with declared upload bytes.
        for size, succeeds in [(512*1024*1024, True), (512*1024*1024-4, False)]:
            self.request(dict(op="begin", id=uuid.uuid4().hex, size=size, sha256="0"*64), success=succeeds)

    def test_detached_result_survives_worker_exit_and_run_replay(self):
        uid = self.upload(b"payload" * 10000)
        job = uuid.uuid4().hex
        request = dict(op="run", id=job, args=["_probe"], upload=uid)
        self.request(request)
        self.request(request)  # new driver process; no worker memory survives
        result = self.poll(job)
        self.assertTrue(result["ok"], result)
        self.assertEqual(int(result["stdout"]), 70000)
        self.request(dict(op="release", id=job))
        self.request(request)  # upload deleted, receipt still prevents relaunch
        self.assertEqual(self.poll(job), dict(done=True, ok=True, released=True))
        self.request(dict(request, args=["_receive", "a"*32, "fixture", str(self.repo), "0"*64]), success=False)

    def test_lost_job_ack_reports_uncertainty_without_resubmission(self):
        (self.root / "lose-paired-reply").touch()
        batch = self.start()
        rows = self.wait(batch, lambda rows: any(row.get("error") for row in rows))
        self.assertIn("may have started", next(iter(rows.values()))["error"])
        self.assertFalse((self.root / "closed").exists())
        jobs = self.server_home / ".orca-offload/paired/jobs"
        self.assertEqual(len(list(jobs.iterdir())), 1)
        self.poll(next(jobs.iterdir()).name)

    def test_lost_receive_ack_then_retry_does_not_launch_twice(self):
        (self.root / "lose-paired-reply").write_text("_receive")
        batch = self.start()
        rows = self.wait(batch, lambda rows: any(row.get("error") for row in rows))
        self.assertIn("may have started", next(iter(rows.values()))["error"])
        jobs = self.server_home / ".orca-offload/paired/jobs"
        receives = [j for j in jobs.iterdir() if json.loads((j / "request.json").read_text())["args"][0] == "_receive"]
        self.assertEqual(len(receives), 1)
        self.assertTrue(self.poll(receives[0].name)["ok"])
        self.cli("retry", batch.name)
        self.wait(batch, lambda rows: any(row["phase"] == "launched" for row in rows))
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)
