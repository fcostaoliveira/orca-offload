"""Live upload progress, read from other processes while a real upload is held or slowed."""
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
import time
import unittest

import test_guided
import test_offload
import test_pairing

BINARY = os.environ.get("OFFLOAD_TEST_BINARY")
LIVE = "upload-progress.json"
BAR = r"\[[#-]{10}\]"
LINE = rf"uploading  {BAR} +\d+%  [\d.]+/[\d.]+ [KM]iB  [\d.]+ (?:B|KiB|MiB)/s  ETA (?:\d+:\d\d|--:--)"
DONE = r"Uploaded [\d.]+ [KM]iB in [\d.]+ s \([\d.]+ (?:B|KiB|MiB|GiB)/s\)"


@unittest.skipUnless(BINARY, "requires native helper")
class PairedUploadProgress(unittest.TestCase):
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    start = test_offload.OffloadTests.start
    wait = test_offload.OffloadTests.wait
    write_config = test_offload.OffloadTests.write_config
    paired = test_pairing.PairingTests.paired

    def setUp(self):
        test_pairing.PairingTests.setUp(self)
        # Several chunks of incompressible tracked changes.
        (self.source / "binary").write_bytes(os.urandom(300 * 1024))
        # While `hold-upload` exists, every chunk after the first waits: the
        # upload stays part-way, with its worker alive.
        marker = '        data = json.loads(option("--data"))\n'
        text = self.orca.read_text()
        self.assertIn(marker, text)
        self.orca.write_text(text.replace(marker, marker + '''        if data["op"] == "chunk" and data["offset"] > 0:
            import time
            (fixture / "upload-held").touch()
            for _ in range(1200):
                if not (fixture / "hold-upload").exists():
                    break
                time.sleep(.05)
'''))
        self.hold = self.root / "hold-upload"
        self.hold.touch()
        self.addCleanup(lambda: self.hold.unlink(missing_ok=True))
        self.env["LC_ALL"] = "C"

    def status(self, batch, *flags):
        return json.loads(self.cli("status", batch.name, *flags).stdout)["workspaces"][0]

    def held(self, batch):
        """Wait for a blocked chunk and for the first acknowledgement to be recorded."""
        def held_after_ack(rows):
            if any(row.get("error") for row in rows):
                return True
            return (self.root / "upload-held").exists() and any(
                json.loads(path.read_bytes())["sent"] > 0 for path in batch.glob("*/" + LIVE))
        records = self.wait(batch, held_after_ack)
        transfer, record = next(iter(records.items()))
        self.assertNotIn("error", record)
        return batch / transfer

    def launched(self, batch):
        records = self.wait(batch, lambda rows: any(row.get("error") or row["phase"] == "launched"
                                                    for row in rows))
        record = next(iter(records.values()))
        self.assertEqual(record["phase"], "launched", record)
        return record

    def test_status_reports_a_held_upload_then_its_totals(self):
        batch = self.start()
        item = self.held(batch)
        size = (item / "snapshot.zip").stat().st_size
        row = self.status(batch, "--json")
        self.assertEqual(row["phase"], "snapshotted")
        upload = row["upload"]
        self.assertEqual(upload["stage"], "uploading")
        self.assertEqual(upload["total"], size)
        self.assertGreater(upload["sent"], 0)
        self.assertLess(upload["sent"], size)
        self.assertEqual(upload["percent"], upload["sent"] * 100 // size)
        for key in ("sent", "total", "percent", "bytes_per_second", "elapsed_seconds"):
            self.assertIsInstance(upload[key], (int, float), key)
            self.assertGreaterEqual(upload[key], 0, key)
        self.assertTrue(upload["eta_seconds"] is None or upload["eta_seconds"] >= 0)
        self.assertRegex(upload["summary"], "^" + LINE + "$")
        # The human form carries the same figures.
        self.assertEqual(self.status(batch)["upload"]["sent"], upload["sent"])
        # The live file is whole whenever it is read, and nothing temporary stays.
        live = json.loads((item / LIVE).read_text())
        self.assertEqual((live["stage"], live["total"], live["sent"]), ("uploading", size, upload["sent"]))
        self.assertFalse(list(item.glob(".tmp*")))

        # A missing, empty or garbage file is no upload to report, not a failure.
        saved = (item / LIVE).read_bytes()
        for content in (b"", b"\x00\xff not json", b'{"stage":"uploading","sent":', b"[1,2]",
                        b'{"stage":"uploading","sent":"x","total":0}'):
            (item / LIVE).write_bytes(content)
            self.assertNotIn("upload", self.status(batch, "--json"), content)
            self.status(batch)
        (item / LIVE).unlink()
        self.assertNotIn("upload", self.status(batch, "--json"))
        # Counts that cannot be right are clamped, not believed.
        record = json.loads(saved)
        (item / LIVE).write_text(json.dumps(dict(record, sent=size * 3)))
        self.assertEqual(self.status(batch, "--json")["upload"]["sent"], size)
        (item / LIVE).write_text(json.dumps(dict(record, total=0)))
        self.assertEqual(self.status(batch, "--json")["upload"]["percent"], 0)
        future = time.time() + 3600
        (item / LIVE).write_text(json.dumps(dict(record, started_at=future, advanced_at=future)))
        clock = self.status(batch, "--json")["upload"]
        self.assertEqual((clock["stage"], clock["elapsed_seconds"]), ("uploading", 0))

        self.hold.unlink()
        record = self.launched(batch)
        self.assertEqual(record["upload_bytes"], size)
        self.assertGreater(record["upload_seconds"], 0)
        self.assertAlmostEqual(record["upload_bytes_per_second"], size / record["upload_seconds"], delta=1)
        self.assertFalse((item / LIVE).exists())
        done = self.status(batch, "--json")["upload"]
        self.assertEqual((done["stage"], done["sent"], done["total"], done["percent"]), ("done", size, size, 100))
        self.assertEqual(done["eta_seconds"], 0)
        self.assertAlmostEqual(done["bytes_per_second"], record["upload_bytes_per_second"], delta=1)
        self.assertRegex(done["summary"], "^" + DONE + "$")

    def test_a_dead_worker_is_reported_stalled_and_retry_starts_from_zero(self):
        batch = self.start()
        item = self.held(batch)
        size = (item / "snapshot.zip").stat().st_size
        before = json.loads((item / LIVE).read_text())
        os.kill(before["pid"], signal.SIGKILL)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(before["pid"], 0)
            except ProcessLookupError:
                break
            time.sleep(.05)
        else:
            self.fail("worker did not exit")
        self.assertTrue((item / LIVE).exists())
        stalled = self.status(batch, "--json")["upload"]
        self.assertEqual(stalled["stage"], "stalled")
        self.assertEqual(stalled["stalled_in"], "uploading")
        self.assertIs(stalled["worker_running"], False)
        self.assertEqual(stalled["bytes_per_second"], 0)
        self.assertIsNone(stalled["eta_seconds"])
        self.assertEqual(stalled["sent"], before["sent"])
        self.assertGreaterEqual(stalled["stalled_seconds"], 0)
        self.assertRegex(stalled["summary"], r"^upload stalled for \d+:\d\d at \d+%  [\d.]+/[\d.]+ KiB  "
                                             r"its worker is no longer running$")
        self.assertNotRegex(stalled["summary"], BAR)

        # A writer that is alive but silent is stalled by the clock alone.
        silent = dict(before, pid=os.getpid(), advanced_at=time.time() - 100, updated_at=time.time() - 100)
        (item / LIVE).write_text(json.dumps(silent))
        quiet = self.status(batch, "--json")["upload"]
        self.assertEqual((quiet["stage"], quiet["worker_running"]), ("stalled", True))
        self.assertGreaterEqual(quiet["stalled_seconds"], 100)
        self.assertIn("upload stalled for 1:4", quiet["summary"])
        # The same record, advancing a moment ago, is an upload again.
        (item / LIVE).write_text(json.dumps(dict(silent, advanced_at=time.time())))
        self.assertEqual(self.status(batch, "--json")["upload"]["stage"], "uploading")
        (item / LIVE).write_text(json.dumps(silent))

        # Retry uploads again from zero, replacing the dead worker's record.
        (self.root / "upload-held").unlink()
        self.cli("retry", batch.name)
        self.held(batch)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            again = json.loads((item / LIVE).read_text())
            if again["pid"] not in (before["pid"], os.getpid()) and again["sent"] > 0:
                break
            time.sleep(.05)
        else:
            self.fail(f"retry did not restart the upload: {again}")
        self.assertGreater(again["started_at"], before["started_at"])
        fresh = self.status(batch, "--json")["upload"]
        self.assertEqual((fresh["stage"], fresh["sent"], fresh["total"]), ("uploading", again["sent"], size))
        self.hold.unlink()
        self.launched(batch)
        self.assertFalse((item / LIVE).exists())
        self.assertEqual(self.status(batch, "--json")["upload"]["stage"], "done")
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)

    def test_a_failed_upload_leaves_no_live_record(self):
        (self.root / "disconnect-later").touch()
        text = self.orca.read_text()
        self.orca.write_text(text.replace('            (fixture / "upload-held").touch()\n',
                                          '            sys.exit("Paired server disconnected")\n'))
        self.hold.unlink()
        batch = self.start()
        records = self.wait(batch, lambda rows: any(row.get("error") for row in rows))
        transfer, record = next(iter(records.items()))
        self.assertEqual(record["phase"], "snapshotted", record)
        self.assertIn("chunk", record["error"])
        deadline = time.monotonic() + 10
        while (batch / transfer / LIVE).exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertFalse((batch / transfer / LIVE).exists())
        row = self.status(batch, "--json")
        self.assertNotIn("upload", row)
        self.assertNotIn("upload_seconds", row)


