"""Benign mutations prove that required workflow policy failures are detected."""
import copy
import unittest

from scripts.check_workflows import check, load_workflows


class WorkflowPolicy(unittest.TestCase):
    def setUp(self):
        self.workflows = copy.deepcopy(load_workflows())

    def test_current_workflows(self):
        self.assertEqual(check(self.workflows), [])

    def test_mutable_action_is_rejected(self):
        self.workflows["ci.yml"]["jobs"]["integration"]["steps"][0]["uses"] = "actions/checkout@v6"
        self.assertTrue(any("full commit SHA" in e for e in check(self.workflows)))

    def test_missing_audit_gate(self):
        self.workflows["rust.yml"]["jobs"]["release"]["needs"] = ["installed"]
        self.assertTrue(any("release must require" in e for e in check(self.workflows)))

    def test_cycle_is_rejected(self):
        self.workflows["rust.yml"]["jobs"]["native"]["needs"] = "installed"
        self.assertTrue(any("cycle" in e for e in check(self.workflows)))

    def test_unreachable_audit_and_pr_publishing_are_rejected(self):
        jobs = self.workflows["rust.yml"]["jobs"]
        jobs["audit"]["if"] = "github.event_name == 'pull_request'"
        jobs["release"]["if"] = "always()"
        errors = check(self.workflows)
        self.assertTrue(any("reachable" in e for e in errors))
        self.assertTrue(any("only publish" in e for e in errors))

    def test_pr_filter_and_untrusted_write_are_rejected(self):
        self.workflows["publication.yml"]["on"]["pull_request"] = {"paths": ["Cargo.lock"]}
        self.workflows["ci.yml"]["jobs"]["integration"]["permissions"] = {"contents": "write"}
        errors = check(self.workflows)
        self.assertTrue(any("filters" in e for e in errors))
        self.assertTrue(any("unexpected write" in e for e in errors))

    def test_manual_only_history_audit_is_rejected(self):
        self.workflows["publication.yml"]["jobs"]["retained-output"]["if"] = "github.event_name == 'workflow_dispatch'"
        self.assertTrue(any("must gate pushes" in e for e in check(self.workflows)))

    def test_bridge_suite_is_required_in_both_node_commands(self):
        for name, job in (("publication.yml", "receiver"), ("rust.yml", "native")):
            with self.subTest(workflow=name):
                workflows = copy.deepcopy(self.workflows)
                for step in workflows[name]["jobs"][job]["steps"]:
                    if "run" in step:
                        step["run"] = step["run"].replace("receiver/bridge.test.mjs", "")
                self.assertTrue(any("bridge tests must run" in e for e in check(workflows)))

    def test_historical_audit_errors_cannot_be_ignored(self):
        steps = self.workflows["publication.yml"]["jobs"]["retained-output"]["steps"]
        for step in steps:
            if step.get("run") == "python3 scripts/audit_retained.py":
                step["continue-on-error"] = "true"
        self.assertTrue(any("propagate failures" in e for e in check(self.workflows)))

    def release_steps(self):
        return self.workflows["rust.yml"]["jobs"]["release"]["steps"]

    def step(self, text):
        found, = [step for step in self.release_steps() if text in step.get("run", "")]
        return found

    def test_each_release_gate_is_required(self):
        for text, error in (("merge-base --is-ancestor", "commit on main"),
                            ("package_release.py", "package verified artifacts"),
                            ("--version)", "reported version"),
                            ("audit_retained.py --directory release", "scan the assets"),
                            ("publish_release.sh", "rerun-safe script")):
            with self.subTest(gate=text):
                workflows = copy.deepcopy(self.workflows)
                steps = workflows["rust.yml"]["jobs"]["release"]["steps"]
                steps[:] = [step for step in steps if text not in step.get("run", "")]
                self.assertTrue(any(error in e for e in check(workflows)), check(workflows))

    def test_release_gates_cannot_follow_publication_or_be_skipped(self):
        steps = self.release_steps()
        scan = self.step("audit_retained.py --directory release")
        steps.remove(scan)
        steps.append(scan)
        errors = check(self.workflows)
        self.assertTrue(any("before publishing" in e for e in errors))
        self.assertTrue(any("last release step" in e for e in errors))
        for change in ({"continue-on-error": "true"}, {"if": "always()"}):
            with self.subTest(change=change):
                workflows = copy.deepcopy(self.workflows)
                workflows["rust.yml"]["jobs"]["release"]["steps"][1].update(change)
                self.assertTrue(any("propagate failures" in e for e in check(workflows)))

    def test_ancestry_gate_needs_full_history_and_main(self):
        self.release_steps()[0]["with"].pop("fetch-depth")
        self.step("merge-base")["run"] = 'git merge-base --is-ancestor "$GITHUB_SHA" HEAD'
        errors = check(self.workflows)
        self.assertTrue(any("full history" in e for e in errors))
        self.assertTrue(any("commit on main" in e for e in errors))

    def test_direct_release_commands_are_rejected(self):
        self.release_steps().insert(1, {"run": 'gh release edit "$GITHUB_REF_NAME" --draft=false'})
        self.assertTrue(any("only change through" in e for e in check(self.workflows)))

    def test_dynamic_linux_helpers_are_rejected(self):
        for job, text, error in (("native", "check_static.py", "native: Linux helpers must be checked"),
                                 ("installed", "check_static.py", "installed: Linux helpers must be checked"),
                                 ("native", "unknown-linux-musl", "static musl target")):
            with self.subTest(job=job, text=text):
                workflows = copy.deepcopy(self.workflows)
                for step in workflows["rust.yml"]["jobs"][job]["steps"]:
                    if "run" in step:
                        step["run"] = "\n".join(line for line in step["run"].splitlines() if text not in line)
                self.assertTrue(any(error in e for e in check(workflows)), check(workflows))


    # Each entry weakens one command so that its failure no longer fails the step.
    NEUTERS = {
        "alternative": lambda line: line + " || true",
        "alternative colon": lambda line: line + " || :",
        "alternative echo": lambda line: line + " || echo ignored",
        "errexit off": lambda line: "set +e\n" + line,
        "errexit off by name": lambda line: "set +o errexit\n" + line,
        "status discarded": lambda line: line + "; true",
        "exit zero": lambda line: line + "; exit 0",
        "conditional chain": lambda line: line + " && echo passed\necho done",
        "if wrapper": lambda line: "if " + line + "; then echo passed; fi",
        "negated": lambda line: "! " + line,
        "background": lambda line: line + " &",
        "comment": lambda line: line + " # reviewed",
        "extra command": lambda line: line + "\necho done",
        "commented out": lambda line: "# " + line + "\ntrue",
    }
    GATES = (("release", "merge-base --is-ancestor", "commit on main"),
             ("release", "package_release.py", "package verified artifacts"),
             ("release", "--version)", "reported version"),
             ("release", "audit_retained.py --directory release", "scan the assets"),
             ("release", "publish_release.sh", "rerun-safe script"),
             ("native", "check_static.py", "native: Linux helpers must be checked"),
             ("installed", "check_static.py", "installed: Linux helpers must be checked"))

    def test_a_gate_whose_failure_is_ignored_is_rejected(self):
        for job, text, error in self.GATES:
            for label, neuter in self.NEUTERS.items():
                with self.subTest(job=job, gate=text, neuter=label):
                    workflows = copy.deepcopy(self.workflows)
                    changed = 0
                    for step in workflows["rust.yml"]["jobs"][job]["steps"]:
                        rows = step.get("run", "").split("\n")
                        for index, row in enumerate(rows):
                            if text in row:
                                indent = row[:len(row) - len(row.lstrip())]
                                rows[index] = "\n".join(indent + part for part in neuter(row.strip()).split("\n"))
                                changed += 1
                        if "run" in step:
                            step["run"] = "\n".join(rows)
                    self.assertEqual(changed, 1)
                    self.assertTrue(any(error in e for e in check(workflows)), check(workflows))

    def test_shell_settings_that_hide_failures_are_rejected(self):
        for job, text, _ in self.GATES:
            for change in ({"shell": "bash {0}"}, {"shell": "sh"}, {"working-directory": "/tmp"},
                           {"env": {"GITHUB_SHA": "main"}}):
                if job != "release" and "shell" not in change:
                    continue
                with self.subTest(job=job, gate=text, change=change):
                    workflows = copy.deepcopy(self.workflows)
                    step, = [step for step in workflows["rust.yml"]["jobs"][job]["steps"]
                             if text in step.get("run", "")]
                    step.update(change)
                    errors = check(workflows)
                    self.assertTrue(any("default bash shell" in e or "unreviewed settings" in e
                                        or "only the release token" in e for e in errors), errors)
        for scope in (self.workflows["rust.yml"], self.workflows["rust.yml"]["jobs"]["release"]):
            scope["defaults"] = {"run": {"shell": "bash {0}"}}
            self.assertTrue(any("default shells" in e for e in check(self.workflows)))
            del scope["defaults"]

    def test_inserted_release_commands_are_rejected(self):
        self.release_steps().insert(1, {"run": "git update-ref refs/remotes/origin/main HEAD"})
        self.assertTrue(any("exactly the reviewed ones" in e for e in check(self.workflows)))

    def test_ignored_failures_are_rejected_in_every_workflow(self):
        for name, job in (("ci.yml", "integration"), ("publication.yml", "disclosure"),
                          ("publication.yml", "dependencies"), ("rust.yml", "native")):
            for label in ("alternative", "errexit off", "status discarded", "exit zero"):
                with self.subTest(workflow=name, job=job, neuter=label):
                    workflows = copy.deepcopy(self.workflows)
                    step = [step for step in workflows[name]["jobs"][job]["steps"] if "run" in step][-1]
                    rows = step["run"].rstrip("\n").split("\n")
                    rows[-1] = self.NEUTERS[label](rows[-1])
                    step["run"] = "\n".join(rows)
                    self.assertTrue(any("must not ignore a failing command" in e for e in check(workflows)),
                                    check(workflows))


class StaticHelper(unittest.TestCase):
    def test_dynamic_and_static_programs_are_told_apart(self):
        import shutil
        import subprocess
        import tempfile
        from pathlib import Path
        from scripts.check_static import problems
        if not (shutil.which("readelf") and shutil.which("cc")):
            self.skipTest("requires readelf and a C compiler")
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "fixture.c"
            source.write_text("#include <stdio.h>\nint main(void) { puts(\"fixture\"); return 0; }\n")
            dynamic = Path(root) / "dynamic"
            subprocess.run(["cc", str(source), "-o", str(dynamic)], check=True)
            found = problems(str(dynamic))
            self.assertIn("requests a dynamic loader", found)
            self.assertTrue(any(item.startswith("needs ") for item in found), found)
            static = Path(root) / "static"
            if subprocess.run(["cc", "-static", str(source), "-o", str(static)],
                              capture_output=True).returncode == 0:
                self.assertEqual(problems(str(static)), [])
