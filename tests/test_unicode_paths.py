"""Pure rejection checks and harmless files in temp dirs, never Git metadata."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import offload

CASES = json.loads(Path(__file__).with_name("path_validation_cases.json").read_text())


class UnicodePathValidation(unittest.TestCase):
    def test_canonical_paths_and_normal_unicode(self):
        for name in CASES["rejected"]:
            with self.subTest(rejected=ascii(name)), self.assertRaises(ValueError):
                offload.safe_relative(name)
        for name in CASES["allowed"]:
            with self.subTest(allowed=ascii(name)):
                self.assertEqual(offload.safe_relative(name).as_posix(), name)

    def test_git_hfs_equivalent_components_are_rejected_statically(self):
        for codepoint in CASES["hfs_ignored_codepoints"]:
            for position in range(5):
                component = ".GiT"[:position] + chr(codepoint) + ".GiT"[position:]
                for name in (component, "notes/" + component + "/readme.txt"):
                    with self.subTest(name=ascii(name)), self.assertRaises(ValueError):
                        offload.safe_relative(name)
        ignored = "".join(map(chr, CASES["hfs_ignored_codepoints"]))
        with self.assertRaises(ValueError):
            offload.safe_relative(ignored + ".git" + ignored)

    def test_other_unicode_is_not_blanket_stripped(self):
        for codepoint in CASES["non_ignored_codepoints"]:
            name = "notes/.g" + chr(codepoint) + "it/readme.txt"
            with self.subTest(name=ascii(name)):
                self.assertEqual(offload.safe_relative(name).as_posix(), name)

    def test_reference_source_and_destination_reject_before_filesystem_checks(self):
        root = Path("/unused-unicode-fixture")
        with patch.object(Path, "resolve", side_effect=AssertionError("unexpected filesystem lookup")):
            for name in (".git", "notes/.GIT/readme.txt", "notes/.g\u200cit/readme.txt"):
                with self.subTest(name=ascii(name)):
                    with self.assertRaises(ValueError):
                        offload.target_file(root, name)
                    with self.assertRaises(ValueError):
                        offload.read_untracked(root, name, {name})

    def test_positive_ordinary_unicode_files_round_trip(self):
        # Separate directories for composed/decomposed spellings: a filesystem
        # may equate them, even though the validator retains their input bytes.
        for name in ("café.txt", "cafe\u0301.txt", "日本語.txt", "ملف.txt", "می\u200cروم.txt", "🦀.txt"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                target = offload.target_file(root, name)
                target.write_bytes(b"harmless unicode fixture")
                self.assertEqual(offload.read_untracked(root, name, {name}).read_bytes(),
                                 b"harmless unicode fixture")

    def test_positive_lookalike_files_remain_distinct_on_this_filesystem(self):
        # No .git or equivalent name is created, and no repository is involved.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for index, name in enumerate(CASES["distinct_files"]):
                offload.target_file(root, name).write_bytes(str(index).encode())
            for index, name in enumerate(CASES["distinct_files"]):
                self.assertEqual(offload.read_untracked(root, name, {name}).read_bytes(),
                                 str(index).encode())
