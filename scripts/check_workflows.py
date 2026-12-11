#!/usr/bin/env python3
"""Validate action pins and the repository's release dependency graph (PyYAML)."""
from pathlib import Path
import re

import yaml

ROOT = Path(__file__).resolve().parents[1]
PIN = re.compile(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}\Z")
# Shell that lets a failed command pass: an alternative after `||`, errexit or
# pipefail switched off, or a line that ends by discarding its status.
NEUTERED = re.compile(r"\|\||\bset\s+\+|\bset\s+-o\s+(?:no)|;\s*(?:true|:|exit\s+0)\s*(?:#.*)?$", re.MULTILINE)
# The release job, as reviewed: every command of every step, in order. Gates are
# compared as whole commands, so appending `|| true`, a comment or another
# command to one is a difference, not a match.
ANCESTRY = ['git merge-base --is-ancestor "$GITHUB_SHA" refs/remotes/origin/main']
PACKAGE = ['python3 scripts/package_release.py artifacts release "$GITHUB_SHA" "$GITHUB_REF_NAME"']
VERSION = ['mkdir "$RUNNER_TEMP/packaged"',
           'tar -xzf release/orca-offload-Linux-X64.tar.gz -C "$RUNNER_TEMP/packaged" orca-offload',
           'test "$("$RUNNER_TEMP/packaged/orca-offload" --version)" = "orca-offload $GITHUB_REF_NAME ($GITHUB_SHA)"']
SCANNER = ["go install github.com/zricethezav/gitleaks/v8@v8.24.3"]
SCAN = ["python3 scripts/audit_retained.py --directory release"]
PUBLISH = ['sh scripts/publish_release.sh "$GITHUB_REF_NAME" release']
RELEASE_COMMANDS = [ANCESTRY, PACKAGE, VERSION, SCANNER, SCAN, PUBLISH]
STATIC_INSTALLED = ['if [[ "$RUNNER_OS" == Linux ]]; then',
                    'python3 scripts/check_static.py "$install_dir/orca-offload"',
                    "fi"]


def lines(step):
    """A step's commands, one per line, without indentation or blank lines."""
    return [line.strip() for line in step.get("run", "").splitlines() if line.strip()]


def load_workflows(root=ROOT):
    # BaseLoader retains 'on' as a string, independent of YAML 1.1 booleans.
    return {p.name: yaml.load(p.read_text(), Loader=yaml.BaseLoader)
            for p in (root / ".github/workflows").glob("*.y*ml")}


