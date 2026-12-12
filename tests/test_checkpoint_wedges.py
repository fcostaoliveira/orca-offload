"""A handoff that cannot finish must always leave a way out, and Review must show what it approves."""
import json
import os
from pathlib import Path
import sys
import unittest

import test_checkpoint_review as fixtures
import test_offload


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires native helper")
class WedgeTests(unittest.TestCase):
    setUp = fixtures.CheckpointReviewTests.setUp
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    start = test_offload.OffloadTests.start
    wait = test_offload.OffloadTests.wait
    write_config = test_offload.OffloadTests.write_config
    settings = fixtures.CheckpointReviewTests.settings
    prepared = fixtures.CheckpointReviewTests.prepared
    finished_worker = fixtures.CheckpointReviewTests.finished_worker
    assert_source_open = fixtures.CheckpointReviewTests.assert_source_open
    sentinel = fixtures.CheckpointReviewTests.sentinel
    approve_fixture_checkpoints = False

    def state(self, transfer):
        return json.loads((transfer / "state.json").read_text())

    def failed(self, batch):
        rows = self.wait(batch, lambda rows: any(r.get("error") for r in rows))
        self.finished_worker(batch)
        return next(iter(rows.values()))

    def closed_with_lost_reply(self):
        batch, transfer = self.prepared()
        self.settings(loseCloseReply=True)
        self.cli("review", batch.name, payload=b"yes\n")
        row = self.failed(batch)
        self.settings(loseCloseReply=False)
        return batch, transfer, row

    def closes(self):
        return len((self.root / "closed").read_text().splitlines())

    def new_batch_is_admitted(self):
        # The fixture source is closed, so the new batch fails its own source
        # check. Admission is what the old batch must no longer block.
        new = self.start()
        self.failed(new)
        self.cli("abandon", new.name)

    # Findings 1 and 3: a lost close reply.
    def test_lost_close_reply_is_recovered_on_retry_without_a_second_close(self):
        batch, transfer, row = self.closed_with_lost_reply()
        self.assertIn("close reply was lost", row["error"])
        self.assertIn(f"abandon {batch.name}", row["error"])
        self.assertNotIn("next_step", row)
        self.cli("_worker", batch)
        self.assertEqual(self.state(transfer)["phase"], "launched", self.state(transfer))
        self.assertIn("inferred", json.loads((transfer / "close-confirmed.json").read_text()))
        self.assertEqual(self.closes(), 1)
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)

    def test_lost_close_reply_does_not_transfer_changed_files_and_can_be_abandoned(self):
        batch, transfer, _ = self.closed_with_lost_reply()
        (self.source / "story").write_text("Harmless edit after the close.\n")
        self.cli("_worker", batch)
        row = self.state(transfer)
        self.assertIn("source changed since checkpoint review", row["error"])
        self.assertIn(f"abandon {batch.name}", row["error"])
        self.assertFalse((self.root / "launches").exists())
        output = self.cli("abandon", batch.name).stdout.decode()
        self.assertIn("did not launch an agent", output)
        self.assertIn(f"cd '{self.source}' && codex resume --last", output)
        self.new_batch_is_admitted()

    def test_abandon_after_close_request_names_the_claude_resume_command(self):
        self.settings(agentIdentity="claude")
        self.item = dict(self.item, agent="claude")
        self.write_config(self.item)
        batch, _, _ = self.closed_with_lost_reply()
        output = self.cli("abandon", batch.name).stdout.decode()
        self.assertIn(f"cd '{self.source}' && claude --continue", output)
        self.assertTrue((batch / "abandoned.json").exists())

    def test_abandon_after_close_request_names_the_vibe_resume_command(self):
        self.settings(agentIdentity="mistral-vibe")
        self.item = dict(self.item, agent="mistral-vibe")
        self.write_config(self.item)
        batch, _, _ = self.closed_with_lost_reply()
        output = self.cli("abandon", batch.name).stdout.decode()
        self.assertIn(f"cd '{self.source}' && vibe --continue", output)

    def test_decline_after_close_request_says_so_and_releases_the_workspace(self):
        batch, transfer, _ = self.closed_with_lost_reply()
        output = self.cli("review", batch.name, payload=b"no\n").stdout.decode()
        self.assertIn("close of this source session was already requested", output)
        self.assertNotIn("Approval permits closing this source", output)
        row = self.state(transfer)
        self.assertEqual(row["phase"], "review-declined")
        self.assertIn("declined after the source close was requested", row["error"])
        self.assertIn("codex resume --last", row["next_step"])
        self.new_batch_is_admitted()

    # Finding 2: the pane is listed again after the close.
    def test_pane_restored_after_confirmed_close_does_not_block_the_transfer(self):
        batch, transfer = self.prepared()
        self.settings(respawnAfterClose=True)
        self.cli("review", batch.name, payload=b"yes\n")
        rows = self.wait(batch, lambda rows: any(r.get("error") or r["phase"] == "launched" for r in rows))
        row, = rows.values()
        self.assertEqual(row["phase"], "launched", row)
        self.assertIn("after the reviewed session was closed", row["source_warning"])
        self.assertEqual(self.closes(), 1)

    def test_pane_restored_after_lost_close_reply_is_not_the_reviewed_session(self):
        batch, transfer, _ = self.closed_with_lost_reply()
        self.settings(respawnAfterClose=True)
        self.cli("_worker", batch)
        row = self.state(transfer)
        self.assertEqual(row["phase"], "launched", row)
        self.assertIn("source_warning", row)
        self.assertEqual(self.closes(), 1)

    # Abandon: one rule, decided by whether the destination can have launched.
    def test_abandon_after_failed_upload_marks_the_destination_and_releases(self):
        batch, transfer = self.prepared()
        self.git(self.repo, "remote", "set-url", "origin", str(self.root / "another origin"))
        self.cli("review", batch.name, payload=b"yes\n")
        row = self.failed(batch)
        self.assertIn("origin mismatch", row["error"])
        self.assertEqual(self.closes(), 1)
        output = self.cli("abandon", batch.name).stdout.decode()
        self.assertIn("codex resume --last", output)
        record = self.server_home / ".orca-offload/incoming" / transfer.name / "state.json"
        self.assertEqual(json.loads(record.read_text())["phase"], "abandoned")
        # A late receive for the abandoned transfer can no longer launch.
        payload = (transfer / "snapshot.zip").read_bytes()
        self.git(self.repo, "remote", "set-url", "origin", str(self.source))
        import hashlib
        late = self.command(sys.executable, str(self.server), "_receive", transfer.name, "fixture",
                            str(self.repo), hashlib.sha256(payload).hexdigest(), payload=payload, success=False)
        self.assertFalse((self.root / "launches").exists(), late.stderr)
        self.new_batch_is_admitted()

    def test_abandon_refuses_when_launch_is_unknown_and_force_prints_receipts(self):
        (self.root / "lose-launch-reply").touch()
        batch, transfer = self.prepared()
        self.cli("review", batch.name, payload=b"yes\n")
        self.failed(batch)
        refused = self.cli("abandon", batch.name, success=False).stderr.decode()
        self.assertIn("destination phase: launching", refused)
        self.assertIn(f"~/.orca-offload/incoming/{transfer.name}/state.json", refused)
        self.assertIn("orca terminal list --worktree", refused)
        self.assertIn(f"abandon {batch.name} --force", refused)
        self.assertFalse((batch / "abandoned.json").exists())
        record = self.server_home / ".orca-offload/incoming" / transfer.name / "state.json"
        self.assertEqual(json.loads(record.read_text())["phase"], "launching")
        result = self.cli("abandon", batch.name, "--force")
        forced = result.stdout.decode()
        for stream in (forced, result.stderr.decode()):
            self.assertIn("WARNING:", stream)
            self.assertIn("MAY STILL LAUNCH IT (destination phase: launching)", stream)
            self.assertIn("Do not resume the source agent until the destination has been checked", stream)
        self.assertLess(forced.index("WARNING:"), forced.index("Abandoned batch"))
        self.assertIn("close-confirmed.json: {", forced)
        self.assertIn("review-binding.json: {", forced)
        self.assertIn("codex resume --last", forced)
        self.assertTrue(json.loads((batch / "abandoned.json").read_text())["forced"])
        self.assertEqual(json.loads(record.read_text())["phase"], "launching")
        self.new_batch_is_admitted()

    def upload_failed_before_launch(self):
        batch, transfer = self.prepared()
        self.git(self.repo, "remote", "set-url", "origin", str(self.root / "another origin"))
        self.cli("review", batch.name, payload=b"yes\n")
        self.assertIn("origin mismatch", self.failed(batch)["error"])
        return batch, transfer

    def test_forced_abandon_still_marks_the_destination_so_a_late_receive_cannot_launch(self):
        batch, transfer = self.upload_failed_before_launch()
        result = self.cli("abandon", batch.name, "--force")
        self.assertNotIn(b"WARNING", result.stdout + result.stderr)
        self.assertIn(b"marked so it cannot", result.stdout)
        record = self.server_home / ".orca-offload/incoming" / transfer.name / "state.json"
        self.assertEqual(json.loads(record.read_text())["phase"], "abandoned")
        self.assertIn(b"codex resume --last", result.stdout)

    def test_forced_abandon_warns_loudly_when_the_destination_is_unreachable(self):
        batch, transfer = self.upload_failed_before_launch()
        self.server.write_text("#!/bin/sh\necho harmless fixture outage >&2\nexit 1\n")
        result = self.cli("abandon", batch.name, "--force")
        self.assertIn(b"WARNING:", result.stderr)
        self.assertIn(b"could not be reached", result.stdout)
        self.assertIn(b"Do not resume the source agent until the destination has been checked", result.stdout)
        self.assertIn(b"Check the destination before resuming", result.stdout)
        self.assertTrue(json.loads((batch / "abandoned.json").read_text())["forced"])

    def test_abandon_prints_no_resume_command_while_the_agent_is_still_open(self):
        batch, transfer = self.prepared()
        self.settings(ptyKilled=False)
        self.cli("review", batch.name, payload=b"yes\n")
        self.assertIn("PTY stop is unconfirmed", self.failed(batch)["error"])
        self.assertTrue((transfer / "close-requested.json").exists())
        output = self.cli("abandon", batch.name).stdout.decode()
        self.assertIn("still open", output)
        self.assertIn("test-terminal", output)
        self.assertNotIn("resume --last", output)

    def test_closed_source_pane_before_any_close_request_names_abandon(self):
        batch, transfer = self.prepared()
        self.settings(idleWorktrees=[str(self.source)])
        self.cli("review", batch.name, payload=b"yes\n")
        row = self.failed(batch)
        self.assertIn("expected one local Claude, Codex or Mistral Vibe terminal", row["error"])
        self.assertIn(f"abandon {batch.name}", row["error"])
        self.assertIn("left open; nothing to resume", self.cli("abandon", batch.name).stdout.decode())

    def test_destination_reports_launch_possibility_by_phase(self):
        incoming = self.server_home / ".orca-offload/incoming"
        ask = lambda transfer, mode: json.loads(self.command(
            sys.executable, str(self.server), "_abandon-transfer", transfer, mode).stdout)
        absent = "1" * 32
        self.assertEqual(ask(absent, "check")["phase"], "absent")
        self.assertFalse((incoming / absent).exists())
        for number, (phase, possible) in enumerate({"creating": False, "prepared": False, "restoring": False,
                                                    "launching": True, "delivery-review": True,
                                                    "launched": True}.items()):
            transfer = f"{number:032x}"
            (incoming / transfer).mkdir(parents=True)
            record = incoming / transfer / "state.json"
            record.write_text(json.dumps({"phase": phase, "path": "/fixture/worktree"}))
            self.assertEqual(ask(transfer, "check")["launch_possible"], possible, phase)
            self.assertEqual(json.loads(record.read_text())["phase"], phase)
            self.assertEqual(ask(transfer, "commit")["launch_possible"], possible, phase)
            saved = json.loads(record.read_text())
            self.assertEqual(saved["phase"], phase if possible else "abandoned")
            self.assertEqual(saved["path"], "/fixture/worktree")
        self.assertEqual(ask(absent, "commit")["launch_possible"], False)
        self.assertEqual(json.loads((incoming / absent / "state.json").read_text())["phase"], "abandoned")

    def test_abandon_argument_validation(self):
        batch, _ = self.prepared()
        for extra in (("--forced",), ("--force", "--force")):
            self.assertIn(b"invalid arguments", self.cli("abandon", batch.name, *extra, success=False).stderr)
        self.cli("abandon", batch.name)

    # Finding 5: proof that the checkpoint turn started.
    def test_prompt_left_in_the_input_box_is_reported_and_its_late_note_adopted(self):
        self.settings(noTurnStart=True)
        batch = self.start()
        row = self.failed(batch)
        self.assertIn("no turn started", row["error"])
        self.assertIn(f"abandon {batch.name}", row["error"])
        transfer = next(batch.glob("*/state.json")).parent
        self.cli("_worker", batch)
        self.assertIn("Previous checkpoint request was sent", self.state(transfer)["error"])
        request = Path(json.loads((transfer / "checkpoint-requested.json").read_text())["path"])
        request.write_text("Harmless note written after the user submitted the prompt.\n")
        self.cli("_worker", batch)
        self.assertEqual(self.state(transfer)["phase"], "awaiting-review", self.state(transfer))
        self.assertEqual(len((self.root / "sent").read_text().splitlines()), 1)
        self.assert_source_open()

    def test_ambiguous_send_is_reissued_once_by_request_id_never_typed_again(self):
        self.settings(ambiguousSend=True)
        batch, _ = self.prepared()
        self.assertEqual((self.root / "sent").read_text().splitlines(), ["test-terminal"])
        self.assertEqual((self.root / "send-retries").read_text().splitlines(), ["fixture-retry-1"])

    # Findings 6 and 10: a slow agent.
    def test_checkpoint_timeout_keeps_the_attempt_and_retry_adopts_the_late_note(self):
        self.env["ORCA_OFFLOAD_CHECKPOINT_TIMEOUT_SECONDS"] = "1"
        self.settings(skipNote=True)
        batch = self.start()
        row = self.failed(batch)
        self.assertIn("checkpoint timed out after 1s", row["error"])
        self.assertIn(f"abandon {batch.name}", row["error"])
        transfer = next(batch.glob("*/state.json")).parent
        request = Path(json.loads((transfer / "checkpoint-requested.json").read_text())["path"])
        self.assertTrue(request.parent.is_dir())
        self.assertNotIn(b".orca-offload-", self.git(self.source, "status", "--porcelain", "--untracked-files=all"))
        self.cli("_worker", batch)
        row = self.state(transfer)
        self.assertIn("Previous checkpoint request was sent", row["error"])
        self.assertIn(f"abandon {batch.name}", row["error"])
        request.write_text("Harmless late note.\n")
        self.cli("_worker", batch)
        self.assertEqual(self.state(transfer)["phase"], "awaiting-review", self.state(transfer))
        self.assertEqual((transfer / "handoff.md").read_text(), "Harmless late note.\n")
        self.assertFalse(request.parent.exists())
        self.assertEqual(len((self.root / "sent").read_text().splitlines()), 1)

    def test_late_note_from_a_restarted_session_is_not_adopted(self):
        self.env["ORCA_OFFLOAD_CHECKPOINT_TIMEOUT_SECONDS"] = "1"
        self.settings(skipNote=True)
        batch = self.start()
        self.failed(batch)
        transfer = next(batch.glob("*/state.json")).parent
        request = Path(json.loads((transfer / "checkpoint-requested.json").read_text())["path"])
        request.write_text("Harmless note from another session.\n")
        self.settings(terminalOverrides={"incarnationId": "different-fixture-session"})
        self.cli("_worker", batch)
        self.assertIn("no longer running", self.state(transfer)["error"])
        self.assertFalse((transfer / "handoff.md").exists())
        self.cli("abandon", batch.name)
        self.assertFalse(request.parent.exists())

    def test_invalid_checkpoint_timeout_is_rejected_before_the_request(self):
        self.env["ORCA_OFFLOAD_CHECKPOINT_TIMEOUT_SECONDS"] = "0"
        batch = self.start()
        self.assertIn("between 1 and 86400", self.failed(batch)["error"])
        self.assertFalse((self.root / "sent").exists())

    def test_attempt_directory_is_excluded_from_git_before_the_request(self):
        batch, _ = self.prepared()
        exclude = (self.source / ".git/info/exclude").read_text().splitlines()
        self.assertEqual(exclude.count(".orca-offload-*/"), 1)

    # Finding 8: the last look before close.
    def test_agent_working_again_before_close_is_left_open(self):
        batch, transfer = self.prepared()
        self.settings(busyFromWait=4)
        self.cli("review", batch.name, payload=b"yes\n")
        row = self.failed(batch)
        self.assertIn("working again after approval", row["error"])
        self.assertFalse((transfer / "close-requested.json").exists())
        self.assert_source_open()

    def test_edit_made_during_the_approved_comparison_blocks_close(self):
        batch, transfer = self.prepared()
        self.settings(mutateOnWait={"n": 4, "path": str(self.source / "story"), "text": "Harmless late edit.\n"})
        self.cli("review", batch.name, payload=b"yes\n")
        row = self.failed(batch)
        self.assertIn("source changed since checkpoint review", row["error"])
        self.assertFalse((transfer / "close-requested.json").exists())
        self.assert_source_open()

    # Finding 11: errors that say what to do.
    def test_unsuccessful_orca_reply_reports_its_message(self):
        self.settings(unsuccessful={"command": ["terminal", "list"], "message": "Harmless fixture refusal"})
        result = self.cli("preview", self.config, success=False)
        self.assertIn(b"unsuccessful response: Harmless fixture refusal", result.stderr)

    def test_note_that_is_not_utf8_names_the_problem_and_the_way_out(self):
        self.settings(checkpointNoteHex="ff fe 68 61 72 6d 6c 65 73 73".replace(" ", ""))
        batch = self.start()
        row = self.failed(batch)
        self.assertIn("not valid UTF-8", row["error"])
        self.assertIn(f"abandon {batch.name}", row["error"])

    def test_restarted_session_errors_name_abandon(self):
        batch, _ = self.prepared()
        self.settings(terminalOverrides={"incarnationId": "different-fixture-session"})
        self.cli("review", batch.name, payload=b"yes\n")
        self.assertIn(f"abandon {batch.name}", self.failed(batch)["error"])


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires native helper")
class ReviewAccuracyTests(unittest.TestCase):
    setUp = fixtures.CheckpointReviewTests.setUp
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    start = test_offload.OffloadTests.start
    wait = test_offload.OffloadTests.wait
    write_config = test_offload.OffloadTests.write_config
    settings = fixtures.CheckpointReviewTests.settings
    prepared = fixtures.CheckpointReviewTests.prepared
    finished_worker = fixtures.CheckpointReviewTests.finished_worker
    assert_source_open = fixtures.CheckpointReviewTests.assert_source_open
    sentinel = fixtures.CheckpointReviewTests.sentinel
    approve_fixture_checkpoints = False

    # Finding 4.
    def test_review_lists_untracked_files_left_out_of_the_snapshot(self):
        (self.source / "new_module.py").write_text("print('harmless fixture')\n")
        batch, transfer = self.prepared()
        (self.source / "later_module.py").write_text("print('harmless fixture')\n")
        output = self.cli("review", batch.name, payload=b"\n").stdout.decode()
        left = next(line for line in output.splitlines() if "NOT in this snapshot" in line)
        for name in ("new_module.py", "later_module.py", "excluded file"):
            self.assertIn(name, left)
        self.assertNotIn("selected file", left)
        self.assertNotIn(".orca-offload-", output)
        self.assertNotIn("ignored-secret", output)
        self.assertIn(f"Snapshot: {(transfer / 'snapshot.zip').stat().st_size} bytes", output)
        self.assertIn('Untracked files in this snapshot: ["selected file"]', output)
        self.assertIn('Staged: "story"', output)
        self.assertIn('Unstaged: "binary"', output)

    # Finding 7.
    def test_review_keeps_text_readable_and_escapes_only_what_can_mislead(self):
        self.settings(checkpointNote="Próximo passo — não reiniciar ✅\n次の手順\nsafe‮txt.exe​ \\x1b \x1b[2J\n")
        batch, _ = self.prepared()
        output = self.cli("review", batch.name, payload=b"\n").stdout.decode()
        lines = [line for line in output.splitlines() if line.startswith("| ")]
        self.assertEqual(lines[0], "| Próximo passo — não reiniciar ✅")
        self.assertEqual(lines[1], "| 次の手順")
        self.assertEqual(lines[2], "| safe\\u{202e}txt.exe\\u{200b} \\\\x1b \\u{1b}[2J")

    # Finding 9.
    def test_one_unreadable_item_does_not_block_the_others(self):
        second = self.root / "second source"
        self.git(self.root, "clone", str(self.source), str(second))
        self.write_config(self.item, dict(self.item, source=str(second), include_untracked=[]))
        batch = self.start()
        self.wait(batch, lambda rows: len(list(rows)) == 2 and all(r["phase"] == "awaiting-review" for r in rows))
        self.finished_worker(batch)
        first, other = [batch / item["id"] for item in json.loads((batch / "config.json").read_text())["workspaces"]]
        (first / "handoff.md").write_text("Harmless changed fixture note.\n")
        result = self.cli("review", batch.name, payload=b"yes\n", success=False)
        self.assertIn(b"changed since review preparation", result.stderr)
        self.assertIn(b"Approved checkpoints queued", result.stdout)
        self.assertFalse((first / "review-approved.json").exists())
        self.wait(batch, lambda rows: any(r["phase"] == "launched" for r in rows))
        self.finished_worker(batch)
        self.assertEqual(json.loads((other / "state.json").read_text())["phase"], "launched")

    def test_refusal_interrupted_before_its_state_update_is_completed(self):
        batch, transfer = self.prepared()
        (transfer / "review-declined.json").write_text((transfer / "review-binding.json").read_text())
        output = self.cli("review", batch.name, payload=b"yes\n").stdout.decode()
        self.assertIn("Earlier refusal recorded", output)
        self.assertEqual(json.loads((transfer / "state.json").read_text())["phase"], "review-declined")
        self.assertFalse((transfer / "review-approved.json").exists())
        self.assert_source_open()
        new = self.start()
        rows = self.wait(new, lambda rows: any(r.get("error") or r["phase"] == "awaiting-review" for r in rows))
        self.assertEqual(next(iter(rows.values()))["phase"], "awaiting-review")
        self.finished_worker(new)
        self.cli("abandon", new.name)
