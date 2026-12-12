"""The agent plugin shared by Claude Code, Codex and Mistral Vibe, and its installer."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

try:
    import tomllib
except ImportError:  # Python before 3.11
    tomllib = None

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = ROOT / "agent-plugin"
PLUGIN = PLUGIN_ROOT / "plugins/orca-offload"
SKILL = PLUGIN / "skills/orca-offload/SKILL.md"
BINARY = os.environ.get("OFFLOAD_TEST_BINARY")


def frontmatter(text):
    match = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert match, "SKILL.md has no frontmatter"
    fields = {}
    for line in match.group(1).splitlines():
        if line and not line.startswith(" "):
            key, _, value = line.partition(":")
            fields[key] = value.strip()
    return fields


class PluginFiles(unittest.TestCase):
    def test_every_plugin_file_is_compiled_into_the_helper(self):
        source = (ROOT / "src/agent_plugins.rs").read_text()
        embedded = set(re.findall(r'^\s+"([^"]+)",$', source.split("plugin_files![")[1].split("];")[0], re.M))
        on_disk = {str(p.relative_to(PLUGIN_ROOT)) for p in PLUGIN_ROOT.rglob("*") if p.is_file()}
        self.assertEqual(embedded, on_disk)

    def test_manifests_parse_and_carry_the_version_placeholder(self):
        for path in PLUGIN_ROOT.rglob("*.json"):
            with self.subTest(path=path.name):
                json.loads(path.read_text())
        for manifest in ("plugin.json", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json"):
            data = json.loads((PLUGIN / manifest).read_text())
            self.assertEqual((data["name"], data["version"]), ("orca-offload", "0.0.0-dev"))
        claude = json.loads((PLUGIN_ROOT / ".claude-plugin/marketplace.json").read_text())
        codex = json.loads((PLUGIN_ROOT / ".agents/plugins/marketplace.json").read_text())
        for market in (claude, codex):
            self.assertEqual(market["name"], "orca-offload")
            self.assertEqual([p["name"] for p in market["plugins"]], ["orca-offload"])
        self.assertEqual(claude["plugins"][0]["source"], "./plugins/orca-offload")
        self.assertEqual(codex["plugins"][0]["source"]["path"], "./plugins/orca-offload")

    def test_skill_frontmatter_satisfies_all_three_agents(self):
        fields = frontmatter(SKILL.read_text())
        self.assertRegex(fields["name"], r"^[a-z0-9]+(-[a-z0-9]+)*$")
        self.assertEqual(fields["name"], SKILL.parent.name)
        # Codex rejects angle brackets; Codex and Vibe cap descriptions at 1024.
        self.assertLessEqual(len(fields["description"]), 1024)
        self.assertNotRegex(fields["description"], r"[<>]")

    def test_hooks_point_at_the_shipped_script(self):
        claude = json.loads((PLUGIN / "hooks/hooks.json").read_text())
        command = claude["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        self.assertIn("${CLAUDE_PLUGIN_ROOT}/hooks/session-context.sh", command)
        text = (PLUGIN / "ai.mistral.vibe/hooks.toml").read_text()
        self.assertIn('${PLUGIN_ROOT}/hooks/session-context.sh\\" --vibe', text)
        if tomllib:
            hook, = tomllib.loads(text)["hooks"]
            self.assertEqual(hook["type"], "session_start")
            self.assertIn("${PLUGIN_ROOT}/hooks/session-context.sh", hook["command"])
            self.assertIn("--vibe", hook["command"])

    def test_hook_script_is_silent_without_the_helper(self):
        with tempfile.TemporaryDirectory() as home:
            result = subprocess.run(["sh", str(PLUGIN / "hooks/session-context.sh")],
                                    env={"HOME": home, "PATH": "/usr/bin:/bin"},
                                    capture_output=True, text=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))


@unittest.skipUnless(BINARY, "requires native helper")
class SkillMatchesHelper(unittest.TestCase):
    def test_skill_names_only_commands_the_helper_has(self):
        usage = subprocess.run([BINARY, "--help"], capture_output=True, text=True, check=True).stdout
        commands = set(re.findall(r"orca-offload ([a-z][a-z-]+)", SKILL.read_text()))
        self.assertTrue(commands)
        for command in commands:
            with self.subTest(command=command):
                self.assertRegex(usage, rf"(^|\| ){re.escape(command)}\b")
        for flag in ("--follow", "--fix", "--paired"):
            self.assertIn(flag, usage)


@unittest.skipUnless(BINARY, "requires native helper")
class AgentsInstall(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.bin = self.root / "bin"
        self.vibe = self.root / "vibe"
        for d in (self.home, self.bin, self.vibe):
            d.mkdir()
        # Agent CLIs that record their arguments. Both accept a repeated add;
        # Codex refuses a marketplace of the same name from another source
        # (modelled by a "codex-foreign" file) until it is removed.
        for name in ("claude", "codex"):
            script = self.bin / name
            script.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{self.root}/{name}.log"\n'
                              f'[ -f "{self.root}/{name}-fail" ] && {{ echo "simulated failure"; exit 1; }}\n'
                              f'case "$*" in "plugin marketplace add"*) [ -f "{self.root}/{name}-foreign" ] && {{ echo "already added from a different source"; exit 1; }};;\n'
                              f'"plugin marketplace remove"*) rm -f "{self.root}/{name}-foreign";; esac\n'
                              'exit 0\n')
            script.chmod(0o755)
        (self.bin / "vibe").write_text("#!/bin/sh\nexit 0\n")
        (self.bin / "vibe").chmod(0o755)
        self.env = {"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin", "VIBE_HOME": str(self.vibe)}

    def agents(self, action, ok=True):
        result = subprocess.run([BINARY, "agents", action], env=self.env, capture_output=True,
                                text=True, timeout=30)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def log(self, name):
        path = self.root / f"{name}.log"
        return path.read_text().splitlines() if path.exists() else []

    def test_install_writes_one_plugin_and_registers_it_with_each_agent(self):
        output = self.agents("install").stdout
        plugin = self.home / ".local/share/orca-offload/agent-plugin"
        for manifest in ("plugin.json", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json"):
            version = json.loads((plugin / "plugins/orca-offload" / manifest).read_text())["version"]
            self.assertRegex(version, r"^(\d+\.\d+\.\d+|0\.0\.0-dev\.[0-9a-f]{12})$")
        script = plugin / "plugins/orca-offload/hooks/session-context.sh"
        self.assertTrue(os.access(script, os.X_OK))
        self.assertIn(f"plugin marketplace add {plugin} --scope user", self.log("claude"))
        self.assertIn("plugin install orca-offload@orca-offload --scope user", self.log("claude"))
        self.assertIn(f"plugin marketplace add {plugin}", self.log("codex"))
        self.assertIn("plugin add orca-offload@orca-offload", self.log("codex"))
        link = self.vibe / "plugins/orca-offload"
        self.assertEqual(Path(os.readlink(link)), plugin / "plugins/orca-offload")
        for agent in ("Claude Code", "Codex", "Mistral Vibe"):
            self.assertIn(agent + ": plugin", output)
        # Running it again replaces the files and installs again.
        self.agents("install")
        self.assertEqual(self.log("claude").count("plugin install orca-offload@orca-offload --scope user"), 2)
        self.assertEqual(list(plugin.parent.glob(".agent-plugin-*")), [])
        self.agents("remove")
        self.assertFalse(plugin.exists())
        self.assertFalse(link.is_symlink())
        self.assertIn("plugin uninstall orca-offload@orca-offload --scope user", self.log("claude"))
        self.assertIn("plugin remove orca-offload@orca-offload", self.log("codex"))

    def test_a_vibe_plugin_folder_it_did_not_make_is_left_alone(self):
        foreign = self.vibe / "plugins/orca-offload"
        foreign.mkdir(parents=True)
        (foreign / "plugin.json").write_text("{}")
        result = self.agents("install", ok=False)
        self.assertIn("is not this helper's link", result.stdout)
        self.assertEqual((foreign / "plugin.json").read_text(), "{}")
        self.agents("remove")
        self.assertTrue(foreign.is_dir())

    def test_codex_marketplace_from_elsewhere_is_replaced(self):
        (self.root / "codex-foreign").touch()
        self.agents("install")
        log = self.log("codex")
        self.assertIn("plugin marketplace remove orca-offload", log)
        self.assertEqual(log[-1], "plugin add orca-offload@orca-offload")

    def test_an_agent_cli_failure_is_reported_not_hidden(self):
        (self.root / "claude-fail").touch()
        result = self.agents("install", ok=False)
        self.assertIn("Claude Code: simulated failure", result.stdout)
        self.assertIn("Codex: plugin installed", result.stdout)
        self.assertIn("orca-offload agents install", result.stderr)

    def test_missing_agents_are_skipped(self):
        for name in ("claude", "codex", "vibe"):
            (self.bin / name).unlink()
        self.env["PATH"] = f"{self.bin}:/usr/bin:/bin"
        output = self.agents("install").stdout
        self.assertEqual(output.count("not installed; skipped"), 3)
        self.assertFalse((self.vibe / "plugins").exists())

    def test_usage(self):
        self.assertIn("invalid arguments", self.agents("bogus", ok=False).stderr)
