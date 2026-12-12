"""Picker acceptance checks against the native source and receiver, using real Git."""
import json
import os
import subprocess
import unittest
from pathlib import Path

import test_offload


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "requires the native helper")
class PickerTests(unittest.TestCase):
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    write_config = test_offload.OffloadTests.write_config

    def setUp(self):
        test_offload.OffloadTests.setUp(self)
        self.control = self.root / "control"
        self.control.mkdir()
        alias = self.root / "control-link"
        alias.symlink_to(self.control)
        self.settings = {
            "control": str(self.control),
            "worktrees": [str(alias), str(self.source)],
            "repos": {"id:fixture": str(self.repo)},
        }
        self.output = self.root / "new parent" / "config.json"
        # Delegate the transfer/preview RPCs to the same fixture used by the
        # rest of acceptance. Add the three inventory reads at the test boundary.
        original = self.orca.read_text()
        self.orca.write_text(original.replace("    active = fixture", '''
    if command == ("repo", "list"):
        return {"repos": [{"id": k.split(":", 1)[1], "path": v} for k,v in settings["repos"].items()]}
    if command == ("repo", "add"):
        path = option("--path")
        settings["repos"]["id:added"] = path
        (fixture / "orca.json").write_text(json.dumps(settings))
        append("repo-adds", path)
        return {"repo": {"id": "added", "path": path}}
    if command == ("worktree", "current"):
        return {"worktree": {"id": "control", "path": settings["control"]}}
    if command == ("worktree", "list"):
        return {"worktrees": [{"path": p, "hostId": "local", "displayName": "Duplicate name"} for p in settings["worktrees"]],
                "totalCount": len(settings["worktrees"]), "truncated": False}
    active = fixture'''))

    def pick(self, answers, success=True):
        (self.root / "orca.json").write_text(json.dumps(self.settings))
        return self.cli("pick", "local-test", self.server, self.output,
                        payload=answers.encode(), success=success)

    def test_default_selection_excludes_control_and_all_untracked(self):
        output = self.pick("1\n\n").stdout.decode()
        item, = json.loads(self.output.read_text())["workspaces"]
        self.assertEqual(item["source"], str(self.source))
        self.assertEqual(item["terminal"], "test-terminal")
        self.assertEqual(item["remote_repo_id"], "fixture")
        self.assertEqual(item["include_untracked"], [])
        self.assertNotIn(str(self.control), output)
        self.assertIn('Staged: "story"', output)
        self.assertIn('Unstaged: "story"', output)
        self.assertIn("Batch:", output)
        self.assertFalse((self.root / "closed").exists())
        self.assertFalse((self.root / "launches").exists())

    def test_multiple_matching_clones_prompt_and_untracked_opt_in(self):
        second = self.root / "second clone"
        self.git(self.root, "clone", str(self.source), str(second))
        self.settings["repos"]["id:second"] = str(second)
        output = self.pick("1\n2\n2\n").stdout.decode()
        item, = json.loads(self.output.read_text())["workspaces"]
        self.assertEqual(item["remote_repo_id"], "second")
        self.assertEqual(item["include_untracked"], ["selected file"])
        self.assertIn('Selected untracked: "selected file"', output)
        self.assertNotIn("ignored-secret", output)

    def test_non_http_userinfo_is_rejected_without_printing_it(self):
        self.git(self.source, "remote", "set-url", "origin", "ftp://fixture-user@example.invalid/repo")
        r = self.pick("", success=False)
        self.assertIn(b"remove embedded credentials", r.stderr)
        self.assertNotIn(b"fixture-user", r.stderr)

    ORIGIN = "https://example.invalid/fixture.git"

    def without_destination_clone(self):
        self.git(self.source, "remote", "set-url", "origin", self.ORIGIN)
        self.settings["repos"] = {}
        return self.server_home / "source"

    def test_local_origin_is_never_cloned_on_the_destination(self):
        self.git(self.repo, "remote", "set-url", "origin", "unmatched")
        r = self.pick("1\ny\n", success=False)
        errors = r.stderr.decode()
        self.assertIn("register a clone with the same origin", errors)
        self.assertIn("clones only network origins", errors)
        self.assertNotIn("no clone yet", r.stdout.decode())
        self.assertFalse(self.output.exists())
        self.assertFalse((self.root / "repo-adds").exists())

    def test_workspaces_of_one_origin_share_one_destination_clone(self):
        target = self.without_destination_clone()
        self.git(self.root, "clone", str(self.repo), str(target))
        self.git(target, "remote", "set-url", "origin", self.ORIGIN)
        second = self.root / "second worktree"
        self.git(self.source, "worktree", "add", "--detach", str(second))
        self.settings["worktrees"].append(str(second))
        output = self.pick("1,2\ny\n\n").stdout.decode()
        self.assertEqual(output.count("[y/N]"), 1)
        items = json.loads(self.output.read_text())["workspaces"]
        self.assertEqual([i["remote_repo_id"] for i in items], ["added", "added"])
        self.assertEqual(len((self.root / "repo-adds").read_text().splitlines()), 1)

    def clone_directly(self, origin, location):
        env = dict(self.env, HOME=str(self.server_home))
        return subprocess.run([os.environ["OFFLOAD_TEST_BINARY"], "_clone", origin, location],
                              env=env, capture_output=True, timeout=60)

    def test_destination_clone_refuses_redirected_or_autoloaded_locations(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.server_home / "link").symlink_to(outside)
        r = self.clone_directly(self.ORIGIN, "link/repo")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"is not a directory", r.stderr)
        for location in ["bin", "Library/LaunchAgents/x", "a/./b", ".ssh/x"]:
            with self.subTest(location=location):
                r = self.clone_directly(self.ORIGIN, location)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(b"clone location" if location != "bin" and not location.startswith("Library")
                              else b"load or run automatically", r.stderr)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(sorted(p.name for p in self.server_home.iterdir()), [".orca-offload", "link"])

    def test_concurrent_destination_clone_is_refused_untouched(self):
        import fcntl
        state = self.server_home / ".orca-offload"
        state.mkdir(mode=0o700)
        staging = self.server_home / ".repo.orca-offload-clone"
        staging.mkdir()
        (staging / "in progress").write_text("another run")
        with open(state / "clone.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            r = self.clone_directly(self.ORIGIN, "repo")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"another clone is still running", r.stderr)
        self.assertEqual((staging / "in progress").read_text(), "another run")

    def test_failed_destination_clone_removes_the_directories_it_made(self):
        r = self.clone_directly(self.ORIGIN, "new parent/deeper/repo")
        self.assertNotEqual(r.returncode, 0)
        errors = r.stderr.decode()
        self.assertIn("git clone of", errors)
        # Retried over SSH once, then explained.
        self.assertIn("git@example.invalid:fixture.git", errors)
        self.assertIn("known_hosts", errors)
        self.assertEqual([p.name for p in self.server_home.iterdir()], [".orca-offload"])

    def test_unregistered_destination_clone_is_added_after_confirmation(self):
        target = self.without_destination_clone()
        self.git(self.root, "clone", str(self.repo), str(target))
        self.git(target, "remote", "set-url", "origin", self.ORIGIN)
        output = self.pick("1\ny\n\n").stdout.decode()
        self.assertIn("Clone it to ~/source on the destination", output)
        item, = json.loads(self.output.read_text())["workspaces"]
        self.assertEqual(item["remote_repo_id"], "added")
        self.assertEqual(Path(item["remote_repo_path"]).resolve(), target.resolve())
        self.assertEqual(len((self.root / "repo-adds").read_text().splitlines()), 1)
        self.assertIn("Batch:", output)

    def test_https_destination_clone_matches_ssh_source_origin(self):
        self.git(self.source, "remote", "set-url", "origin", "git@example.invalid:owner/fixture.git")
        self.git(self.repo, "remote", "set-url", "origin", "https://example.invalid/owner/fixture")
        output = self.pick("1\n\n").stdout.decode()
        item, = json.loads(self.output.read_text())["workspaces"]
        self.assertEqual(item["remote_repo_id"], "fixture")
        self.assertNotIn("no clone yet", output)
        self.assertIn("Batch:", output)

    def test_declined_clone_changes_nothing(self):
        target = self.without_destination_clone()
        for answers in ["1\nn\n", "1\n\n", "1\n"]:
            with self.subTest(answers=answers):
                result = self.pick(answers)
                self.assertIn("Cancelled. Nothing was selected or transferred.", result.stderr.decode())
                self.assertFalse(target.exists())
                self.assertFalse(self.output.exists())
                self.assertFalse((self.root / "repo-adds").exists())

    def test_failed_clone_leaves_no_partial_repository(self):
        target = self.without_destination_clone()
        r = self.pick("1\ny\n", success=False)
        errors = r.stderr.decode()
        self.assertIn("could not clone this repository", errors)
        self.assertIn("git clone of", errors)
        self.assertIn("Could not resolve host: example.invalid. Over", errors)
        self.assertFalse(target.exists())
        self.assertEqual(list(self.server_home.glob(".orca-offload-clone-*")), [])
        self.assertFalse(self.output.exists())
        self.assertFalse((self.root / "repo-adds").exists())

    def test_existing_unrelated_directory_is_not_reused(self):
        target = self.without_destination_clone()
        target.mkdir()
        (target / "keep").write_text("mine")
        r = self.pick("1\ny\n", success=False)
        self.assertIn("already exists on the destination", r.stderr.decode())
        self.assertEqual((target / "keep").read_text(), "mine")
        self.assertFalse((self.root / "repo-adds").exists())

    def test_failed_preview_preserves_prior_config(self):
        self.git(self.repo, "checkout", "--orphan", "unrelated")
        self.git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.test",
                 "commit", "-m", "Separate history")
        self.output.parent.mkdir()
        self.output.write_text("previous")
        # No remote object corresponding to the source's unpushed local commit
        # exists in this fixture. Preview must reject the unrelated server HEAD.
        self.pick("1\n\n", success=False)
        self.assertEqual(self.output.read_text(), "previous")
        self.assertFalse((self.root / "closed").exists())

    def test_empty_or_invalid_selection_leaves_no_config(self):
        # Invalid answers are asked again; end of input then cancels cleanly.
        for answers in ["", "\n", "2\n", "1,1\n", "1\n99\n"]:
            with self.subTest(answers=answers):
                result = self.pick(answers)
                self.assertIn("Cancelled. Nothing was selected or transferred.",
                              result.stderr.decode())
                self.assertFalse(self.output.exists())

    def test_q_cancels_at_every_prompt_without_error(self):
        second = self.root / "second clone"
        self.git(self.root, "clone", str(self.source), str(second))
        self.settings["repos"]["id:second"] = str(second)
        for answers in ["q\n", "Q\n", "quit\n", "1\nq\n", "1\n1\nq\n"]:
            with self.subTest(answers=answers):
                result = self.pick(answers)
                self.assertEqual(result.stderr.decode().strip().splitlines()[-1],
                                 "Cancelled. Nothing was selected or transferred.")
                self.assertFalse(self.output.exists())

    def test_invalid_answer_is_explained_and_asked_again(self):
        result = self.pick("x\n7\n1\n\n")
        errors = result.stderr.decode()
        self.assertIn('"x" is not a number', errors)
        self.assertIn("7 is not listed", errors)
        item, = json.loads(self.output.read_text())["workspaces"]
        self.assertEqual(item["source"], str(self.source))

    def test_remote_inventory_labels_escape_controls(self):
        self.settings["repos"] = {"id:destination\x85label": str(self.repo)}
        result = self.pick("q\n")
        self.assertIn(b"destination\\u{85}label", result.stdout)
        self.assertNotIn("\x85".encode(), result.stdout)

    def test_remote_diagnostic_cannot_overwrite_the_terminal_line(self):
        self.server.write_text("#!/bin/sh\nprintf 'first\\rsecond' >&2\nexit 1\n")
        result = self.pick("", success=False)
        self.assertIn(b"firstsecond", result.stderr)
        self.assertNotIn(b"\r", result.stderr)

    def test_workspaces_without_agent_terminal_are_summarized(self):
        idle = []
        for n in range(3):
            workspace = self.root / f"idle {n}"
            workspace.mkdir()
            idle.append(str(workspace))
        self.settings["worktrees"] += idle
        self.settings["idleWorktrees"] = idle
        result = self.pick("1\n\n")
        errors = result.stderr.decode()
        self.assertIn("Not listed: 3 workspaces without a live Claude, Codex or Mistral Vibe terminal.", errors)
        self.assertNotIn("idle 0", errors + result.stdout.decode())
        self.assertNotIn("Skipping", errors)

    def test_workspace_discovery_uses_one_global_terminal_inventory(self):
        self.orca.write_text(self.orca.read_text().replace(
            'if command == ("terminal", "list"):',
            'if command == ("terminal", "list"):\n        append("terminal-lookups", "scoped" if "--worktree" in arguments else "global")'
        ))
        result = self.pick("q\n")
        self.assertIn(b"Select workspace numbers", result.stdout)
        self.assertEqual((self.root / "terminal-lookups").read_text().splitlines(), ["global"])

    def test_control_is_never_offered_even_through_symlink(self):
        self.settings["worktrees"] = [str(self.root / "control-link")]
        self.pick("", success=False)
        self.assertFalse(self.output.exists())

    def test_output_path_through_symlink_or_parent_into_source_rejected(self):
        alias = self.root / "aliased-source"
        alias.symlink_to(self.source)
        for parent in [alias, self.root / "missing" / ".." / "source"]:
            self.output = parent / "picked.json"
            self.pick("1\n\n", success=False)
            self.assertFalse((self.source / "picked.json").exists())

    def test_unsupported_agent_session_is_ineligible(self):
        self.settings["agentIdentity"] = "unknown-agent"
        result = self.pick("", success=False)
        self.assertIn("unsupported agent", result.stderr.decode())
        self.assertFalse(self.output.exists())

    def test_claude_is_selected_and_pinned_without_legacy_verdict(self):
        self.settings.update(agentIdentity="claude", omitVerdict=True)
        self.pick("1\n\n")
        item, = json.loads(self.output.read_text())["workspaces"]
        self.assertEqual(item["agent"], "claude")
        self.assertFalse((self.root / "sent").exists())
        self.assertFalse((self.root / "closed").exists())

    def test_mistral_vibe_is_selected_and_pinned(self):
        self.settings.update(agentIdentity="mistral-vibe", omitVerdict=True)
        self.pick("1\n\n")
        item, = json.loads(self.output.read_text())["workspaces"]
        self.assertEqual(item["agent"], "mistral-vibe")
        self.assertFalse((self.root / "sent").exists())
        self.assertFalse((self.root / "closed").exists())

    def test_explicit_non_live_or_unwritable_session_stays_ineligible(self):
        for overrides in ({"verdict": "dead"}, {"connected": False}, {"writable": False}, {"orphaned": True}):
            with self.subTest(overrides=overrides):
                self.settings["terminalOverrides"] = overrides
                self.pick("", success=False)
                self.assertFalse(self.output.exists())

    def test_same_named_sessions_can_be_selected_independently(self):
        second = self.root / "another workspace"
        self.git(self.source, "worktree", "add", "--detach", str(second))
        self.settings["worktrees"].append(str(second))
        self.pick("2\n")
        item, = json.loads(self.output.read_text())["workspaces"]
        self.assertEqual(item["source"], str(second))
