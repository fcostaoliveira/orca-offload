"""Failures that must surface before the source closes, or stay retryable after."""
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest

import test_offload


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires the native helper")
class TransferSafetyTests(unittest.TestCase):
    setUp = test_offload.OffloadTests.setUp
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    write_config = test_offload.OffloadTests.write_config
    start = test_offload.OffloadTests.start
    wait = test_offload.OffloadTests.wait

    def settled(self, batch):
        records = self.wait(batch, lambda rows: any(
            row.get("error") or row["phase"] == "launched" for row in rows))
        record, = records.values()
        return record

    def launched(self):
        record = self.settled(self.start())
        self.assertEqual(record["phase"], "launched", record)
        return record

    def closed(self):
        marker = self.root / "closed"
        return marker.read_text().splitlines() if marker.exists() else []

    def assert_refused_before_close(self, expected):
        preview = self.cli("preview", self.config, success=False)
        self.assertIn(expected, preview.stderr.decode())
        record = self.settled(self.start())
        self.assertIn(expected, record.get("error", ""), record)
        self.assertEqual(self.closed(), [])
        self.assertFalse((self.root / "launches").exists())

    # --- a restore that fails only on the destination ---

    def fail_destination_restore(self, stuck=False):
        """Reject the destination's move to the transferred commit.

        Worktree creation and the rollback never set that commit, so only the
        restore step fails, after the source has been closed.
        """
        head = self.git(self.source, "rev-parse", "HEAD").decode().strip()
        flag = self.root / "fail-restore"
        flag.touch()
        hooks = Path(self.git(self.repo, "rev-parse", "--absolute-git-dir").decode().strip()) / "hooks"
        hooks.mkdir(exist_ok=True)
        hook = hooks / "reference-transaction"
        leftover = "mkdir -p stuck && : > stuck/file && chmod 555 stuck; " if stuck else ""
        hook.write_text(
            "#!/bin/sh\n[ \"$1\" = prepared ] || exit 0\n"
            f"while read old new ref; do\n  if [ \"$new\" = {head} ] && [ -e '{flag}' ]; then\n"
            f"    {leftover}echo 'fixture restore refusal' >&2; exit 1\n  fi\ndone\nexit 0\n")
        hook.chmod(0o755)
        return flag

    def test_reported_restore_failure_resets_destination_and_stays_retryable(self):
        flag = self.fail_destination_restore()
        batch = self.start()
        record = self.settled(batch)
        self.assertEqual(self.closed(), ["test-terminal"])
        self.assertIn("was reset and nothing was launched", record["error"])
        self.assertIn("fixture restore refusal", record["error"])
        self.assertFalse((self.root / "launches").exists())
        incoming, = (self.server_home / ".orca-offload" / "incoming").glob("*/state.json")
        receipt = json.loads(incoming.read_text())
        self.assertEqual(receipt["phase"], "prepared")
        worktree = Path(receipt["path"])
        self.assertEqual(self.git(worktree, "rev-parse", "HEAD").decode().strip(),
                         receipt["initial_head"])
        self.assertEqual(self.git(worktree, "status", "--porcelain", "--ignored",
                                  "--untracked-files=all"), b"")

        # A deterministic cause fails identically, and is still not stranded.
        self.cli("retry", batch.name)
        request = json.loads((batch / "worker-request.json").read_text())["id"]

        def finished(_rows):
            claim = batch / "worker-claimed.json"
            return claim.exists() and json.loads(claim.read_text()) == {"id": request, "finished": True}
        record, = self.wait(batch, finished).values()
        self.assertIn("was reset and nothing was launched", record["error"])
        self.assertEqual(json.loads(incoming.read_text())["phase"], "prepared")

        flag.unlink()
        self.cli("retry", batch.name)
        records = self.wait(batch, lambda rows: any(row["phase"] == "launched" for row in rows))
        record, = records.values()
        self.assertEqual(Path(record["path"]), worktree)
        self.assertEqual((worktree / "story").read_text(), "unstaged\n")
        self.assertEqual(self.closed(), ["test-terminal"])
        self.assertEqual(len((self.root / "launches").read_text().splitlines()), 1)

    def test_restore_failure_that_repeats_can_be_abandoned_after_the_reset(self):
        # A deterministic cause, like a case collision, fails on every retry.
        self.fail_destination_restore()
        batch = self.start()
        record = self.settled(batch)
        self.assertIn("was reset and nothing was launched", record["error"])
        self.assertIn("abandon the batch", record["error"])
        self.assertEqual(self.closed(), ["test-terminal"])
        incoming, = (self.server_home / ".orca-offload" / "incoming").glob("*/state.json")
        worktree = json.loads(incoming.read_text())["path"]

        output = self.cli("abandon", batch.name).stdout.decode()
        self.assertIn(f"Abandoned batch {batch.name}", output)
        self.assertIn("did not launch an agent", output)
        self.assertIn(f"cd '{self.source}' && codex resume --last", output)
        self.assertIn(worktree, output)
        receipt = json.loads(incoming.read_text())
        self.assertEqual((receipt["phase"], receipt["abandoned_from"]), ("abandoned", "prepared"))
        self.assertFalse((self.root / "launches").exists())
        self.cli("retry", batch.name, success=False)

        # The user resumes the agent on the untouched source and offloads again.
        self.assertEqual((self.source / "story").read_text(), "unstaged\n")
        for marker in self.root.glob("closed-*"):
            marker.unlink()
        (self.root / "fail-restore").unlink()
        again = self.launched()
        self.assertNotEqual(again["path"], worktree)
        self.assertEqual((Path(again["path"]) / "story").read_text(), "unstaged\n")

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_restore_failure_that_cannot_be_reset_keeps_refusing(self):
        self.fail_destination_restore(stuck=True)

        def release():
            for directory in self.root.glob("offload-*/stuck"):
                directory.chmod(stat.S_IRWXU)
        self.addCleanup(release)
        batch = self.start()
        record = self.settled(batch)
        incoming, = (self.server_home / ".orca-offload" / "incoming").glob("*/state.json")
        receipt = json.loads(incoming.read_text())
        self.assertEqual(receipt["phase"], "restoring")
        self.assertIn("could not be reset", record["error"])
        self.assertIn(receipt["path"], record["error"])
        self.assertIn(str(incoming), record["error"])

        (self.root / "fail-restore").unlink()
        self.cli("retry", batch.name)
        records = self.wait(batch, lambda rows: any(
            "Previous restoring result is unknown" in row.get("error", "") for row in rows))
        record, = records.values()
        self.assertIn(receipt["path"], record["error"])
        self.assertFalse((self.root / "launches").exists())

    # --- destination capabilities, checked before close ---

    def report_capabilities(self, **capabilities):
        """Make the fixture destination report another filesystem's capabilities."""
        body = self.server.read_text()
        self.server.write_text(body.replace(
            "import os, runpy, sys\n",
            "import os, runpy, sys, json, subprocess\n"
            "if sys.argv[1:2] == ['_base']:\n"
            f"    env = dict(os.environ, HOME={str(self.server_home)!r}, ORCA_BIN={str(self.orca)!r},\n"
            f"               OFFLOAD_FIXTURE={str(self.root)!r}, PATH={self.env['PATH']!r},\n"
            f"               GIT_CONFIG_GLOBAL={os.devnull!r}, GIT_CONFIG_NOSYSTEM='1')\n"
            f"    reply = subprocess.run([{self.program[0]!r}] + sys.argv[1:], env=env,\n"
            "                           capture_output=True)\n"
            "    sys.stderr.buffer.write(reply.stderr)\n"
            "    if reply.returncode: sys.exit(reply.returncode)\n"
            "    value = json.loads(reply.stdout)\n"
            f"    capabilities = {capabilities!r}\n"
            "    if capabilities.get('omit'): value.pop('capabilities', None)\n"
            "    else: value['capabilities'].update(capabilities)\n"
            "    print(json.dumps(value)); sys.exit(0)\n", 1))

    def test_destination_reports_its_filesystem_capabilities(self):
        head = self.git(self.source, "rev-parse", "HEAD").decode().strip()
        reply = json.loads(self.command(str(self.server), "_base", str(self.repo), "fixture",
                                        head).stdout)
        git_dir = Path(self.git(self.repo, "rev-parse", "--absolute-git-dir").decode().strip())
        self.assertEqual(reply["capabilities"]["probed"], [str(git_dir)])
        self.assert_capabilities_match(reply["capabilities"], git_dir)

    def assert_capabilities_match(self, capabilities, directory):
        """Compare the report with what this filesystem does with the same names."""
        scratch = Path(tempfile.mkdtemp(dir=directory))
        self.addCleanup(shutil.rmtree, scratch)
        (scratch / "CaseProbe").touch()
        (scratch / "caf\u00e9").touch()
        try:
            os.close(os.open(os.fsencode(scratch) + b"/raw-\xff", os.O_CREAT | os.O_WRONLY))
            rejects_raw_names = False
        except OSError:
            rejects_raw_names = True
        self.assertEqual(capabilities["case_insensitive"], (scratch / "caseprobe").exists())
        self.assertEqual(capabilities["normalization_insensitive"],
                         (scratch / "cafe\u0301").exists())
        self.assertEqual(capabilities["utf8_names_only"], rejects_raw_names)
        self.assertEqual(list(Path(directory).glob(".orca-offload-probe-*")), [])

    def test_capabilities_are_measured_where_worktrees_are_created(self):
        # Orca keeps worktrees outside the repository, possibly on another volume.
        volume = self.root / "worktree volume"
        volume.mkdir()
        self.git(self.repo, "worktree", "add", "-q", "-b", "earlier", str(volume / "earlier"))
        head = self.git(self.source, "rev-parse", "HEAD").decode().strip()
        reply = json.loads(self.command(str(self.server), "_base", str(self.repo), "fixture",
                                        head).stdout)
        self.assertEqual(reply["capabilities"]["probed"], [str(volume)])
        self.assert_capabilities_match(reply["capabilities"], volume)

    def test_case_colliding_paths_are_refused_before_close(self):
        (self.source / "Readme").write_text("one")
        try:
            (self.source / "README").write_text("two")
            distinct = (self.source / "Readme").read_text() == "one"
        except OSError:
            distinct = False
        if not distinct:
            self.skipTest("the fixture filesystem is itself case-insensitive")
        self.git(self.source, "add", "Readme", "README")
        self.report_capabilities(case_insensitive=True)
        self.assert_refused_before_close("ignores letter case and cannot hold both paths of: README and Readme")

    def test_names_that_differ_only_in_normalization_are_refused_before_close(self):
        composed, decomposed = "caf\u00e9.txt", "cafe\u0301.txt"
        (self.source / composed).write_text("one")
        (self.source / decomposed).write_text("two")
        if (self.source / composed).read_text() != "one":
            self.skipTest("the fixture filesystem is itself normalization-insensitive")
        self.git(self.source, "add", composed)
        self.item["include_untracked"] = ["selected file", decomposed]
        self.write_config(self.item)
        self.report_capabilities(normalization_insensitive=True)
        self.assert_refused_before_close(
            f"ignores Unicode normalization and cannot hold both paths of: {decomposed} and {composed}")

    def test_name_colliding_with_the_destination_commit_is_refused_before_close(self):
        # The destination worktree starts from its own commit, which has the old name.
        (self.repo / "Guide").write_text("guide")
        self.git(self.repo, "add", "Guide")
        self.git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                 "commit", "-q", "-m", "Guide")
        self.git(self.source, "pull", "-q", "--rebase", "--autostash", str(self.repo), "HEAD")
        self.git(self.source, "mv", "Guide", "GUIDE")
        self.git(self.source, "commit", "-q", "-m", "Rename")
        self.report_capabilities(case_insensitive=True)
        self.assert_refused_before_close("cannot hold both paths of: GUIDE and Guide")

    # --- batches an older helper left past the checkpoint ---

    def left_by_older_helper(self):
        """A closed source whose upload failed, without the newer helper's records."""
        self.fail_destination_restore()
        batch = self.start()
        record = self.settled(batch)
        self.assertIn("was reset and nothing was launched", record["error"])
        self.assertEqual(record["phase"], "snapshotted")
        self.assertEqual(self.closed(), ["test-terminal"])
        (self.root / "fail-restore").unlink()
        state, = batch.glob("*/state.json")
        saved = json.loads(state.read_text())
        for key in ("preflight", "destination_capabilities", "error"):
            saved.pop(key, None)
        state.write_text(json.dumps(saved))
        return batch

    def retried(self, batch):
        self.cli("retry", batch.name)
        return self.settled(batch)

    def test_resumed_older_batch_is_checked_against_the_destination_before_upload(self):
        (self.source / "Readme").write_text("one")
        (self.source / "README").write_text("two")
        if (self.source / "Readme").read_text() != "one":
            self.skipTest("the fixture filesystem is itself case-insensitive")
        self.git(self.source, "add", "Readme", "README")
        batch = self.left_by_older_helper()
        self.report_capabilities(case_insensitive=True)
        record = self.retried(batch)
        self.assertIn("cannot hold both paths of: README and Readme", record["error"])
        self.assertNotIn("preflight", record)
        self.assertFalse((self.root / "launches").exists())

    def test_resumed_older_batch_refuses_an_older_destination_helper(self):
        batch = self.left_by_older_helper()
        self.report_capabilities(omit=True)
        record = self.retried(batch)
        self.assertIn("destination helper is older than this one", record["error"])
        self.assertFalse((self.root / "launches").exists())

    def test_resumed_older_batch_that_fits_is_transferred(self):
        record = self.retried(self.left_by_older_helper())
        self.assertEqual((record["phase"], record["preflight"]), ("launched", "passed"))

    def test_case_colliding_paths_transfer_to_a_case_sensitive_destination(self):
        (self.source / "Readme").write_text("one")
        (self.source / "README").write_text("two")
        if (self.source / "Readme").read_text() != "one":
            self.skipTest("the fixture filesystem is itself case-insensitive")
        self.git(self.source, "add", "Readme", "README")
        restored = Path(self.launched()["path"])
        self.assertEqual((restored / "Readme").read_text(), "one")
        self.assertEqual((restored / "README").read_text(), "two")

    def test_names_the_destination_cannot_store_are_refused_before_close(self):
        name = os.fsencode(self.source) + b"/tracked-\xff"
        try:
            with open(name, "wb") as file:
                file.write(b"bytes")
        except OSError:
            self.skipTest("the fixture filesystem rejects non-UTF-8 filenames")
        subprocess.run([b"git", b"-C", os.fsencode(self.source), b"add", b"tracked-\xff"],
                       check=True, env=self.env)
        self.report_capabilities(utf8_names_only=True)
        self.assert_refused_before_close("cannot store these file names, which are not valid UTF-8: tracked-")

    def test_destination_helper_without_capabilities_is_refused_by_name(self):
        self.report_capabilities(omit=True)
        self.assert_refused_before_close("destination helper is older than this one")

    # --- filter-managed files ---

    def configure_pointer_filter(self):
        """An LFS-like filter: Git stores a pointer, the content stays on this host."""
        store = self.root / "filter-store"
        store.mkdir()
        clean = self.root / "clean.sh"
        smudge = self.root / "smudge.sh"
        clean.write_text(f"#!/bin/sh\nt=$(mktemp); cat > \"$t\"; h=$(git hash-object \"$t\"); "
                         f"mv \"$t\" '{store}'/$h; echo pointer:$h\n")
        smudge.write_text(f"#!/bin/sh\nread p; cat '{store}'/${{p#pointer:}}\n")
        for script in (clean, smudge):
            script.chmod(0o755)
        for repository in (self.source, self.repo):
            self.git(repository, "config", "filter.big.clean", f"'{clean}'")
            self.git(repository, "config", "filter.big.smudge", f"'{smudge}'")
            self.git(repository, "config", "filter.big.required", "true")

    def test_changed_filter_managed_files_are_refused_before_close(self):
        self.configure_pointer_filter()
        (self.source / ".gitattributes").write_text("*.bin filter=big\n")
        (self.source / "model.bin").write_bytes(b"COMMITTED-PAYLOAD" * 10)
        self.git(self.source, "add", ".gitattributes", "model.bin")
        self.git(self.source, "commit", "-m", "Unpushed filtered content")
        (self.source / "staged.bin").write_bytes(b"STAGED-PAYLOAD")
        self.git(self.source, "add", "staged.bin")
        self.assert_refused_before_close("model.bin (filter=big), staged.bin (filter=big)")

    def test_modified_filter_managed_file_is_refused_before_close(self):
        self.configure_pointer_filter()
        (self.source / ".gitattributes").write_text("binary filter=big\n")
        self.assert_refused_before_close("binary (filter=big)")

    def committed_filtered_change(self):
        self.configure_pointer_filter()
        (self.source / ".gitattributes").write_text("*.bin filter=big\n")
        (self.source / "model.bin").write_bytes(b"COMMITTED-PAYLOAD" * 10)
        self.git(self.source, "add", ".gitattributes", "model.bin")
        self.git(self.source, "commit", "-m", "Unpushed filtered content")

    def test_uncommitted_attributes_edit_cannot_hide_a_committed_filter(self):
        # The destination checks HEAD out with the attributes committed there.
        self.committed_filtered_change()
        (self.source / ".gitattributes").write_text("")
        self.assert_refused_before_close("model.bin (filter=big)")

    def test_worktree_attributes_edit_cannot_hide_a_staged_filter(self):
        self.configure_pointer_filter()
        (self.source / ".gitattributes").write_text("*.bin filter=big\n")
        (self.source / "staged.bin").write_bytes(b"STAGED-PAYLOAD")
        self.git(self.source, "add", ".gitattributes", "staged.bin")
        (self.source / ".gitattributes").write_text("")
        self.assert_refused_before_close("staged.bin (filter=big)")

    def test_filter_set_only_in_the_source_repository_is_refused(self):
        # info/attributes never leaves the source, but its clean filter already
        # shaped the blobs that would be sent.
        self.configure_pointer_filter()
        info = Path(self.git(self.source, "rev-parse", "--absolute-git-dir").decode().strip()) / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("binary filter=big\n")
        self.assert_refused_before_close("binary (filter=big)")

    def test_filter_managed_files_unchanged_since_the_shared_commit_transfer(self):
        self.configure_pointer_filter()
        (self.source / ".gitattributes").write_text("*.bin filter=big\n")
        (self.source / "model.bin").write_bytes(b"SHARED-PAYLOAD" * 10)
        self.git(self.source, "stash", "-q")
        self.git(self.source, "add", ".gitattributes", "model.bin")
        self.git(self.source, "commit", "-m", "Filtered content the destination fetched")
        self.git(self.source, "stash", "pop", "-q", "--index")
        self.git(self.repo, "pull", "-q", str(self.source), "HEAD")
        restored = Path(self.launched()["path"])
        self.assertEqual((restored / "model.bin").read_bytes(), b"SHARED-PAYLOAD" * 10)
        self.assertEqual((restored / "story").read_text(), "unstaged\n")

    # --- the source branch ---

    def test_source_branch_is_restored_when_its_name_is_free(self):
        self.git(self.source, "checkout", "-q", "-b", "feature/important")
        record = self.launched()
        restored = Path(record["path"])
        self.assertEqual(self.git(restored, "branch", "--show-current").strip(), b"feature/important")
        self.assertEqual(record["branch"], "feature/important")
        prompt = json.loads((self.root / "prompts").read_text())
        self.assertIn('is on Git branch "feature/important"', prompt)
        self.assertIn("No upstream is configured", prompt)

    def test_taken_branch_name_is_kept_and_reported_to_the_agent(self):
        self.git(self.source, "checkout", "-q", "-b", "feature/important")
        self.git(self.repo, "branch", "feature/important")
        taken = self.git(self.repo, "rev-parse", "feature/important")
        record = self.launched()
        restored = Path(record["path"])
        current = self.git(restored, "branch", "--show-current").decode().strip()
        self.assertTrue(current.startswith("offload-"), current)
        self.assertEqual(self.git(self.repo, "rev-parse", "feature/important"), taken)
        self.assertEqual((record["source_branch"], record["branch"]), ("feature/important", current))
        prompt = json.loads((self.root / "prompts").read_text())
        self.assertIn('The source worktree was on Git branch "feature/important"', prompt)
        self.assertIn(f'this worktree is on "{current}"', prompt)

    def test_detached_source_keeps_the_offload_branch(self):
        self.git(self.source, "checkout", "-q", "--detach")
        restored = Path(self.launched()["path"])
        self.assertTrue(self.git(restored, "branch", "--show-current").startswith(b"offload-"))


if __name__ == "__main__":
    unittest.main()
