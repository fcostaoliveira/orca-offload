"""Native Git restoration across differing config and pathspec-like filenames."""
import errno
import os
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