def check(workflows):
    errors = []

    def require(ok, message):
        if not ok:
            errors.append(message)

    def walk(value, label):
        if isinstance(value, dict):
            for key, child in value.items():
                if key == "uses":
                    local = isinstance(child, str) and child.startswith("./.github/workflows/")
                    require(isinstance(child, str) and (bool(PIN.fullmatch(child)) or
                            (local and child.removeprefix("./.github/workflows/") in workflows)),
                            f"{label}: action must use a full commit SHA: {child}")
                walk(child, label)
        elif isinstance(value, list):
            for child in value:
                walk(child, label)

    for name, workflow in workflows.items():
        walk(workflow, name)
        require("defaults" not in workflow, f"{name}: default shells and directories are not allowed")
        require("pull_request_target" not in workflow.get("on", {}), f"{name}: unsafe PR trigger")
        require(workflow.get("permissions") == {"contents": "read"}, f"{name}: default permissions must be read-only")
        jobs = workflow.get("jobs", {})
        for job_name, job in jobs.items():
            if "uses" not in job:
                require(0 < int(job.get("timeout-minutes", 0)) <= 30, f"{name}/{job_name}: bounded timeout required")
            require("defaults" not in job, f"{name}/{job_name}: default shells and directories are not allowed")
            for step in job.get("steps", []):
                # GitHub's default shell, and `bash`, stop at the first failing
                # command; a custom shell template need not.
                require(step.get("shell", "bash") == "bash", f"{name}/{job_name}: only the default bash shell is allowed")
                require(not NEUTERED.search(step.get("run", "")),
                        f"{name}/{job_name}: a step must not ignore a failing command: {step.get('name', step.get('run', ''))[:60]}")
            for permission in job.get("permissions", {}).values():
                if permission == "write":
                    require((name, job_name) == ("rust.yml", "release"), f"{name}/{job_name}: unexpected write permission")
        def visit(job_name, stack):
            require(job_name in jobs, f"{name}: missing dependency {job_name}")
            require(job_name not in stack, f"{name}: dependency cycle at {job_name}")
            if job_name not in jobs or job_name in stack:
                return
            deps = jobs[job_name].get("needs", [])
            for dep in ([deps] if isinstance(deps, str) else deps):
                visit(dep, stack + [job_name])
        for job_name in jobs:
            visit(job_name, [])

    rust = workflows["rust.yml"]["jobs"]
    release = rust["release"]
    require(set(release.get("needs", [])) >= {"installed", "audit"}, "release must require installed artifacts and audit")
    require(release.get("if") == "github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v')",
            "release must only publish version tag pushes")
    steps = release.get("steps", [])
    commands = [step.get("run", "") for step in steps]
    scripts = [lines(step) for step in steps]

    def position(command, message):
        found = [index for index, script in enumerate(scripts) if script == command]
        require(len(found) == 1, message)
        return found[0] if found else -1

    publish = position(PUBLISH, "release must publish through the rerun-safe script")
    gates = [
        position(ANCESTRY, "release must require the tagged commit on main"),
        position(PACKAGE, "release must package verified artifacts for this tag"),
        position(VERSION, "release must compare the helper's reported version with the tag"),
        position(SCAN, "release must scan the assets it publishes"),
    ]
    require([script for script in scripts if script] == RELEASE_COMMANDS,
            "release commands must be exactly the reviewed ones; update RELEASE_COMMANDS with the workflow")
    for index, step in enumerate(steps):
        allowed = {"name", "run"} if "run" in step else {"name", "uses", "with"}
        if index == publish:
            allowed.add("env")
            require(step.get("env") == {"GH_TOKEN": "${{ github.token }}"}, "only the release token may be passed to the publisher")
        # `if` and `continue-on-error` are reported by their own check below.
        require(set(step) - {"if", "continue-on-error"} <= allowed,
                f"release step has unreviewed settings: {sorted(set(step) - allowed)}")
    require(publish >= 0 and all(0 <= gate < publish for gate in gates) and gates == sorted(gates),
            "release gates must all run, in order, before publishing")
    require(publish == len(steps) - 1, "publishing must be the last release step")
    require(not any("gh release" in run for run in commands),
            "release state may only change through the rerun-safe script")
    require(all(step.get("continue-on-error", "false") == "false" and "if" not in step for step in steps)
            and release.get("continue-on-error", "false") == "false",
            "release steps must all run and propagate failures")
    require(any(step.get("uses", "").startswith("actions/checkout@")
                and step.get("with", {}).get("fetch-depth") == "0"
                and step.get("with", {}).get("persist-credentials") == "false" for step in steps[:1]),
            "release must check out full history without persisted credentials")
    native = [step for step in rust["native"].get("steps", []) if "check_static.py" in step.get("run", "")]
    require(len(native) == 1 and lines(native[0]) == ["python3 scripts/check_static.py target/release/orca-offload"]
            and native[0].get("if") == "runner.os == 'Linux'"
            and native[0].get("continue-on-error", "false") == "false",
            "native: Linux helpers must be checked for static linking")
    installed = [lines(step) for step in rust["installed"].get("steps", [])
                 if "check_static.py" in step.get("run", "") and "if" not in step
                 and step.get("continue-on-error", "false") == "false"]
    require(len(installed) == 1 and installed[0][:1] == ["set -euo pipefail"]
            and any(installed[0][at:at + 3] == STATIC_INSTALLED for at in range(len(installed[0])))
            and sum(line.startswith("set ") for line in installed[0]) == 1,
            "installed: Linux helpers must be checked for static linking")
    require(any("unknown-linux-musl" in step.get("run", "") for step in rust["native"].get("steps", [])),
            "native: Linux helpers must be built for the static musl target")
    require(rust["audit"].get("uses") == "./.github/workflows/publication.yml", "release audit must run at caller commit")
    require(rust["audit"].get("if") == "github.event_name != 'pull_request'", "release audit must be reachable on tag pushes")
    audit = workflows["publication.yml"]
    require({"pull_request", "workflow_call"} <= set(audit["on"]), "audit must run on PRs and workflow calls")
    require(not (audit["on"].get("pull_request") or {}), "PR audit must not have path or branch filters")
    for name in ("policy", "receiver", "disclosure", "dependencies"):
        require(name in audit["jobs"] and "if" not in audit["jobs"][name], f"audit/{name} must always run")
    require(audit["jobs"]["retained-output"].get("if") == "github.event_name != 'pull_request'",
            "historical output scan must gate pushes, tags and manual runs")
    retained = audit["jobs"]["retained-output"]
    require(any(step.get("run") == "python3 scripts/audit_retained.py"
                and step.get("continue-on-error", "false") == "false"
                for step in retained.get("steps", []))
            and retained.get("continue-on-error", "false") == "false",
            "historical audit must execute and propagate failures")
    require({"push", "workflow_dispatch"} <= set(workflows["rust.yml"]["on"]),
            "Rust must call the audit on pushes and manual runs")
    for label, job in (("publication", audit["jobs"]["receiver"]), ("native", rust["native"])):
        commands = "\n".join(step.get("run", "") for step in job.get("steps", []))
        require("receiver/bridge.test.mjs" in commands, f"{label}: receiver bridge tests must run")
    return errors


if __name__ == "__main__":
    failures = check(load_workflows())
    if failures:
        raise SystemExit("\n".join(failures))
    print("Workflow pins, permissions and release gates are valid.")