@unittest.skipUnless(BINARY, "requires the native helper")
class FollowedUploadProgress(unittest.TestCase):
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    wait = test_offload.OffloadTests.wait
    write_config = test_offload.OffloadTests.write_config
    HOST = b"m\nLinux builder\nbuilder@ci\n"

    def setUp(self):
        test_guided.GuidedFlow.setUp(self)
        (self.source / "binary").write_bytes(os.urandom(1536 * 1024))
        # The destination takes the snapshot 64 KiB at a time, so the upload
        # lasts a few seconds over the test's stand-in for ssh.
        throttle = self.root / "throttle.py"
        throttle.write_text("import os, time\n"
                            "while True:\n"
                            "    data = os.read(0, 65536)\n"
                            "    if not data:\n"
                            "        break\n"
                            "    os.write(1, data)\n"
                            "    time.sleep(float(os.environ.get('THROTTLE', '0.2')))\n")
        ssh = self.root / "ssh"
        text = ssh.read_text()
        self.assertIn("    *) HOME=", text)
        ssh.write_text(text.replace("    *) HOME=", """    *"'_receive'"*) python3 "$OFFLOAD_FIXTURE/throttle.py" | HOME="$DEST_HOME" sh -c "$last" ;;
    *) HOME=""", 1))
        self.settings.update(control=str(self.source), extraShell=True, worktrees=[])
        (self.root / "orca.json").write_text(json.dumps(self.settings))

    def follow(self, **changes):
        result = subprocess.run([*self.program, "offload-here", "--follow"], env=dict(self.env, **changes),
                                input=self.HOST + b"\nyes\nyes\n", capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        return result.stdout.decode()

    def test_follow_prints_occasional_whole_lines_when_not_a_terminal(self):
        out = self.follow(LC_ALL="C")
        self.assertNotIn("\r", out)
        self.assertNotIn("\x1b", out)
        lines = out.splitlines()
        uploading = [line for line in lines if line.startswith("uploading")]
        # A line per 10 % at most, however often the upload is looked at.
        self.assertTrue(1 <= len(uploading) <= 11, out)
        percents = []
        for line in uploading:
            self.assertRegex(line, "^" + LINE + "$")
            percents.append(int(re.search(r"(\d+)%", line)[1]))
        self.assertEqual(percents, sorted(set(percents)), "progress only moves forward")
        self.assertTrue(all(later - earlier >= 10 for earlier, later in zip(percents, percents[1:])), percents)
        self.assertTrue(any(0 < percent < 100 for percent in percents), out)
        restoring = "upload done; the destination is restoring the workspace and launching the agent."
        summary = [line for line in lines if re.fullmatch(DONE, line)]
        self.assertEqual(len(summary), 1, out)
        launched = [line for line in lines if line.startswith("Launched on the destination")]
        self.assertEqual(len(launched), 1, out)
        if restoring in lines:
            self.assertLess(lines.index(uploading[-1]), lines.index(restoring))
            self.assertLess(lines.index(restoring), lines.index(summary[0]))
        self.assertLess(lines.index(uploading[-1]), lines.index(summary[0]))
        self.assertEqual(lines.index(summary[0]) + 1, lines.index(launched[0]))
        batch, = (self.client_home / ".orca-offload/batches").iterdir()
        record, = (json.loads(path.read_text()) for path in batch.glob("*/state.json"))
        self.assertGreater(record["upload_seconds"], 1)
        self.assertEqual(record["upload_bytes"], record["bytes"])
        self.assertFalse(list(batch.glob("*/" + LIVE)))
        status = json.loads(self.cli("status", "--json").stdout)["workspaces"][0]["upload"]
        self.assertEqual(status["summary"], summary[0])

    def test_follow_draws_block_characters_in_a_utf8_locale(self):
        out = self.follow(LC_ALL="C.UTF-8", THROTTLE="0.1")
        self.assertRegex(out, r"(?m)^uploading  \[[█░]{10}\] +\d+%  ")
        self.assertNotRegex(out, BAR)

    def test_follow_redraws_one_line_on_a_terminal(self):
        import pty
        master, slave = pty.openpty()
        process = subprocess.Popen([*self.program, "offload-here", "--follow"], env=dict(self.env, LC_ALL="C"),
                                   stdin=subprocess.PIPE, stdout=slave, stderr=subprocess.PIPE)
        os.close(slave)
        chunks = []

        def drain():
            while True:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    break
                if not data:
                    break
                chunks.append(data)

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        try:
            _, errors = process.communicate(self.HOST + b"\nyes\nyes\n", timeout=90)
        finally:
            process.kill()
            process.wait()
        reader.join(10)
        os.close(master)
        self.assertEqual(process.returncode, 0, errors.decode())
        out = b"".join(chunks).decode()
        redraws = re.findall("\r(" + LINE + ")\x1b\\[K", out)
        self.assertGreaterEqual(len(redraws), 2, repr(out))
        self.assertGreater(len(set(redraws)), 1, "the line changes as the upload advances")
        # Redrawn in place: no upload line ends in a newline of its own.
        self.assertNotRegex(out, LINE + "\r?\n")
        # The line is erased before anything permanent is printed after it.
        tail = out[out.rindex(redraws[-1]):]
        self.assertRegex(tail, "\r\x1b\\[K")
        self.assertRegex(tail, DONE + "\r\nLaunched on the destination")


if __name__ == "__main__":
    unittest.main()
