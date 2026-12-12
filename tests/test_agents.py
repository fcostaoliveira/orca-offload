"""Agent identity survives selection, snapshot, restore and acknowledged launch."""
import io
import json
import hashlib
import os
import sys
import unittest
import uuid
from zipfile import ZipFile

import test_offload


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires native helper")
class AgentTests(unittest.TestCase):
    setUp = test_offload.OffloadTests.setUp
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    write_config = test_offload.OffloadTests.write_config
    start = test_offload.OffloadTests.start
    wait = test_offload.OffloadTests.wait

    def claude(self):
        p = self.root / "orca.json"
        settings = json.loads(p.read_text())
        settings.update(agentIdentity="claude", omitVerdict=True)
        p.write_text(json.dumps(settings))
        self.item["agent"] = "claude"
        self.write_config(self.item)
        # A Claude-only destination must not require Codex authentication.
        (self.root / "codex").write_text("#!/bin/sh\nexit 127\n")

    def test_claude_snapshot_and_launch_preserve_provider(self):
        self.claude()
        batch = self.start()
        rows = self.wait(batch, lambda rows: any(r.get("error") or r["phase"] == "launched" for r in rows))
        transfer, record = next(iter(rows.items()))
        self.assertEqual(record["phase"], "launched", record)
        self.assertEqual((self.root / "launched-agents").read_text().splitlines(), ["claude"])
        with ZipFile(batch / transfer / "snapshot.zip") as z:
            self.assertEqual(json.loads(z.read("manifest.json"))["agent"], "claude")
        self.assertEqual(len((self.root / "sent").read_text().splitlines()), 1)

    def vibe(self):
        p = self.root / "orca.json"
        settings = json.loads(p.read_text())
        settings.update(agentIdentity="mistral-vibe", omitVerdict=True)
        p.write_text(json.dumps(settings))
        self.item["agent"] = "mistral-vibe"
        self.write_config(self.item)
        # A Vibe-only destination needs neither Codex nor Claude.
        for other in ("codex", "claude"):
            (self.root / other).write_text("#!/bin/sh\nexit 127\n")

    def test_vibe_snapshot_and_launch_preserve_provider(self):
        self.vibe()
        batch = self.start()
        rows = self.wait(batch, lambda rows: any(r.get("error") or r["phase"] == "launched" for r in rows))
        transfer, record = next(iter(rows.items()))
        self.assertEqual(record["phase"], "launched", record)
        self.assertEqual((self.root / "launched-agents").read_text().splitlines(), ["mistral-vibe"])
        with ZipFile(batch / transfer / "snapshot.zip") as z:
            self.assertEqual(json.loads(z.read("manifest.json"))["agent"], "mistral-vibe")

    def test_missing_vibe_blocks_preview_and_close(self):
        self.vibe()
        (self.root / "vibe").write_text("#!/bin/sh\nexit 127\n")
        preview = self.cli("preview", self.config, success=False)
        self.assertIn(b"Destination mistral-vibe is not ready", preview.stderr)
        self.assertFalse((self.root / "sent").exists())
        self.assertFalse((self.root / "closed").exists())

    def test_missing_claude_login_blocks_preview_and_close(self):
        self.claude()
        (self.root / "claude").write_text("#!/bin/sh\nexit 1\n")
        preview = self.cli("preview", self.config, success=False)
        self.assertIn(b"Destination claude is not ready", preview.stderr)
        batch = self.start()
        rows = self.wait(batch, lambda rows: any(r.get("error") for r in rows))
        self.assertIn("Destination claude is not ready", next(iter(rows.values()))["error"])
        self.assertFalse((self.root / "sent").exists())
        self.assertFalse((self.root / "closed").exists())

    def test_provider_change_after_selection_does_not_close_source(self):
        self.claude()
        self.item["agent"] = "codex"
        self.write_config(self.item)
        self.cli("preview", self.config, success=False)
        self.assertFalse((self.root / "closed").exists())

    def test_unknown_snapshot_agent_rejected_before_destination_creation(self):
        batch = self.start()
        rows = self.wait(batch, lambda rows: any(r.get("error") or r["phase"] == "launched" for r in rows))
        transfer, row = next(iter(rows.items()))
        self.assertEqual(row["phase"], "launched", row)
        altered = io.BytesIO()
        with ZipFile(batch / transfer / "snapshot.zip") as original, ZipFile(altered, "w") as new:
            for entry in original.infolist():
                data = original.read(entry.filename)
                if entry.filename == "manifest.json":
                    manifest = json.loads(data)
                    manifest["agent"] = "sh"
                    data = json.dumps(manifest).encode()
                new.writestr(entry, data)
        payload = altered.getvalue()
        uid = uuid.uuid4().hex
        self.command(sys.executable, str(self.server), "_receive", uid, "fixture", str(self.repo),
                     hashlib.sha256(payload).hexdigest(), payload=payload, success=False)
        self.assertFalse((self.root / ("offload-" + uid[:16])).exists())
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)
