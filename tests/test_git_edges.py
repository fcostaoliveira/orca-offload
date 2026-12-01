"""Native Git restoration across differing config and pathspec-like filenames."""
import errno
import json
import os
import subprocess
from pathlib import Path
import unittest

import test_offload


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires the native helper")
class GitRestoreTests(unittest.TestCase):
    setUp = test_offload.OffloadTests.setUp
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    write_config = test_offload.OffloadTests.write_config
    start = test_offload.OffloadTests.start
    wait = test_offload.OffloadTests.wait

    def restored_worktree(self):
        records = self.wait(self.start(), lambda rows: any(
            row.get("error") or row["phase"] == "launched" for row in rows))
        record, = records.values()
        self.assertEqual(record["phase"], "launched", record)
        return Path(record["path"])

    def test_unselected_non_utf8_name_does_not_block_preview(self):
        filename = os.fsencode(self.source) + b"/unselected-\xff"
        try:
            with open(filename, "wb") as file:
                file.write(b"leave on source")
        except OSError as error:
            if error.errno == errno.EILSEQ:
                self.skipTest("filesystem rejects non-UTF-8 filenames")
            raise
        self.assertIn(b"Untracked files excluded", self.cli("preview", self.config).stdout)

    def test_destination_whitespace_policy_preserves_staged_and_worktree_bytes(self):
        self.git(self.repo, "config", "apply.whitespace", "fix")
        staged = b"intentional spaces   \n"
        unstaged = b"intentional tab\t\n"
        (self.source / "story").write_bytes(staged)
        self.git(self.source, "add", "story")
        (self.source / "story").write_bytes(unstaged)
        restored = self.restored_worktree()
        self.assertEqual(self.git(restored, "show", ":story"), staged)
        self.assertEqual((restored / "story").read_bytes(), unstaged)

    def test_selected_filename_with_brackets_is_literal(self):
        tracked = "a.txt"
        literal = "[ab].txt"
        (self.source / tracked).write_text("tracked neighbor")
        self.git(self.source, "add", tracked)
        (self.source / literal).write_text("untracked literal")
        self.item["include_untracked"] = [literal]
        self.write_config(self.item)
        restored = self.restored_worktree()
        self.assertEqual(self.git(restored, "show", ":" + tracked), b"tracked neighbor")
        self.assertEqual((restored / literal).read_text(), "untracked literal")
        self.assertEqual(self.git(restored, "--literal-pathspecs", "ls-files", "-z", "--", literal), b"")

    def add_submodule(self, destination_can_fetch=True):
        library = self.root / "library"
        self.git(self.root, "init", str(library))
        self.git(library, "config", "user.name", "Test fixture")
        self.git(library, "config", "user.email", "fixture@example.test")
        (library / "module.txt").write_text("submodule content\n")
        self.git(library, "add", ".")
        self.git(library, "commit", "-m", "Library")
        self.git(self.source, "-c", "protocol.file.allow=always", "submodule", "add",
                 str(library), "lib")
        # Commit only the submodule; the fixture's staged and unstaged edits stay pending.
        self.git(self.source, "commit", "-m", "Add submodule", "--", ".gitmodules", "lib")
        if destination_can_fetch:
            # Submodule clones ignore the superproject's config; local file
            # remotes stand in for a reachable network remote here. The server
            # wrapper sets the destination environment, since SSH drops ours.
            wrapper = self.server.read_text()
            marker = "GIT_CONFIG_NOSYSTEM='1')"
            self.assertIn(marker, wrapper)
            self.server.write_text(wrapper.replace(marker, (
                "GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_COUNT='1', "
                "GIT_CONFIG_KEY_0='protocol.file.allow', GIT_CONFIG_VALUE_0='always')")))
        return library

    def prompts(self):
        return [json.loads(line) for line in (self.root / "prompts").read_text().splitlines()]

    def test_clean_submodule_transfers_at_recorded_commit(self):
        self.add_submodule()
        preview = self.cli("preview", self.config).stdout.decode()
        self.assertIn("Submodules at recorded commits", preview)
        restored = self.restored_worktree()
        self.assertEqual((restored / "lib" / "module.txt").read_text(), "submodule content\n")
        self.assertEqual(self.git(restored, "submodule", "status").decode()[:1], " ")
        self.assertEqual(self.git(restored, "show", ":story"), b"staged\n")
        self.assertNotIn("could not be initialized", self.prompts()[-1])

    def test_unreachable_submodule_remote_still_launches_with_instructions(self):
        self.add_submodule(destination_can_fetch=False)
        restored = self.restored_worktree()
        self.assertFalse((restored / "lib" / "module.txt").exists())
        self.assertIn("Submodules lib could not be initialized", self.prompts()[-1])

    def test_uninitialized_submodule_is_not_required_on_destination(self):
        self.add_submodule()
        self.git(self.source, "submodule", "deinit", "-f", "lib")
        restored = self.restored_worktree()
        self.assertEqual(self.git(restored, "submodule", "status").decode()[:1], "-")

    def test_changed_submodule_blocks_transfer(self):
        self.add_submodule()
        checkout = self.source / "lib"
        cases = {
            "untracked": lambda: (checkout / "new.txt").write_text("pending"),
            "modified": lambda: (checkout / "module.txt").write_text("edited"),
            "ignored by config": lambda: (
                self.git(self.source, "config", "submodule.lib.ignore", "all"),
                (checkout / "module.txt").write_text("edited")),
        }
        for label, change in cases.items():
            with self.subTest(label):
                change()
                failure = self.cli("preview", self.config, success=False).stderr.decode()
                self.assertIn("submodule lib has changes", failure)
                self.git(checkout, "checkout", "--", ".")
                self.git(checkout, "clean", "-fdq")
                subprocess.run(["git", "-C", str(self.source), "config", "--unset",
                                "submodule.lib.ignore"], env=self.env, check=False)
        self.git(checkout, "config", "user.name", "Test fixture")
        self.git(checkout, "config", "user.email", "fixture@example.test")
        (checkout / "module.txt").write_text("new commit")
        self.git(checkout, "commit", "-am", "Advance")
        failure = self.cli("preview", self.config, success=False).stderr.decode()
        self.assertIn("submodule lib has changes", failure)
        self.git(self.source, "add", "lib")
        failure = self.cli("preview", self.config, success=False).stderr.decode()
        self.assertIn("submodule lib has changes", failure)

