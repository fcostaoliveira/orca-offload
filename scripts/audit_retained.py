#!/usr/bin/env python3
"""Read-only, fully paginated historical audit; exhausted budgets fail the job.

No running/current run is awaited or scanned. API lists are not transactional:
the cutoff excludes records completed/created after the snapshot began. Missing
output from a completed attempt with steps is an error, never a successful skip.
"""
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
from threading import Timer
import zipfile

CHUNK = 64 * 1024
MAX_RESPONSE = 256 * 1024 * 1024
MAX_DOWNLOADED = 4 * 1024 * 1024 * 1024
MAX_MEMBER = 128 * 1024 * 1024
MAX_EXPANDED = 4 * 1024 * 1024 * 1024


class GhApi:
    def __init__(self, repository, *, page_size=100, max_pages=1000, max_requests=10000):
        self.repository = repository
        self.page_size = page_size
        self.max_pages = max_pages
        self.max_requests = max_requests
        self.requests = 0
        self.downloaded = 0

    def download(self, endpoint, target):
        self.requests += 1
        if self.requests > self.max_requests:
            raise ValueError("audit API request budget exceeded; audit incomplete")
        with subprocess.Popen(["gh", "api", "repos/" + self.repository + endpoint],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            timer = Timer(90, process.kill)
            timer.start()
            size = 0
            try:
                while True:
                    chunk = process.stdout.read(CHUNK)
                    if not chunk:
                        break
                    size += len(chunk)
                    self.downloaded += len(chunk)
                    if size > MAX_RESPONSE or self.downloaded > MAX_DOWNLOADED:
                        raise ValueError("audit download byte budget exceeded; audit incomplete")
                    target.write(chunk)
                status = process.wait()
                if status < 0:
                    raise TimeoutError("audit API request interrupted or timed out")
                if status:
                    raise subprocess.CalledProcessError(status, "gh api " + endpoint)
            finally:
                timer.cancel()
                if process.poll() is None:
                    process.kill()

    def json(self, endpoint):
        # Memory is bounded by the response budget, independently of pagination.
        with tempfile.TemporaryFile() as output:
            self.download(endpoint, output)
            output.seek(0)
            return json.load(output)

    def pages(self, endpoint, key=None):
        separator = "&" if "?" in endpoint else "?"
        count = 0
        expected = 0
        for page in range(1, self.max_pages + 1):
            result = self.json(f"{endpoint}{separator}per_page={self.page_size}&page={page}")
            rows = result[key] if key else result
            if not isinstance(rows, list) or len(rows) > self.page_size:
                raise ValueError("unexpected audit API page")
            if key and page == 1:
                expected = result.get("total_count", 0)
            count += len(rows)
            yield rows
            if len(rows) < self.page_size:
                if count < expected:
                    raise ValueError("audit pagination ended before total_count; audit incomplete")
                return
        raise ValueError("audit pagination budget exceeded; audit incomplete")

    def rows(self, endpoint, key=None):
        for page in self.pages(endpoint, key):
            yield from page


class Evidence:
    def __init__(self, root, *, max_member=MAX_MEMBER, max_expanded=MAX_EXPANDED,
                 max_members=100000):
        self.root = Path(root)
        self.max_member = max_member
        self.max_expanded = max_expanded
        self.max_members = max_members
        self.members = 0
        self.expanded = 0

    def store(self, stream, declared=None, *, strings=True):
        if declared is not None and (declared < 0 or declared > self.max_member):
            raise ValueError("audit member byte budget exceeded; audit incomplete")
        self.members += 1
        if self.members > self.max_members:
            raise ValueError("audit member count budget exceeded; audit incomplete")
        target = self.root / str(self.members)
        size = 0
        prefix = b""
        with target.open("wb") as output:
            while True:
                chunk = stream.read(min(CHUNK, self.max_member - size + 1))
                if not chunk:
                    break
                size += len(chunk)
                self.expanded += len(chunk)
                if size > self.max_member or self.expanded > self.max_expanded:
                    raise ValueError("audit expanded byte budget exceeded; audit incomplete")
                if len(prefix) < 8192:
                    prefix += chunk[:8192 - len(prefix)]
                output.write(chunk)
        if declared is not None and size != declared:
            raise ValueError("audit member declared/actual size mismatch")
        if strings and b"\x00" in prefix:
            with subprocess.Popen(["strings", "-a", str(target)], stdout=subprocess.PIPE) as process:
                try:
                    self.store(process.stdout, strings=False)
                    if process.wait(timeout=60):
                        raise ValueError("audit strings extraction failed")
                finally:
                    if process.poll() is None:
                        process.kill()
        return target

    def unpack(self, stream, nested=False):
        with zipfile.ZipFile(stream) as archive:
            for entry in archive.infolist():
                if entry.is_dir():
                    continue
                with archive.open(entry) as member:
                    target = self.store(member, entry.file_size)
                if nested and entry.filename.endswith((".tar.gz", ".tgz")):
                    with tarfile.open(target, "r|gz") as tar:
                        for item in tar:
                            if item.isdir():
                                continue
                            if not item.isfile():
                                raise ValueError("unexpected packaged audit member")
                            with tar.extractfile(item) as member:
                                self.store(member, item.size)


def at_or_before(value, cutoff):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) <= cutoff


