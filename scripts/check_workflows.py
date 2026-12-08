#!/usr/bin/env python3
"""Validate action pins and the repository's release dependency graph (PyYAML)."""
from pathlib import Path
import re

import yaml

ROOT = Path(__file__).resolve().parents[1]
PIN = re.compile(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}\Z")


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
        require("pull_request_target" not in workflow.get("on", {}), f"{name}: unsafe PR trigger")
        require(workflow.get("permissions") == {"contents": "read"}, f"{name}: default permissions must be read-only")
        jobs = workflow.get("jobs", {})
        for job_name, job in jobs.items():
            if "uses" not in job:
                require(0 < int(job.get("timeout-minutes", 0)) <= 30, f"{name}/{job_name}: bounded timeout required")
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
