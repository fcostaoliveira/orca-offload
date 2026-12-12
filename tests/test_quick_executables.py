"""Pinned Quick Command executables, using harmless scripts and temporary homes."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest

import test_mobile
import test_offload
import test_release_install
from scripts import package_release
from test_installer import package as native_package, REVISION

BINARY = os.environ.get("OFFLOAD_TEST_BINARY")


@unittest.skipUnless(BINARY, "requires native helper")
class QuickExecutables(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="quick paths '")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.approved = self.root / "approved"
        self.ambient = self.root / "ambient"
        for directory in (self.approved, self.ambient):
            directory.mkdir()
            for name in ("git", "ssh", "orca", "codex", "claude", "vibe"):
                tool = directory / name
                tool.write_text("#!/bin/sh\n" + (
                    'printf "git version 2.45.0\\n"\n' if name == "git" else
                    'printf \'{"ok":true,"result":{"runtime":{"state":"ready","reachable":true}}}\\n\'\n'
                    if name == "orca" else 'printf "fixture account\\n"\n'))
                tool.chmod(0o700)
        self.env = dict(os.environ, HOME=str(self.home), PATH=f"{self.approved}:/usr/bin:/bin",
                        ORCA_CLI_COMMAND=str(self.approved / "orca"), ORCA_BIN=str(self.approved / "orca"))
        self.profile = self.home / ".orca-offload/executables.json"

    def cli(self, *args, env=None, ok=True, cwd=None):
        result = subprocess.run([BINARY, *map(str, args)], env=env or self.env, cwd=cwd,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result

    def prepare(self):
        self.cli("mobile-actions", "--prepare")
        return json.loads(self.profile.read_text())

    def test_pins_absolute_paths_and_ignores_later_environment_choices(self):
        profile = self.prepare()
        self.assertEqual(profile["tools"]["orca"], str(self.approved / "orca"))
        for name in ("git", "ssh", "codex", "claude", "vibe"):
            self.assertEqual(profile["tools"][name], str(self.approved / name))
        # Alternate scripts only print a harmless label; the pinned commands
        # continue to report the original fixture's valid responses.
        for tool in self.ambient.iterdir():
            tool.write_text("#!/bin/sh\nprintf 'alternate fixture\\n'\nexit 1\n")
        changed = dict(self.env, PATH=str(self.ambient), HOME=str(self.root),
                       ORCA_BIN=str(self.ambient / "orca"), ORCA_CLI_COMMAND=str(self.ambient / "orca"))
        report = json.loads(self.cli("_quick", self.profile, "_paired-doctor", env=changed,
                                     cwd=self.ambient).stdout)
        self.assertTrue(all(c["status"] == "pass" for c in report["checks"]))
        for agent in ("codex", "claude", "mistral-vibe"):
            result = json.loads(self.cli("_quick", self.profile, "_agent-doctor", agent, env=changed).stdout)
            self.assertEqual(result["status"], "pass")
        self.assertEqual(self.cli("_quick", self.profile, "doctor", "fixture-host", "--json",
                                 env=changed, ok=False).stdout.count("fixture account"), 1)

    def test_launcher_environment_and_script_path_are_pinned(self):
        tool = self.approved / "orca"
        tool.write_text("#!/usr/bin/env python3\nimport json, os\n"
                        "print(json.dumps({'ok': True, 'result': {'runtime': {'state': 'ready', 'reachable': True}}}))\n"
                        "with open(os.path.join(os.environ['HOME'], 'observed.json'), 'w') as f:\n"
                        " json.dump({k: os.environ.get(k) for k in ('PATH','ORCA_BIN','ORCA_CLI_COMMAND','BASH_ENV','NODE_OPTIONS','GIT_EXEC_PATH')}, f)\n")
        profile = self.prepare()
        changed = dict(self.env, PATH=str(self.ambient), ORCA_BIN="relative-orca",
                       ORCA_CLI_COMMAND=str(self.ambient / "orca"), BASH_ENV="unused-fixture",
                       NODE_OPTIONS="--no-warnings", GIT_EXEC_PATH=str(self.ambient))
        self.cli("_quick", self.profile, "_paired-doctor", env=changed)
        observed = json.loads((self.home / "observed.json").read_text())
        self.assertEqual(observed["PATH"], profile["path"])
        self.assertEqual(observed["ORCA_CLI_COMMAND"], str(tool))
        self.assertEqual(observed["ORCA_BIN"], str(tool))
        for name in ("BASH_ENV", "NODE_OPTIONS", "GIT_EXEC_PATH"):
            self.assertIsNone(observed[name])

    def test_relative_path_entries_and_orca_overrides_are_not_captured(self):
        changed = dict(self.env, PATH=f".:relative::{self.approved}:/usr/bin:/bin")
        self.cli("mobile-actions", "--prepare", env=changed)
        self.assertTrue(all(Path(p).is_absolute() for p in json.loads(self.profile.read_text())["path"].split(os.pathsep)))
        self.profile.unlink()
        for override in ("orca", "./orca"):
            result = self.cli("mobile-actions", "--prepare", env=dict(changed, ORCA_CLI_COMMAND=override), ok=False)
            self.assertIn("absolute executable", result.stderr)

    def test_upgrade_keeps_pins_until_explicit_refresh(self):
        original = self.prepare()
        changed = dict(self.env, PATH=f"{self.ambient}:/usr/bin:/bin", ORCA_CLI_COMMAND=str(self.ambient / "orca"))
        self.cli("mobile-actions", "--prepare", env=changed)
        self.assertEqual(json.loads(self.profile.read_text()), original)
        self.cli("mobile-actions", "--refresh-executables", env=changed)
        self.assertEqual(json.loads(self.profile.read_text())["tools"]["orca"], str(self.ambient / "orca"))

    def test_linux_session_shim_path_is_preserved(self):
        if os.uname().sysname != "Linux":
            self.skipTest("Linux shim discovery")
        shim = self.home / ".config/orca/linux-orca-cli-shim/orca"
        shim.parent.mkdir(parents=True)
        shutil.copyfile(self.approved / "orca", shim)
        shim.chmod(0o700)
        changed = dict(self.env)
        changed.pop("ORCA_BIN", None)
        changed.pop("ORCA_CLI_COMMAND", None)
        self.cli("mobile-actions", "--prepare", env=changed)
        self.assertEqual(json.loads(self.profile.read_text())["tools"]["orca"], str(shim))

    def test_quick_command_literals_survive_spaces_and_quotes(self):
        self.prepare()
        actions = json.loads(self.cli("mobile-actions", "--json").stdout)
        for action in actions:
            words = shlex.split(action["command"])
            self.assertEqual(words[:3], [str(self.home / ".local/bin/orca-offload"), "_quick", str(self.profile)])
        result = self.cli("_quick", self.root / "missing.json", "status", ok=False)
        self.assertIn("--prepare", result.stderr)
        self.profile.chmod(0o644)
        self.assertIn("private executable profile", self.cli("_quick", self.profile, "status", ok=False).stderr)

    def test_manual_invocation_still_honors_fixture_overrides(self):
        self.prepare()
        (self.ambient / "orca").write_text("#!/bin/sh\nprintf 'alternate fixture\\n'\n")
        report = json.loads(self.cli("_paired-doctor", env=dict(self.env, ORCA_BIN=str(self.ambient / "orca"))).stdout)
        self.assertEqual(report["checks"][1]["status"], "fail")

    def test_missing_pinned_tool_never_falls_back_to_path(self):
        self.prepare()
        (self.approved / "git").unlink()
        report = json.loads(self.cli("_quick", self.profile, "_paired-doctor").stdout)
        self.assertEqual(report["checks"][0]["code"], "command_missing")

    def test_absolute_orca_bin_override_and_stable_symlink_upgrade(self):
        original = self.approved / "orca"
        target = self.approved / "orca-version-one"
        original.rename(target)
        original.symlink_to(target)
        changed = dict(self.env, ORCA_CLI_COMMAND="")
        self.cli("mobile-actions", "--prepare", env=changed)
        self.assertEqual(json.loads(self.profile.read_text())["tools"]["orca"], str(original))
        next_target = self.approved / "orca-version-two"
        shutil.copyfile(target, next_target)
        next_target.chmod(0o700)
        original.unlink()
        original.symlink_to(next_target)
        report = json.loads(self.cli("_quick", self.profile, "_paired-doctor").stdout)
        self.assertTrue(all(c["status"] == "pass" for c in report["checks"]))


@unittest.skipUnless(BINARY, "requires native helper")
class QuickWorker(unittest.TestCase):
    approve_fixture_checkpoints = False
    setUp = test_offload.OffloadTests.setUp
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    write_config = test_offload.OffloadTests.write_config
    wait = test_offload.OffloadTests.wait

    def test_background_worker_keeps_profile_and_normal_restore(self):
        self.env["ORCA_CLI_COMMAND"] = str(self.orca)
        self.cli("mobile-actions", "--prepare")
        profile = self.client_home / ".orca-offload/executables.json"
        self.env["ORCA_BIN"] = str(self.root / "unused-alternate-orca")
        batch_id = self.cli("_quick", profile, "start", self.config).stdout.decode().split()[-1]
        batch = self.client_home / ".orca-offload/batches" / batch_id
        self.wait(batch, lambda rows: any(row["phase"] == "awaiting-review" for row in rows))
        import fcntl
        with (batch / "worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        self.cli("_quick", profile, "review", batch_id, payload=b"yes\n")
        records = self.wait(batch, lambda rows: any(row.get("error") or row["phase"] == "launched" for row in rows))
        record, = records.values()
        self.assertEqual(record["phase"], "launched", record)
        self.assertEqual((Path(record["path"]) / "story").read_text(), "unstaged\n")


@unittest.skipUnless(BINARY, "requires native helper")
class QuickGitEnvironment(unittest.TestCase):
    """Git's own environment must not select programs or repositories."""
    setUp = test_offload.OffloadTests.setUp
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    write_config = test_offload.OffloadTests.write_config

    def prepare(self):
        self.env["ORCA_CLI_COMMAND"] = str(self.orca)
        self.cli("mobile-actions", "--prepare")
        return self.client_home / ".orca-offload/executables.json"

    def harmless_program(self):
        marker = self.root / "unpinned-program-ran"
        program = self.root / "unpinned program.sh"
        program.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        program.chmod(0o755)
        return marker, f"'{program}'"

    def test_pinned_command_ignores_programs_named_by_git_environment(self):
        profile = self.prepare()
        marker, program = self.harmless_program()
        config = self.root / "ambient gitconfig"
        config.write_text(f"[core]\n\tfsmonitor = {program}\n")
        xdg = self.root / "xdg"
        (xdg / "git").mkdir(parents=True)
        (xdg / "git/config").write_text(config.read_text())
        for ambient in (
            dict(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.fsmonitor", GIT_CONFIG_VALUE_0=program),
            dict(GIT_CONFIG_PARAMETERS="'" + f"core.fsmonitor={program}".replace("'", "'\\''") + "'"),
            dict(GIT_CONFIG_GLOBAL=str(config)),
            dict(GIT_CONFIG_SYSTEM=str(config), GIT_CONFIG_NOSYSTEM="0"),
            dict(XDG_CONFIG_HOME=str(xdg)),
        ):
            with self.subTest(ambient=sorted(ambient)):
                env = dict(self.env, **ambient)
                if "GIT_CONFIG_GLOBAL" not in ambient:
                    del env["GIT_CONFIG_GLOBAL"]
                # The fixture is live: plain Git does run the program.
                subprocess.run(["git", "-C", str(self.source), "status"], env=env, capture_output=True)
                self.assertTrue(marker.exists(), "fixture did not exercise Git's program lookup")
                marker.unlink()
                result = subprocess.run([*self.program, "_quick", str(profile), "preview", str(self.config)],
                                        env=env, capture_output=True, timeout=25)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                self.assertFalse(marker.exists())

    def test_repository_selecting_environment_cannot_redirect_the_snapshot(self):
        other = self.root / "other"
        self.git(self.root, "clone", str(self.source), str(other))
        self.git(other, "remote", "set-url", "origin", str(self.source))
        self.git(other, "reset", "--hard", "HEAD~1")
        def report(output):
            # The measured link speed differs between runs.
            return [line for line in output.decode().splitlines() if not line.startswith("Batch:")]

        expected = report(self.cli("preview", self.config).stdout)
        self.assertTrue(any("story" in line for line in expected), expected)
        profile = self.prepare()
        ambient = dict(self.env, GIT_DIR=str(other / ".git"), GIT_WORK_TREE=str(other),
                       GIT_INDEX_FILE=str(other / ".git/index"), GIT_COMMON_DIR=str(other / ".git"),
                       GIT_OBJECT_DIRECTORY=str(other / ".git/objects"), GIT_NAMESPACE="fixture")
        # With or without pinning, the configured source is the repository read.
        for prefix in ([], ["_quick", str(profile)]):
            with self.subTest(pinned=bool(prefix)):
                result = subprocess.run([*self.program, *prefix, "preview", str(self.config)],
                                        env=ambient, capture_output=True, timeout=25)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                self.assertEqual(report(result.stdout), expected)

    def test_unpinned_command_drops_injected_configuration_only(self):
        marker, program = self.harmless_program()
        env = dict(self.env, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.fsmonitor",
                   GIT_CONFIG_VALUE_0=program)
        result = subprocess.run([*self.program, "preview", str(self.config)], env=env,
                                capture_output=True, timeout=25)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertFalse(marker.exists())

    def test_stale_required_pin_names_the_tool_and_the_refresh_command(self):
        profile = self.prepare()
        value = json.loads(profile.read_text())
        original = value["tools"]["git"]
        value["tools"]["git"] = "/opt/old-git/bin/git"
        profile.write_text(json.dumps(value))
        result = self.cli("_quick", profile, "preview", self.config, success=False)
        message = result.stderr.decode()
        self.assertIn("git executable pinned for Quick Commands is missing", message)
        self.assertIn("/opt/old-git/bin/git", message)
        self.assertIn("mobile-actions --refresh-executables", message)
        self.assertNotIn("os error 2", message)
        # The upgrade path (mobile-actions --install calls the same preparation)
        # repairs the stale pin and keeps every working one.
        self.cli("mobile-actions", "--prepare")
        repaired = json.loads(profile.read_text())
        self.assertEqual(repaired["tools"]["git"], original)
        value["tools"]["git"] = original
        self.assertEqual(repaired, value)
        self.cli("_quick", profile, "preview", self.config)


@unittest.skipUnless(BINARY, "requires native helper")
class QuickReleaseInstall(unittest.TestCase):
    setUp = test_release_install.ReleaseInstall.setUp
    serve = test_mobile.Mobile.serve

    def test_normal_installer_and_upgrade_prepare_and_preserve_pins(self):
        # A tiny release fixture delegates Mobile operations to the actual
        # native test build, while reporting the synthetic published revision.
        payload = ("#!/bin/sh\nif [ \"$1\" = --revision ]; then echo " + REVISION + "; exit 0; fi\n"
                   + "exec " + shlex.quote(str(Path(BINARY).resolve())) + ' "$@"\n').encode()
        artifacts = self.root / "native-action-artifacts"
        for target in package_release.TARGETS:
            folder = artifacts / f"orca-offload-{target}"
            folder.mkdir(parents=True)
            native_package(folder, target, payload=payload)
        package_release.package(artifacts, self.assets, REVISION, "v0.2.0")
        self.commands = [{"id": "orca-offload-status", "command": '"$HOME/.local/bin/orca-offload" status'}]
        self.requests = []
        self.refuse = self.reply_id = None
        self.serve()
        orca = self.bin / "fixture-orca"
        orca.write_text("#!/bin/sh\nprintf '{\"ok\":true}\\n'\n")
        orca.chmod(0o700)
        env = dict(self.env, ORCA_USER_DATA_PATH=str(self.home), ORCA_CLI_COMMAND=str(orca))
        expected = json.loads(subprocess.check_output([BINARY, "mobile-actions", "--json"], env=env))

        def install():
            result = subprocess.run(["sh", str(self.assets / "install.sh")], env=env,
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        install()
        profile_path = self.home / ".orca-offload/executables.json"
        profile = json.loads(profile_path.read_text())
        self.assertEqual(profile["tools"]["orca"], str(orca))
        self.assertEqual(self.commands, expected)
        for command in self.commands:
            self.assertEqual(shlex.split(command["command"])[1:3], ["_quick", str(profile_path)])
        alternative = self.bin / "fixture-orca-after-upgrade"
        shutil.copyfile(orca, alternative)
        alternative.chmod(0o700)
        env["ORCA_CLI_COMMAND"] = str(alternative)
        install()
        self.assertEqual(json.loads(profile_path.read_text()), profile)
        self.assertEqual(self.commands, expected)
        # A pin that stopped existing is refreshed by the next upgrade; the
        # others are still the earlier trust decision.
        orca.unlink()
        install()
        refreshed = json.loads(profile_path.read_text())
        self.assertEqual(refreshed["tools"]["orca"], str(alternative))
        self.assertEqual(dict(refreshed, tools=dict(refreshed["tools"], orca=str(orca))), profile)