def audit(api, evidence, current_run, cutoff):
    # Freeze run metadata before scanning any output. Never refresh or wait for
    # an in-progress run. All attempts of every eligible completed run count.
    runs = {run["id"]: {key: run[key] for key in ("status", "updated_at", "run_attempt")}
            for run in api.rows("/actions/runs", "workflow_runs")}
    completed = {rid: run for rid, run in runs.items()
                 if str(rid) != str(current_run) and run["status"] == "completed"
                 and at_or_before(run["updated_at"], cutoff)}
    artifacts = [{key: artifact[key] for key in ("id", "expired", "created_at", "workflow_run")}
                 for artifact in api.rows("/actions/artifacts", "artifacts")]
    for name in ("issues", "issues/comments", "pulls/comments", "comments", "releases"):
        endpoint = "/" + name + ("?state=all" if name == "issues" else "")
        for page in api.pages(endpoint):
            evidence.store(io.BytesIO(json.dumps(page).encode()))

    scanned = empty = kept = 0
    for rid, run in completed.items():
        attempts = run["run_attempt"]
        if not isinstance(attempts, int) or attempts < 1:
            raise ValueError("invalid audit attempt count")
        for attempt in range(1, attempts + 1):
            endpoint = f"/actions/runs/{rid}/attempts/{attempt}"
            with tempfile.TemporaryFile() as output:
                try:
                    api.download(endpoint + "/logs", output)
                except subprocess.CalledProcessError:
                    jobs = api.rows(endpoint + "/jobs", "jobs")
                    if any(job.get("steps") for job in jobs):
                        raise ValueError("completed attempt has steps but logs are unavailable; audit incomplete") from None
                    empty += 1
                    continue
                output.seek(0)
                evidence.unpack(output)
                scanned += 1
    for artifact in artifacts:
        if artifact["expired"] or not at_or_before(artifact["created_at"], cutoff):
            continue
        rid = artifact["workflow_run"]["id"]
        if str(rid) == str(current_run):
            continue
        if rid not in runs:
            raise ValueError("artifact owner missing from run snapshot; audit incomplete")
        if rid not in completed:
            continue
        with tempfile.TemporaryFile() as output:
            api.download(f"/actions/artifacts/{artifact['id']}/zip", output)
            output.seek(0)
            evidence.unpack(output, nested=True)
        kept += 1
    return {"completed_runs": len(completed), "run_archives": scanned,
            "attempts_without_steps": empty, "retained_artifacts": kept,
            "excluded_runs": len(runs) - len(completed)}


def main():
    cutoff = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory(prefix="offload-audit-") as root:
        evidence = Evidence(root)
        counts = audit(GhApi(os.environ["GITHUB_REPOSITORY"]), evidence,
                       os.environ["GITHUB_RUN_ID"], cutoff)
        print("Fully paginated completed-output snapshot:", json.dumps(counts), flush=True)
        subprocess.run([Path.home() / "go/bin/gitleaks", "dir", "--redact", "--no-banner", root], check=True)


if __name__ == "__main__":
    main()
