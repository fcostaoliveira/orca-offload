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

    def add_submodule(self, destination_can_fetch=True, trusted=True):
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
        if trusted:
            self.trust_source_commit()
        if destination_can_fetch:
            # Only this disposable receiver opts into local file fixtures;
            # ordinary Git protocol configuration cannot loosen production policy.
            wrapper = self.server.read_text()
            marker = "GIT_CONFIG_NOSYSTEM='1')"
            self.assertIn(marker, wrapper)
            self.server.write_text(wrapper.replace(marker, (
                "GIT_CONFIG_NOSYSTEM='1', ORCA_OFFLOAD_TEST_ALLOW_FILE_SUBMODULES='1')")))
        return library

    def trust_source_commit(self):
        self.git(self.repo, "fetch", "origin")
        self.git(self.repo, "reset", "--hard", self.git(self.source, "rev-parse", "HEAD").decode().strip())

    def prompts(self):
        return [json.loads(line) for line in (self.root / "prompts").read_text().splitlines()]

    def submodule_warning(self):
        state, = (self.server_home / ".orca-offload/incoming").glob("*/state.json")
        return json.loads(state.read_text())["submodule_warning"]

    def test_clean_submodule_transfers_at_recorded_commit(self):
        self.add_submodule()
        preview = self.cli("preview", self.config).stdout.decode()
        self.assertIn("Submodules at recorded commits", preview)
        restored = self.restored_worktree()
        self.assertEqual((restored / "lib" / "module.txt").read_text(), "submodule content\n")
        self.assertEqual(self.git(restored, "submodule", "status").decode()[:1], " ")
        self.assertEqual(self.git(restored, "show", ":story"), b"staged\n")
        self.assertIsNone(self.submodule_warning())

    def test_unreachable_submodule_remote_still_launches_with_instructions(self):
        self.add_submodule(destination_can_fetch=False)
        restored = self.restored_worktree()
        self.assertFalse((restored / "lib" / "module.txt").exists())
        self.assertIn("submodule_warning", self.prompts()[-1])
        self.assertIn("Submodules lib could not be initialized", self.submodule_warning())

    def test_new_submodule_requires_destination_review(self):
        self.add_submodule(trusted=False)
        restored = self.restored_worktree()
        self.assertFalse((restored / "lib" / "module.txt").exists())
        self.assertIn("trusted commit", self.submodule_warning())

    def test_git_config_cannot_enable_local_file_submodule_transport(self):
        self.add_submodule(destination_can_fetch=False)
        wrapper = self.server.read_text()
        self.server.write_text(wrapper.replace("GIT_CONFIG_NOSYSTEM='1')", (
            "GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_COUNT='1', "
            "GIT_CONFIG_KEY_0='protocol.file.allow', GIT_CONFIG_VALUE_0='always', "
            "GIT_ALLOW_PROTOCOL='file')")))
        restored = self.restored_worktree()
        self.assertFalse((restored / "lib" / "module.txt").exists())
        self.assertIn("could not be initialized", self.submodule_warning())

    def test_custom_ssh_command_defers_initialization_without_running_it(self):
        self.add_submodule()
        self.git(self.repo, "config", "core.sshCommand", "fixture-custom-ssh")
        restored = self.restored_worktree()
        self.assertFalse((restored / "lib" / "module.txt").exists())
        self.assertIn("custom Git SSH commands require manual", self.submodule_warning())

    def test_submodule_ssh_keeps_git_port_arguments_and_pins_policy(self):
        from test_transport_policy import POLICY

        self.add_submodule(destination_can_fetch=False)
        self.git(self.source, "config", "-f", ".gitmodules", "submodule.lib.url",
                 "ssh://fixture-user@fixture.invalid:2222/library")
        self.git(self.source, "commit", "-m", "Trusted SSH fixture", "--", ".gitmodules")
        self.trust_source_commit()
        # Exercise only Git's SSH command here. The other handoff tests use
        # the configured loopback SSH daemon in the hosted transport suite.
        config = json.loads(self.config.read_text())
        config["ssh_host"] = "local-test"
        self.config.write_text(json.dumps(config))
        # Record argv only. This substitute never opens a connection.
        ssh = self.root / "ssh"
        ssh.write_text("#!/usr/bin/env python3\nimport json, os, sys\nfrom pathlib import Path\n"
                       "Path(os.environ['OFFLOAD_FIXTURE'], 'git-ssh-args').write_text(json.dumps(sys.argv[1:]))\n"
                       "sys.exit(1)\n")
        ssh.chmod(0o700)
        self.restored_worktree()
        args = json.loads((self.root / "git-ssh-args").read_text())
        for option in POLICY:
            self.assertIn(option, args)
        self.assertEqual(args[args.index("-p") + 1], "2222")
        self.assertIn("fixture-user@fixture.invalid", args)

    def test_changed_gitmodules_requires_review_before_initialization(self):
        self.add_submodule()
        with (self.source / ".gitmodules").open("a") as metadata:
            metadata.write("\n# source-only metadata change\n")
        restored = self.restored_worktree()
        self.assertFalse((restored / "lib" / "module.txt").exists())
        self.assertIn(".gitmodules differs", self.submodule_warning())

    def test_trusted_http_submodule_initializes_without_file_opt_in(self):
        import functools
        import http.server
        import threading

        library = self.add_submodule(destination_can_fetch=False)
        self.git(library, "update-server-info")
        class QuietHandler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0),
            functools.partial(QuietHandler, directory=str(library / ".git")))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.git(self.source, "config", "-f", ".gitmodules", "submodule.lib.url",
                 f"http://127.0.0.1:{server.server_port}/")
        self.git(self.source, "commit", "-m", "Trusted HTTP fixture", "--", ".gitmodules")
        self.trust_source_commit()
        restored = self.restored_worktree()
        self.assertEqual((restored / "lib" / "module.txt").read_text(), "submodule content\n")

    def add_nested_submodule(self):
        library = self.add_submodule()
        nested = self.root / "nested library"
        self.git(self.root, "init", str(nested))
        self.git(nested, "config", "user.name", "Test fixture")
        self.git(nested, "config", "user.email", "fixture@example.test")
        (nested / "nested.txt").write_text("nested content\n")
        self.git(nested, "add", ".")
        self.git(nested, "commit", "-m", "Nested fixture")
        self.git(library, "-c", "protocol.file.allow=always", "submodule", "add", str(nested), "nested")
        self.git(library, "commit", "-am", "Record nested fixture")
        checkout = self.source / "lib"
        self.git(checkout, "fetch", "origin")
        self.git(checkout, "reset", "--hard", self.git(library, "rev-parse", "HEAD").decode().strip())
        self.git(self.source, "commit", "-m", "Record library update", "--", "lib")
        self.trust_source_commit()
        return library

    def test_nested_submodule_metadata_is_checked_at_each_level(self):
        self.add_nested_submodule()
        restored = self.restored_worktree()
        self.assertEqual((restored / "lib" / "nested" / "nested.txt").read_text(), "nested content\n")

    def test_changed_nested_metadata_defers_only_nested_initialization(self):
        library = self.add_nested_submodule()
        with (library / ".gitmodules").open("a") as metadata:
            metadata.write("\n# source-only nested metadata change\n")
        self.git(library, "commit", "-am", "Update nested metadata")
        checkout = self.source / "lib"
        self.git(checkout, "fetch", "origin")
        self.git(checkout, "reset", "--hard", self.git(library, "rev-parse", "HEAD").decode().strip())
        self.git(self.source, "commit", "-m", "Update library reference", "--", "lib")
        restored = self.restored_worktree()
        self.assertEqual((restored / "lib" / "module.txt").read_text(), "submodule content\n")
        self.assertFalse((restored / "lib" / "nested" / "nested.txt").exists())
        self.assertIn(".gitmodules differs", self.submodule_warning())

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

