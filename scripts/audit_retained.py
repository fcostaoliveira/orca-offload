#!/usr/bin/env python3
"""Read-only, fully paginated historical audit; exhausted budgets fail the job.

No running/current run is awaited or scanned. API lists are not transactional:
the cutoff excludes records completed/created after the snapshot began. Missing
output from a completed attempt with steps is an error, never a successful skip,
with one counted exception: GitHub deletes logs after the retention period, and
those were already scanned by the pushes that followed the run.

`--directory DIR` scans local files (the release assets) with the same expansion
and scanner, before anything is published.
"""
import argparse
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
from threading import Timer
import time
import zipfile

CHUNK = 64 * 1024
MAX_RESPONSE = 256 * 1024 * 1024
MAX_DOWNLOADED = 4 * 1024 * 1024 * 1024
MAX_MEMBER = 128 * 1024 * 1024
MAX_EXPANDED = 4 * 1024 * 1024 * 1024
# Seconds slept before each further attempt. GitHub publishes a run's log
# archive shortly after the run completes and answers 404 until then; storage
# redirects also fail transiently. Retrying never changes what must be scanned.
BACKOFF = (2, 5, 10, 20, 40)
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
# GitHub's default (and, for public repositories, maximum) log retention. A
# repository configured for less sets AUDIT_LOG_RETENTION_DAYS to match.
LOG_RETENTION_DAYS = 90
# How GitHub answers for a log archive it has deleted.
EXPIRED_STATUS = {404, 410}


class ApiError(subprocess.CalledProcessError):
    """A failed gh request with the HTTP status gh reported, when it reported one."""

    def __init__(self, status, endpoint, http, detail):
        super().__init__(status, "gh api " + endpoint)
        self.http = http
        self.detail = detail

    def __str__(self):
        return f"{self.cmd} failed (HTTP {self.http or 'unknown'}): {self.detail}"


class GhApi:
    def __init__(self, repository, *, page_size=100, max_pages=1000, max_requests=10000,
                 backoff=BACKOFF, sleep=time.sleep):
        self.backoff = backoff
        self.sleep = sleep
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
        with tempfile.TemporaryFile() as errors, subprocess.Popen(
                ["gh", "api", "repos/" + self.repository + endpoint],
                stdout=subprocess.PIPE, stderr=errors) as process:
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
                    errors.seek(0)
                    detail = errors.read(4096).decode(errors="replace").strip()
                    found = re.search(r"\(HTTP (\d{3})\)", detail)
                    raise ApiError(status, endpoint, int(found[1]) if found else None, detail)
            finally:
                timer.cancel()
                if process.poll() is None:
                    process.kill()

    def fetch(self, endpoint, target, *, retry_missing=False):
        """download() with bounded retries. The last failure always propagates:
        an endpoint that stays unavailable is still an incomplete audit. Every
        attempt is charged to the request and byte budgets."""
        for delay in (*self.backoff, None):
            target.seek(0)
            target.truncate()
            try:
                return self.download(endpoint, target)
            except (TimeoutError, subprocess.CalledProcessError) as error:
                http = getattr(error, "http", None)
                transient = (isinstance(error, TimeoutError) or http is None or http in RETRY_STATUS
                             or (retry_missing and http == 404))
                if delay is None or not transient:
                    raise
                print(f"audit: retrying {endpoint} in {delay}s after {error}", flush=True)
                self.sleep(delay)

    def json(self, endpoint):
        # Memory is bounded by the response budget, independently of pagination.
        with tempfile.TemporaryFile() as output:
            self.fetch(endpoint, output)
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
                    self.unpack_tar(target)

    def unpack_tar(self, path):
        with tarfile.open(path, "r|gz") as tar:
            for item in tar:
                if item.isdir():
                    continue
                if not item.isfile():
                    raise ValueError("unexpected packaged audit member")
                with tar.extractfile(item) as member:
                    self.store(member, item.size)


def at_or_before(value, cutoff):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) <= cutoff


def audit(api, evidence, current_run, cutoff, retention_days=LOG_RETENTION_DAYS):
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

    retained = cutoff - timedelta(days=retention_days)
    scanned = empty = expired = kept = 0
    for rid, run in completed.items():
        attempts = run["run_attempt"]
        if not isinstance(attempts, int) or attempts < 1:
            raise ValueError("invalid audit attempt count")
        for attempt in range(1, attempts + 1):
            endpoint = f"/actions/runs/{rid}/attempts/{attempt}"
            with tempfile.TemporaryFile() as output:
                try:
                    api.fetch(endpoint + "/logs", output)
                except (TimeoutError, subprocess.CalledProcessError) as error:
                    # An attempt whose jobs never ran a step has no archive: do
                    # not wait for one.
                    if not any(job.get("steps") for job in api.rows(endpoint + "/jobs", "jobs")):
                        empty += 1
                        continue
                    if at_or_before(run["updated_at"], retained):
                        # Past retention nothing is still being published, so
                        # there is nothing to wait for. Only GitHub's "deleted"
                        # answers count; any other failure stays an error.
                        if getattr(error, "http", None) in EXPIRED_STATUS:
                            expired += 1
                            continue
                    else:
                        # Inside the window the archive must appear.
                        try:
                            api.fetch(endpoint + "/logs", output, retry_missing=True)
                            error = None
                        except (TimeoutError, subprocess.CalledProcessError) as last:
                            error = last
                    if error:
                        raise ValueError(
                            f"completed attempt {rid}/{attempt} has steps but logs are unavailable "
                            f"({error}); audit incomplete") from None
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
            api.fetch(f"/actions/artifacts/{artifact['id']}/zip", output)
            output.seek(0)
            evidence.unpack(output, nested=True)
        kept += 1
    return {"completed_runs": len(completed), "run_archives": scanned,
            "attempts_without_steps": empty, "expired_logs": expired,
            "retained_artifacts": kept,
            "excluded_runs": len(runs) - len(completed)}


def scan(root):
    subprocess.run([Path.home() / "go/bin/gitleaks", "dir", "--redact", "--no-banner", root], check=True)


def collect(directory, evidence):
    """Store every file of a local directory, expanding packaged archives and
    binaries exactly as downloaded artifacts are expanded."""
    files = sorted(path for path in Path(directory).rglob("*") if not path.is_dir())
    if not files:
        raise ValueError("no files to audit; audit incomplete")
    for path in files:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"unexpected audit input: {path.name}")
        with path.open("rb") as stream:
            target = evidence.store(stream, path.stat().st_size)
        if path.name.endswith((".tar.gz", ".tgz")):
            evidence.unpack_tar(target)
    return len(files)


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path,
                        help="scan these local files instead of the repository's retained output")
    args = parser.parse_args(arguments)
    cutoff = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory(prefix="offload-audit-") as root:
        evidence = Evidence(root)
        if args.directory:
            count = collect(args.directory, evidence)
            print(f"Scanning {count} local files expanded to {evidence.members} members.", flush=True)
        else:
            counts = audit(GhApi(os.environ["GITHUB_REPOSITORY"]), evidence,
                           os.environ["GITHUB_RUN_ID"], cutoff,
                           int(os.environ.get("AUDIT_LOG_RETENTION_DAYS", LOG_RETENTION_DAYS)))
            print("Fully paginated completed-output snapshot:", json.dumps(counts), flush=True)
        scan(root)


if __name__ == "__main__":
    main()
