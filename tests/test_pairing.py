"""Paired transport through actual receiver processes, files and Git; no SSH."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
import unittest
import uuid

import test_offload
import test_picker

DRIVER = Path(__file__).with_name("pairing_driver.mjs").resolve()
RECEIVER = DRIVER.parent.parent / "receiver"

def read_exact(sock, count):
    data = bytearray()
    while len(data) < count:
        fragment = sock.recv(count - len(data))
        if not fragment:
            raise EOFError("unexpected socket EOF in fixture")
        data.extend(fragment)
    return data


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
        self.env["ORCA_OFFLOAD_NO_DIRECT"] = "1"
        (self.root / "orca.json").write_text(json.dumps(self.settings))
        helper = self.server_home / ".local/bin/orca-offload"
        helper.parent.mkdir(parents=True)
        helper.symlink_to(self.server)
        original = self.orca.read_text()
        self.orca.write_text(original.replace("def main():", f'''def main():
    if command == ("host", "list"):
        return {{"hosts":[{{"kind":"environment","id":"env-fixture","name":"Mac mini"}}]}}
    if arguments[:2] in (["terminal", "create"], ["plugin", "dev"]) and "--environment" in arguments \
            and arguments[2:3] != ["request"]:
        with (fixture / "orca-calls").open("a") as calls:
            print(" ".join(arguments), file=calls)
    if arguments[0] == "status":
        if "--environment" in arguments and (fixture / "offline").exists():
            print(json.dumps({{"id":"local","ok":False,"error":{{"code":"remote_runtime_unavailable",
                "message":"Could not connect to the remote Orca runtime: the host did not answer."}}}}))
            sys.exit(1)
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

    def test_follow_receiver_request_budget_per_job_kind(self):
        from paired_job_profile import profile_follow
        self.before_request('''        if data.get("args", [None])[0] == "_receive":
            assert "releaseInline" not in data
''')
        # Force Preview's probe off the inline path in this test. The benchmark
        # keeps the actual source wait and always reports the raw call counts.
        self.expire_run_wait("_probe")
        counts, timeout_calls = profile_follow(self)
        # Includes both uploads. The detached checkpoint and transfer workers
        # can each start with one ordinary run before discovering jobWait.
        limits = {"capacity": 2, "_paired-doctor": 1, "_repos": 1, "_probe": 4,
                  "_agent-doctor": 5, "_base": 4, "_receive": 5}
        self.assertIn("_receive", counts)
        for kind, ops in counts.items():
            self.assertLessEqual(sum(ops.values()), limits[kind] + timeout_calls[kind], (kind, ops, timeout_calls))
        self.assertEqual(counts["_receive"]["release"], 1)
        self.assertEqual(sum(counts[kind]["pull"] for kind in ("_probe", "_receive")), 2)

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

    def save_probe_destination(self):
        state = self.client_home / ".orca-offload"
        state.mkdir(exist_ok=True)
        (state / "paired-destination.json").write_text(json.dumps(self.paired()))

    def test_new_source_probes_exact_v061_receiver_with_ordered_hex(self):
        # Copied verbatim with git show v0.6.1:receiver/bridge.mjs. Available in
        # shallow CI checkouts and source archives without fetching an old tag.
        self.env.pop("ORCA_OFFLOAD_NO_DIRECT")
        old = DRIVER.parent / "fixtures/v0.6.1/bridge.mjs"
        self.run_receiver_copy(lambda receiver: shutil.copyfile(old, receiver / "bridge.mjs"))
        self.save_probe_destination()
        self.before_request('''        if data["op"] == "chunk":
            assert set(data) == {"op", "protocol", "id", "offset", "hex"}
            with (fixture / "chunks").open("a") as log:
                print(data["offset"], len(bytes.fromhex(data["hex"])), file=log)
''')
        self.before_request('''        if data["op"] in ("run", "poll", "release"):
            assert "waitMs" not in data and "releaseInline" not in data
            append("old-job-ops", data["op"])
''')
        reply = self.cli("probe", 65537)
        old_ops = (self.root / "old-job-ops").read_text().splitlines()
        self.assertEqual((old_ops[0], old_ops[-1]), ("run", "release"))
        self.assertTrue(old_ops[1:-1] and set(old_ops[1:-1]) == {"poll"})
        self.assertRegex(reply.stdout, rb"65537 bytes at [1-9][0-9]* bytes/s")
        self.assertEqual((self.root / "chunks").read_text().splitlines(),
                         ["0 32768", "32768 32768", "65536 1"])
        self.assertEqual((self.paired_state("uploads"), self.paired_state("jobs")), ([], []))

    def test_receiver_downgrade_after_seal_submits_the_same_job_once(self):
        # Simulate the #46/#48 pre-admission field guard in Orca's real error
        # envelope. Let the legacy fixture handle the successful resubmission.
        self.run_receiver_copy(lambda _: None)
        plugin = self.root / "running plugin/receiver/bridge.mjs"
        old = DRIVER.parent / "fixtures/v0.6.1/bridge.mjs"
        self.before_request(f'''        if data.get("args") == ["_probe"]:
            import shutil
            shutil.copyfile({str(old)!r}, {str(plugin)!r})
            append("downgrade-runs", json.dumps(data))
            if set(data) - {{"protocol", "op", "id", "args", "upload"}}:
                print(json.dumps({{"ok": False, "error": {{"code": "plugin_request_failed",
                    "data": {{"requestCode": "action_failed"}},
                    "message": "local.offload-receiver answered offload.rpc with action_failed: Invalid run request"}}}}))
                sys.exit(1)
''')
        self.assertIn(b"Batch:", self.cli("preview", self.config).stdout)
        waited, legacy = map(json.loads, (self.root / "downgrade-runs").read_text().splitlines())
        self.assertTrue(waited.pop("releaseInline"))
        self.assertGreater(waited.pop("waitMs"), 0)
        self.assertEqual(waited, legacy)
        self.assertEqual(self.paired_state("uploads"), [])
        self.assertIn(legacy["id"], self.paired_state("receipts"))

    def test_ambiguous_run_failure_with_validation_text_is_never_resent(self):
        self.save_probe_destination()
        self.before_request('''        if data["op"] == "run":
            append("uncertain-runs", data["id"])
            print(json.dumps({"ok": False, "error": {"code": "plugin_request_failed",
                "data": {"requestCode": "timeout"},
                "message": "local.offload-receiver answered offload.rpc with action_failed: Invalid run request"}}))
            sys.exit(1)
''')
        self.assertIn(b"may have started", self.cli("probe", 1, success=False).stderr)
        self.assertEqual(len((self.root / "uncertain-runs").read_text().splitlines()), 1)

    def direct_worker(self):
        self.save_probe_destination()
        self.env.pop("ORCA_OFFLOAD_NO_DIRECT")
        sock = self.root / "paired.sock"
        def start_worker():
            server = subprocess.Popen(["node", str(DRIVER), str(sock)], cwd=self.root,
                                      env=dict(self.env, HOME=str(self.server_home), ORCA_CLI_COMMAND=str(self.orca)),
                                      text=True, stdout=subprocess.PIPE)
            def stop():
                server.terminate()
                server.wait(timeout=5)
                server.stdout.close()
            self.addCleanup(stop)
            self.assertEqual(server.stdout.readline().strip(), "ready")
            return server
        server = start_worker()

        def crash_and_restart():
            server.kill()
            server.wait(timeout=5)
            sock.unlink(missing_ok=True)
            start_worker()

        text = self.orca.read_text().replace('    if command == ("host", "list"):',
            '''    if command == ("environment", "list"):
        return {"environments":[{"id":"env-fixture","preferredEndpointId":"fixture",
            "endpoints":[{"id":"fixture","kind":"websocket","endpoint":"ws://127.0.0.1:3210"}]}]}
    if command == ("host", "list"):''')
        original = f'result = subprocess.run(["node", {str(DRIVER)!r}],'
        self.assertIn(original, text)
        self.orca.write_text(text.replace(original, f'result = subprocess.run(["curl", "-q", "--silent", '
            f'"--noproxy", "*", "--fail-with-body", "--unix-socket", {str(sock)!r}, '
            '"--data-binary", "@-", "http://localhost/"],'))
        self.before_request('''        with (fixture / "direct-ops").open("a") as log:
            print(data["op"], file=log)
        if data["op"] == "pull":
            assert set(data) == {"op","protocol","id","attempt","host","port"}
            assert data["host"] == "127.0.0.1" and data["port"] > 1023
''')

        return crash_and_restart

    def test_direct_transfer_checks_random_bytes_and_releases(self):
        self.direct_worker()
        reply = self.cli("probe", 4 * 1024 * 1024 + 1)
        self.assertIn(b"Upload path: direct TCP", reply.stdout.splitlines())
        self.assertIn(b"4194305 bytes at", reply.stdout)
        ops = (self.root / "direct-ops").read_text().splitlines()
        self.assertEqual(ops.count("pull"), 1)
        self.assertNotIn("cancelPull", ops)
        self.assertNotIn("chunk", ops)
        self.assertEqual((self.paired_state("uploads"), self.paired_state("jobs")), ([], []))

    def test_unreachable_direct_listener_falls_back_automatically(self):
        self.direct_worker()
        # A bound non-listening TCP port returns connection refused.
        with socket.socket() as refused:
            refused.bind(("127.0.0.1", 0))
            self.before_request(f'''        if data["op"] == "pull":
            data["port"] = {refused.getsockname()[1]}
''')
            reply = self.cli("probe", 200000)
        ops = (self.root / "direct-ops").read_text().splitlines()
        self.assertLess(ops.index("cancelPull"), ops.index("chunk"))
        self.assertIn(b"Continuing over Orca from 0 bytes", reply.stderr)
        self.assertIn(b"Upload path: Orca", reply.stdout)
        self.assertEqual(self.paired_state("uploads"), [])

    def test_receiver_restart_resumes_after_durable_frame_with_lost_ack(self):
        restart = self.direct_worker()
        frame = 8 * 45 * 1024
        with socket.socket() as proxy, ThreadPoolExecutor(max_workers=1) as pool:
            proxy.bind(("127.0.0.1", 0))
            proxy.listen()
            proxy.settimeout(10)
            self.before_request(f'''        if data["op"] == "pull":
            (fixture / "real-port").write_text(str(data["port"]))
            data["port"] = {proxy.getsockname()[1]}
        if data["op"] == "chunk":
            with (fixture / "chunk-offsets").open("a") as log:
                print(data["offset"], file=log)
''')
            def interrupt():
                dest, _ = proxy.accept()
                with dest, socket.create_connection(("127.0.0.1", int((self.root / "real-port").read_text())), 5) as source:
                    dest.settimeout(5)
                    dest.sendall(read_exact(source, 32))
                    source.sendall(read_exact(dest, 16))
                    dest.sendall(read_exact(source, frame + 16))
                    read_exact(dest, 16)  # discard the ACK and kill its sender
                    restart()
            interrupted = pool.submit(interrupt)
            reply = self.cli("probe", frame + 90001)
            interrupted.result(timeout=10)
        self.assertIn(b"Upload path: direct TCP + Orca", reply.stdout.splitlines())
        self.assertIn(f"Continuing over Orca from {frame} bytes".encode(), reply.stderr)
        offsets = sorted(map(int, (self.root / "chunk-offsets").read_text().splitlines()))
        self.assertEqual(offsets, [frame, frame + 45 * 1024])
        self.assertEqual((self.paired_state("uploads"), self.paired_state("jobs")), ([], []))

    def test_progress_file_advances_on_direct_acks_and_continues_from_the_confirmed_prefix(self):
        self.direct_worker()
        frame = 8 * 45 * 1024
        (self.source / "selected file").write_bytes(os.urandom(3 * frame))
        first_ack = self.root / "first-direct-ack"
        fallback = self.root / "fallback-chunk"
        with socket.socket() as proxy, ThreadPoolExecutor(max_workers=1) as pool:
            proxy.bind(("127.0.0.1", 0))
            proxy.listen()
            proxy.settimeout(20)
            self.before_request(f'''        if data["op"] == "pull":
            (fixture / "real-port").write_text(str(data["port"]))
            data["port"] = {proxy.getsockname()[1]}
        if data["op"] == "chunk":
            import time
            assert data["offset"] >= {2 * frame} and "base64" in data
            (fixture / "fallback-chunk").touch()
            for _ in range(200):
                if (fixture / "resume-chunks").exists():
                    break
                time.sleep(.05)
''')
            def drop_second_ack():
                dest, _ = proxy.accept()
                addr = ("127.0.0.1", int((self.root / "real-port").read_text()))
                with dest, socket.create_connection(addr, 10) as source:
                    dest.settimeout(10)
                    dest.sendall(read_exact(source, 32))
                    source.sendall(read_exact(dest, 16))
                    dest.sendall(read_exact(source, frame + 16))
                    source.sendall(read_exact(dest, 16))
                    # The next frame is sent only after the source recorded the first ACK.
                    dest.sendall(read_exact(source, frame + 16))
                    read_exact(dest, 16)
                    first_ack.touch()
                    self.eventually(lambda: (self.root / "drop-ack").exists())

            relay = pool.submit(drop_second_ack)
            batch = self.start()
            try:
                rows = self.wait(batch, lambda rows: first_ack.exists() or any(r.get("error") for r in rows))
                transfer, state = next(iter(rows.items()))
                self.assertNotIn("error", state)
                item = batch / transfer
                live = item / "upload-progress.json"
                total = (item / "snapshot.zip").stat().st_size
                def progress():
                    data = json.loads(live.read_bytes())
                    self.assertEqual((data["stage"], data["total"]), ("uploading", total))
                    return data["sent"]
                self.assertEqual(progress(), frame)
                # The recorder coalesces later file updates to once a second.
                time.sleep(1.05)
                (self.root / "drop-ack").touch()
                relay.result(timeout=10)
                self.eventually(fallback.exists)
                self.assertEqual(progress(), 2 * frame)
            finally:
                (self.root / "drop-ack").touch()
                (self.root / "resume-chunks").touch()
            rows = self.wait(batch, lambda rows: any(r.get("error") or r["phase"] == "launched" for r in rows))
            self.assertEqual(rows[transfer]["phase"], "launched", rows[transfer])
            self.assertEqual(rows[transfer]["upload_bytes"], total)
            self.assertFalse(live.exists())

    def test_direct_opt_out_sends_no_pull_request(self):
        self.direct_worker()
        self.env["ORCA_OFFLOAD_NO_DIRECT"] = "1"
        reply = self.cli("probe", 123456)
        ops = (self.root / "direct-ops").read_text().splitlines()
        self.assertNotIn("pull", ops)
        self.assertIn("chunk", ops)
        self.assertIn(b"Upload path: Orca", reply.stdout)

    def test_slow_stream_stays_direct_across_multiple_acknowledgements(self):
        self.direct_worker()
        size = 1440 * 1024
        with socket.socket() as proxy, ThreadPoolExecutor(max_workers=2) as pool:
            proxy.bind(("127.0.0.1", 0))
            proxy.listen()
            proxy.settimeout(15)
            self.before_request(f'''        if data["op"] == "pull":
            (fixture / "real-port").write_text(str(data["port"]))
            data["port"] = {proxy.getsockname()[1]}
''')
            def forward(source, destination, rate=None):
                total = 0
                while True:
                    fragment = source.recv(8192)
                    if not fragment:
                        destination.shutdown(socket.SHUT_WR)
                        return total
                    if rate:
                        time.sleep(len(fragment) / rate)
                    destination.sendall(fragment)
                    total += len(fragment)

            def relay():
                dest, _ = proxy.accept()
                addr = ("127.0.0.1", int((self.root / "real-port").read_text()))
                with dest, socket.create_connection(addr, 10) as source:
                    dest.settimeout(40)
                    source.settimeout(40)
                    replies = pool.submit(forward, dest, source)
                    forward(source, dest, rate=80 * 1024)
                    return replies.result(timeout=10)

            exchange = pool.submit(relay)
            result = subprocess.run([*self.program, "probe", str(size)], env=self.env,
                                    capture_output=True, timeout=60)
            reply_bytes = exchange.result(timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"Upload path: direct TCP", result.stdout.splitlines())
        self.assertEqual(reply_bytes, 16 * (1 + 4 + 1))  # proof, four durable ACKs, finish
        self.assertNotIn("chunk", (self.root / "direct-ops").read_text().splitlines())

    def test_probe_only_reports_speed_after_release(self):
        self.save_probe_destination()
        self.before_request('''        if data["op"] == "run":
            assert data["args"] == ["_probe"] and "releaseInline" not in data
        if data["op"] == "release":
            sys.exit("fixture dropped the release")
''')
        result = self.cli("probe", 1, success=False)
        self.assertIn(b"Could not confirm cleanup of probe job", result.stderr)
        self.assertNotIn(b"bytes/s", result.stdout)

    def test_preview_keeps_estimate_after_probe_release_reply_is_lost(self):
        self.expire_run_wait("_probe")
        self.fail_requests("release", 4, job="_probe")
        result = self.cli("preview", self.config)
        self.assertIn(b"upload cleanup needs attention", result.stderr)
        self.assertIn(b"Batch:", result.stdout)

    def test_retry_after_a_lost_indexed_block_reply_sends_identical_bytes(self):
        self.save_probe_destination()
        hook = '        if result.returncode:'
        text = self.orca.read_text()
        self.assertEqual(text.count(hook), 1)
        self.orca.write_text(text.replace(hook, '''        if not result.returncode and data["op"] == "chunk" and data["offset"] == 0:
            with (fixture / "block-replies").open("a") as log:
                print(hashlib.sha256(data["base64"].encode()).hexdigest(), file=log)
            try:
                (fixture / "drop-once").touch(exist_ok=False)
            except FileExistsError:
                pass
            else:
                sys.exit("lost committed block acknowledgement")
''' + hook))
        reply = self.cli("probe", 4 * 45 * 1024 + 1)
        hashes = (self.root / "block-replies").read_text().splitlines()
        self.assertEqual(len(hashes), 2)
        self.assertEqual(hashes[0], hashes[1])
        self.assertIn(b"bytes/s", reply.stdout)
        self.assertEqual((self.paired_state("uploads"), self.paired_state("jobs")), ([], []))

    def test_v061_source_wire_sequence_runs_against_new_receiver(self):
        # upload() sends the exact v0.6.1 begin, sequential 32 KiB hex and seal.
        uid = self.upload(bytes(range(251)) * 300)
        job = uuid.uuid4().hex
        self.request(dict(op="run", id=job, args=["_probe"], upload=uid))
        self.assertEqual(self.poll(job)["stdout"].strip(), str(251 * 300))
        self.request(dict(op="release", id=job))
        self.assertEqual((self.paired_state("uploads"), self.paired_state("jobs")), ([], []))

    def test_failed_concurrent_probe_drains_inflight_requests_before_discard(self):
        self.save_probe_destination()
        self.before_request('''        if data["op"] == "chunk":
            import time
            assert "base64" in data
            if data["offset"] == 0:
                with (fixture / "attempts").open("a") as log:
                    print("attempt", file=log)
                sys.exit((fixture / "refusal").read_text())
            time.sleep(4.2 if data["offset"] == 46080 else .2)
        with (fixture / "operations").open("a") as log:
            print(data["op"], file=log)
''')
        for error, attempts in [("start the transfer again", 1), ("Invalid upload chunk", 1),
                                ("transient relay failure", 4)]:
            with self.subTest(error=error):
                (self.root / "refusal").write_text(error)
                (self.root / "attempts").write_text("")
                (self.root / "operations").write_text("")
                result = self.cli("probe", 1024 * 1024, success=False)
                self.assertIn(error.encode(), result.stderr)
                ops = (self.root / "operations").read_text().splitlines()
                self.assertEqual(ops[-1], "discard")
                self.assertNotIn("seal", ops)
                self.assertNotIn("run", ops)
                self.assertEqual(len((self.root / "attempts").read_text().splitlines()), attempts)
                self.assertEqual(self.paired_state("uploads"), [])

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

    def test_lost_inline_preview_result_can_be_requested_again(self):
        (self.root / "lose-paired-reply").write_text("_probe")
        self.before_request('''        if data.get("args") == ["_probe"]:
            assert data["releaseInline"] is True
            append("probe-jobs", data["id"])
''')
        reply = self.cli("preview", self.config, success=False)
        self.assertIn(b"Retry this check to obtain a fresh result", reply.stderr)
        first, = (self.root / "probe-jobs").read_text().splitlines()
        self.assertIn(first, self.paired_state("receipts"))
        self.assertEqual((self.paired_state("jobs"), self.paired_state("uploads")), ([], []))
        self.assertIn(b"Batch:", self.cli("preview", self.config).stdout)
        ids = (self.root / "probe-jobs").read_text().splitlines()
        self.assertEqual((len(ids), len(set(ids))), (2, 2))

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

    MIB = 1024 * 1024

    def leave_free(self, free):
        """Fill the receiver's quota with retained state until only `free` bytes remain."""
        status = self.request(dict(op="status"))["result"]["result"]
        filler = self.server_home / ".orca-offload/paired/retained-fixture-state"
        with filler.open("wb") as file:
            file.truncate(status["free"] - 4096 - free)
        self.assertEqual(self.request(dict(op="status"))["result"]["result"]["free"], free)

    def run_receiver_copy(self, edit):
        """Make the simulated Orca answer from a separately loaded copy of the receiver."""
        copy = self.root / "running plugin"
        shutil.copytree(RECEIVER, copy / "receiver")
        (copy / "tests").mkdir()
        driver = shutil.copy(DRIVER, copy / "tests")
        edit(copy / "receiver")
        text = self.orca.read_text()
        self.assertIn(repr(str(DRIVER)), text)
        self.orca.write_text(text.replace(repr(str(DRIVER)), repr(str(driver))))

    def checks(self, *command, success=False):
        report = json.loads(self.cli(*command, success=success).stdout.decode().split("\nPaired destination")[0])
        self.assertEqual(report["ready"], success)
        return {check["check"]: check for check in report["checks"]}

    def test_doctor_reports_a_receiver_too_full_for_a_handoff(self):
        self.cli("pair", "Mac mini", RECEIVER)
        ready = self.checks("doctor", "--paired", "--json", success=True)
        self.assertEqual((ready["receiver_quota"]["status"], ready["receiver_plugin"]["status"]), ("pass", "pass"))
        # Enough for the readiness job's own reservation, which is all that
        # doctor used to prove, but not for that plus an upload.
        self.leave_free(49 * self.MIB)
        checks = self.checks("doctor", "--paired", "--json")
        quota = checks["receiver_quota"]
        self.assertEqual((quota["status"], quota["code"]), ("fail", "quota_low"))
        self.assertIn("49.0 MiB free", quota["detail"])
        self.assertIn("~/.orca-offload/paired", quota["next_step"])
        self.assertEqual(checks["paired_helper_revision"]["status"], "pass")
        # Too full even for the readiness job: still a report, not a bare error.
        (self.server_home / ".orca-offload/paired/retained-fixture-state").unlink()
        self.leave_free(self.MIB)
        checks = self.checks("doctor", "--paired", "--json")
        self.assertEqual(checks["receiver_quota"]["code"], "quota_low")
        self.assertEqual(checks["paired_helper_revision"]["status"], "skipped")
        self.assertIn("quota exceeded", checks["paired_helper_revision"]["detail"])
        self.cli("pair", "Mac mini", RECEIVER, success=False)

    def test_full_receiver_refuses_the_handoff_before_the_source_is_closed(self):
        (self.source / "selected file").write_bytes(os.urandom(2 * self.MIB))
        # The destination agent check's job fits (about 6 MiB reserved); the
        # 2 MiB upload plus the receive job's reservation does not.
        self.leave_free(7 * self.MIB)
        batch = self.start()
        rows = self.wait(batch, lambda rows: any(row.get("error") for row in rows))
        record = next(iter(rows.values()))
        self.assertIn("of quota free but this handoff needs", record["error"])
        self.assertIn("source terminal was left open", record["error"])
        self.assertEqual(record["phase"], "awaiting-review")
        self.assertFalse((self.root / "closed").exists())
        self.assertFalse(list(batch.glob("*/close-requested.json")))
        self.assertEqual(list((self.server_home / ".orca-offload/paired/uploads").iterdir()), [])

    def test_receiver_loaded_before_an_update_fails_pair_and_doctor(self):
        self.cli("pair", "Mac mini", RECEIVER)
        def edit(receiver):
            with (receiver / "runner.mjs").open("a") as file:
                file.write("// an earlier release\n")
        self.run_receiver_copy(edit)
        plugin = self.checks("doctor", "--paired", "--json")["receiver_plugin"]
        self.assertEqual((plugin["status"], plugin["code"]), ("fail", "plugin_stale"))
        self.assertIn("differs from this build", plugin["detail"])
        self.assertIn(f"orca plugin dev load {RECEIVER} --approve FINGERPRINT", plugin["next_step"])
        self.cli("pair", "--clear")
        self.cli("pair", "Mac mini", RECEIVER, success=False)
        self.assertFalse((self.client_home / ".orca-offload/paired-destination.json").exists())

    def test_offline_destination_is_one_check_and_nothing_is_asked_of_it(self):
        self.cli("pair", "Mac mini", RECEIVER)
        (self.root / "offline").touch()
        for command in (("doctor", "--paired", "--json"), ("doctor", "--paired", "--fix", "--json")):
            with self.subTest(command=command):
                checks = self.checks(*command)
                online = checks["destination_online"]
                self.assertEqual((online["status"], online["code"]), ("fail", "destination_offline"))
                self.assertIn("did not answer", online["detail"])
                self.assertIn("Wake the destination", online["next_step"])
                self.assertNotIn("receiver_plugin", checks)
                self.assertNotIn("paired_helper_revision", checks)
        # Pairing with an unreachable destination is refused the same way.
        self.cli("pair", "--clear")
        self.assertFalse(self.checks("pair", "Mac mini", RECEIVER)["destination_online"]["status"] == "pass")
        self.assertFalse((self.client_home / ".orca-offload/paired-destination.json").exists())

    def test_fix_leaves_a_ready_destination_alone(self):
        self.cli("pair", "Mac mini", RECEIVER)
        checks = self.checks("doctor", "--paired", "--fix", "--json", success=True)
        self.assertEqual(checks["destination_online"]["status"], "pass")

    def test_unapproved_receiver_reports_approval_without_submitting_a_job(self):
        self.save_probe_destination()
        self.before_request('''        append("approval-ops", data["op"])
        fail("local.offload-receiver is not approved and enabled, so its worker cannot run")
''')
        marker = '    if command == ("host", "list"):'
        text = self.orca.read_text()
        self.orca.write_text(text.replace(marker, '''    if arguments[:3] == ["plugin","dev","load"]:
        assert "--approve" not in arguments
        print(json.dumps({"ok": False, "error": {"code": "approval_required",
              "message": "review access", "data": {"fingerprint": "ap1-fixture"}}}))
        sys.exit(1)
''' + marker))
        for flags, code in [([], 1), (["--fix"], 3)]:
            result = self.cli("doctor", "--paired", *flags, "--json", success=False)
            self.assertEqual(result.returncode, code, result.stderr)
            rows = {r["check"]: r for r in json.loads(result.stdout)["checks"]}
            self.assertEqual(rows["receiver_plugin"]["code"], "plugin_unapproved")
            self.assertIn("--approve FINGERPRINT", rows["receiver_plugin"]["next_step"])
            self.assertEqual(rows["paired_helper_revision"]["status"], "skipped")
            self.assertNotIn(b"may have started", result.stdout + result.stderr)
            if flags:
                self.assertIn(b"--approve 'ap1-fixture'", result.stderr)
        self.assertEqual((self.root / "approval-ops").read_text().splitlines(), ["status", "status"])

    def test_fix_refuses_what_it_cannot_reinstall(self):
        self.cli("pair", "Mac mini", RECEIVER)
        def edit(receiver):
            with (receiver / "runner.mjs").open("a") as file:
                file.write("// an earlier release\n")
        self.run_receiver_copy(edit)
        result = self.cli("doctor", "--paired", "--fix", success=False)
        # A development build has no release to download. A release build (the
        # tag's CI run) gets further and refuses this fixture's receiver, which
        # is not where install.sh puts it.
        release = b" (" in self.cli("--version").stdout
        self.assertIn(b"not where install.sh puts it" if release else b"development build", result.stderr)
        # Nothing was started or loaded on the destination.
        self.assertFalse((self.root / "orca-calls").exists())

    def test_fix_usage_is_paired_only(self):
        for args in (("doctor", "host", "--fix"), ("doctor", "--paired", "--json", "--fix"),
                     ("doctor", "--paired", "--fix", "--json", "--json")):
            with self.subTest(args=args):
                self.assertIn(b"usage: doctor", self.cli(*args, success=False).stderr)

    def test_receiver_without_status_operation_asks_for_an_update(self):
        def edit(receiver):
            bridge = receiver / "bridge.mjs"
            text = bridge.read_text()
            self.assertIn("if (op === 'status') {", text)
            bridge.write_text(text.replace("if (op === 'status') {", "if (op === 'status-not-in-this-release') {"))
        self.run_receiver_copy(edit)
        checks = self.checks("pair", "Mac mini", RECEIVER)
        plugin = checks["receiver_plugin"]
        self.assertEqual((plugin["status"], plugin["code"]), ("fail", "plugin_stale"))
        self.assertIn("predates this build", plugin["detail"])
        self.assertIn("orca plugin dev load", plugin["next_step"])
        self.assertEqual(checks["receiver_quota"]["status"], "skipped")
        self.assertEqual(checks["paired_helper_revision"]["status"], "pass")
        self.assertFalse((self.client_home / ".orca-offload/paired-destination.json").exists())
        # A direct start has no doctor step; it still must not close the source.
        batch = self.start()
        rows = self.wait(batch, lambda rows: any(row.get("error") for row in rows))
        error = next(iter(rows.values()))["error"]
        self.assertIn("running receiver predates this build", error)
        self.assertIn("orca plugin dev load", error)
        self.assertFalse((self.root / "closed").exists())

    def fail_requests(self, op, times, job=None):
        """Make the simulated Orca lose `times` requests of one kind, optionally only for a job running `job`."""
        text = self.orca.read_text()
        hook = '        data = json.loads(option("--data"))\n'
        self.assertEqual(text.count(hook), 1)
        if "fail-paired-op" not in text:
            self.orca.write_text(text.replace(hook, hook + f"""        fault = fixture / "fail-paired-op"
        if fault.exists():
            import fcntl
            with fault.open("r+") as counter:
                fcntl.flock(counter, fcntl.LOCK_EX)
                fault_op, fault_left, fault_job = json.load(counter)
                fault_spec = Path({str(self.server_home)!r}) / ".orca-offload/paired/jobs" / str(data.get("id")) / "request.json"
                if data["op"] == fault_op and fault_left and (
                        not fault_job or fault_spec.exists() and fault_job in fault_spec.read_text()):
                    counter.seek(0)
                    json.dump([fault_op, fault_left - 1, fault_job], counter)
                    counter.truncate()
                    sys.exit("Simulated transient relay failure")
"""))
        (self.root / "fail-paired-op").write_text(json.dumps([op, times, job]))

    def test_one_lost_status_request_is_not_reported_as_an_old_receiver(self):
        self.fail_requests("status", 1)
        self.cli("pair", "Mac mini", RECEIVER)
        self.assertEqual(json.loads((self.root / "fail-paired-op").read_text())[1], 0)
        self.assertTrue((self.client_home / ".orca-offload/paired-destination.json").exists())
        # The capacity check before the source closes survives one loss too.
        self.fail_requests("status", 1)
        batch = self.start()
        rows = self.wait(batch, lambda rows: any(row.get("error") or row["phase"] == "launched" for row in rows))
        self.assertEqual(next(iter(rows.values()))["phase"], "launched", rows)

    def eventually(self, condition, seconds=15):
        deadline = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), deadline, "condition was not reached")
            time.sleep(.05)

    def paired_state(self, kind):
        return sorted(p.name for p in (self.server_home / ".orca-offload/paired" / kind).iterdir())

    def handoff(self):
        batch = self.start()
        rows = self.wait(batch, lambda rows: any(row.get("error") or row["phase"] == "launched" for row in rows))
        return batch, next(iter(rows.values()))

    def test_one_lost_chunk_does_not_abort_a_handoff_whose_source_is_closed(self):
        self.fail_requests("chunk", 1)
        _, record = self.handoff()
        self.assertEqual(record["phase"], "launched", record)
        self.assertEqual(json.loads((self.root / "fail-paired-op").read_text())[1], 0)
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)

    def test_one_lost_poll_does_not_report_a_finished_handoff_as_failed(self):
        self.expire_run_wait("_receive")
        self.before_request('''        if data["op"] == "poll":
            assert 0 < data["waitMs"] <= 4000
''')
        self.fail_requests("poll", 1, job="_receive")
        _, record = self.handoff()
        self.assertEqual(record["phase"], "launched", record)
        self.assertEqual(json.loads((self.root / "fail-paired-op").read_text())[1], 0)
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)
        # The finished job was released, so its upload is no longer reserved.
        self.assertEqual((self.paired_state("jobs"), self.paired_state("uploads")), ([], []))

    def test_upload_that_keeps_failing_is_discarded_and_not_blamed_on_pairing_setup(self):
        self.fail_requests("chunk", 99)
        _, record = self.handoff()
        self.assertIn("`chunk` failed 4 times", record["error"])
        self.assertIn("Simulated transient relay failure", record["error"])
        self.assertNotIn("Pair the destination", record["error"])
        self.assertEqual(json.loads((self.root / "fail-paired-op").read_text())[1], 95)
        self.assertEqual(self.paired_state("uploads"), [])

    def test_failed_job_is_released_after_its_error_is_recorded(self):
        text = self.server.read_text()
        self.server.write_text(text.replace("import os, runpy, sys", "import os, runpy, sys\n"
                               "if sys.argv[1:2] == ['_receive']:\n sys.exit('fixture receive failure')"))
        _, record = self.handoff()
        self.assertIn("fixture receive failure", record["error"])
        # The release follows the saved error, so it can still be in flight.
        self.eventually(lambda: (self.paired_state("jobs"), self.paired_state("uploads")) == ([], []))
        receipts = [json.loads(p.read_text()) for p in (self.server_home / ".orca-offload/paired/receipts").iterdir()]
        self.assertEqual([r.get("failed") for r in receipts].count(True), 1)

    def test_receiver_without_discard_or_failed_release_still_reports_the_real_error(self):
        def edit(receiver):
            bridge = receiver / "bridge.mjs"
            text = bridge.read_text()
            for marker in ("if (op === 'discard') {", "request.failed === true, 'Keep failed job state"):
                self.assertIn(marker, text)
            bridge.write_text(text.replace("if (op === 'discard') {", "if (op === 'discard-not-in-this-release') {")
                              .replace("result.ok === true || request.failed === true", "result.ok === true"))
        self.run_receiver_copy(edit)
        text = self.server.read_text()
        self.server.write_text(text.replace("import os, runpy, sys", "import os, runpy, sys\n"
                               "if sys.argv[1:2] == ['_receive']:\n sys.exit('fixture receive failure')"))
        batch, record = self.handoff()
        self.assertIn("fixture receive failure", record["error"])
        self.eventually(lambda: "The failed job's state was left on the paired receiver"
                        in (batch / "worker.log").read_text())
        self.assertEqual(len(self.paired_state("jobs")), 1)

    def before_request(self, code):
        """Run `code` inside the simulated Orca for each receiver request; `data` is the request."""
        text = self.orca.read_text()
        hook = '        data = json.loads(option("--data"))\n'
        self.assertEqual(text.count(hook), 1)
        self.orca.write_text(text.replace(hook, hook + code))

    def expire_run_wait(self, kind):
        # Exercise collection by poll even on a fast local helper.
        self.before_request(f'''        if data.get("args", [None])[0] == {kind!r} and "waitMs" in data:
            data["waitMs"] = 1
''')

    def fail_receive(self):
        text = self.server.read_text()
        self.server.write_text(text.replace("import os, runpy, sys", "import os, runpy, sys\n"
                               "if sys.argv[1:2] == ['_receive']:\n sys.exit('fixture receive failure')"))

    def test_source_records_a_failed_job_before_the_destination_drops_it(self):
        self.fail_receive()
        # The source worker dies at the moment it asks the receiver to drop the
        # failed job: the request never arrives and nothing runs afterwards.
        self.before_request("""        if data["op"] == "release" and data.get("failed"):
            import signal
            (fixture / "release-requested").touch()
            os.kill(os.getppid(), signal.SIGKILL)
            sys.exit("worker killed")
""")
        batch = self.start()
        self.wait(batch, lambda rows: (self.root / "release-requested").exists())
        time.sleep(.5)
        record, = [json.loads(p.read_text()) for p in batch.glob("*/state.json")]
        self.assertIn("fixture receive failure", record.get("error", ""), record)
        # The destination still has its copy too: the release never took effect.
        self.assertEqual(len(self.paired_state("jobs")), 1)

    def test_expired_upload_is_reported_once_and_not_retried(self):
        log = self.root / "chunk-requests"
        self.before_request(f"""        if data["op"] == "chunk":
            import shutil
            with open({str(log)!r}, "a") as chunk_log:
                chunk_log.write("chunk\\n")
            shutil.rmtree(Path({str(self.server_home)!r}) / ".orca-offload/paired/uploads" / data["id"], ignore_errors=True)
""")
        _, record = self.handoff()
        self.assertIn("expired after 24 h idle", record["error"])
        self.assertIn("start the transfer again", record["error"])
        self.assertNotIn("failed 4 times", record["error"])
        self.assertNotIn("ENOENT", record["error"])
        self.assertEqual(log.read_text().splitlines(), ["chunk"])

    def test_result_released_before_it_was_read_asks_for_a_retry_and_does_not_launch_twice(self):
        self.expire_run_wait("_receive")
        # The receiver releases the finished receive job, as its one-day expiry
        # does, just before the source polls it.
        self.before_request(f"""        released = fixture / "released-early"
        job_dir = Path({str(self.server_home)!r}) / ".orca-offload/paired/jobs" / str(data.get("id"))
        if (data["op"] == "poll" and not released.exists() and (job_dir / "request.json").exists()
                and "_receive" in (job_dir / "request.json").read_text()):
            # Hold this poll until the job has finished, so the release always
            # lands between the result and the poll that would have read it.
            import time
            waited = time.monotonic() + 8
            while not (job_dir / "result.json").exists() and time.monotonic() < waited:
                time.sleep(.05)
        if (data["op"] == "poll" and not released.exists() and (job_dir / "result.json").exists()
                and "_receive" in (job_dir / "request.json").read_text()):
            released.touch()
            early = dict(os.environ, HOME={str(self.server_home)!r}, ORCA_CLI_COMMAND={str(self.orca)!r})
            subprocess.run(["node", {str(DRIVER)!r}], input=json.dumps(dict(protocol=1, op="release", id=data["id"])),
                           capture_output=True, text=True, env=early, timeout=10, check=True)
""")
        batch, record = self.handoff()
        self.assertTrue((self.root / "released-early").exists())
        for expected in ("Paired job", "finished on the destination", "already released",
                         "Nothing is wrong with the destination", "Retry"):
            self.assertIn(expected, record["error"])
        self.assertNotIn("stdout", record["error"])
        self.assertNotEqual(record["phase"], "launched")
        self.assertNotEqual(record.get("transfer"), "not-started")
        self.cli("retry", batch.name)
        rows = self.wait(batch, lambda rows: any(row["phase"] == "launched" for row in rows))
        self.assertNotIn("error", next(iter(rows.values())))
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)
