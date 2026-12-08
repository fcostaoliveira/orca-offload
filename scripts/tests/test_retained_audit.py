"""Tiny fully paginated fixtures; no GitHub credentials or network calls."""
from datetime import datetime, timezone
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit
import zipfile

from scripts.audit_retained import Evidence, GhApi, audit

OLD = "2026-01-01T00:00:00Z"
FUTURE = "2026-01-03T00:00:00Z"
CUTOFF = datetime(2026, 1, 2, tzinfo=timezone.utc)


class FixtureApi(GhApi):
    def __init__(self):
        super().__init__("fixture/repository", page_size=2)
        self.calls = []
        self.downloads = []
        self.failed_logs = set()
        self.data = {
            "/actions/runs": [
                {"id": 90, "status": "completed", "updated_at": OLD, "run_attempt": 1},
                {"id": 80, "status": "in_progress", "updated_at": OLD, "run_attempt": 1},
                {"id": 70, "status": "completed", "updated_at": FUTURE, "run_attempt": 1},
                {"id": 60, "status": "completed", "updated_at": OLD, "run_attempt": 4},
                {"id": 50, "status": "completed", "updated_at": OLD, "run_attempt": 1},
            ],
            "/actions/artifacts": [
                {"id": index, "expired": expired, "workflow_run": {"id": owner}, "created_at": OLD}
                for index, owner, expired in [(1, 90, False), (2, 80, False), (3, 60, False),
                                              (4, 50, True), (5, 50, False)]
            ],
        }
        for name in ("issues", "issues/comments", "pulls/comments", "comments", "releases"):
            self.data["/" + name] = [{"id": n, "body": f"harmless {name} row {n}"} for n in range(3)]

    def json(self, endpoint):
        self.calls.append(endpoint)
        url = urlsplit(endpoint)
        query = parse_qs(url.query)
        page = int(query["page"][0])
        if url.path == "/issues":
            assert query["state"] == ["all"]
        rows = self.data[url.path]
        selected = rows[(page - 1) * self.page_size:page * self.page_size]
        key = ("workflow_runs" if url.path == "/actions/runs" else
               "artifacts" if url.path == "/actions/artifacts" else
               "jobs" if url.path.endswith("/jobs") else None)
        return {key: selected, "total_count": len(rows)} if key else selected

    def download(self, endpoint, target):
        self.downloads.append(endpoint)
        if endpoint in self.failed_logs:
            raise subprocess.CalledProcessError(1, "fixture unavailable logs")
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr("harmless.txt", "fixture output")


class RetainedAudit(unittest.TestCase):
    def test_all_pages_attempts_and_completed_artifacts_are_scanned(self):
        api = FixtureApi()
        with tempfile.TemporaryDirectory() as root:
            result = audit(api, Evidence(root), current_run=90, cutoff=CUTOFF)
            self.assertEqual(result, {"completed_runs": 2, "run_archives": 5,
                                      "attempts_without_steps": 0, "retained_artifacts": 2,
                                      "excluded_runs": 3})
            expected = [f"/actions/runs/60/attempts/{n}/logs" for n in range(1, 5)]
            expected += ["/actions/runs/50/attempts/1/logs", "/actions/artifacts/3/zip", "/actions/artifacts/5/zip"]
            self.assertEqual(api.downloads, expected)
            # Last pages of every collaboration endpoint were stored, too.
            content = "\n".join(p.read_text() for p in Path(root).iterdir())
            for name in ("issues", "issues/comments", "pulls/comments", "comments", "releases"):
                self.assertIn(f"harmless {name} row 2", content)
        self.assertIn("/actions/runs?per_page=2&page=3", api.calls)
        self.assertIn("/actions/artifacts?per_page=2&page=3", api.calls)
        self.assertFalse(any("/actions/runs/90/" in call or "/actions/runs/80/" in call for call in api.calls))

    def test_pagination_budget_is_an_error_not_successful_sampling(self):
        api = FixtureApi()
        api.max_pages = 1
        with self.assertRaisesRegex(ValueError, "pagination budget exceeded"):
            list(api.rows("/actions/runs", "workflow_runs"))

    def test_truncated_api_list_is_an_error(self):
        api = GhApi("fixture/repository")
        api.json = lambda endpoint: {"workflow_runs": [{"id": 1}], "total_count": 2}
        with self.assertRaisesRegex(ValueError, "before total_count"):
            list(api.rows("/actions/runs", "workflow_runs"))

    def test_missing_logs_check_every_jobs_page(self):
        api = FixtureApi()
        endpoint = "/actions/runs/60/attempts/1"
        api.failed_logs.add(endpoint + "/logs")
        api.data[endpoint + "/jobs"] = [{"steps": []}, {"steps": []}, {"steps": [{"name": "fixture"}]}]
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(ValueError, "logs are unavailable"):
                audit(api, Evidence(root), 90, CUTOFF)
        self.assertIn(endpoint + "/jobs?per_page=2&page=2", api.calls)

    def test_missing_logs_are_allowed_only_for_attempts_without_steps(self):
        api = FixtureApi()
        endpoint = "/actions/runs/60/attempts/1"
        api.failed_logs.add(endpoint + "/logs")
        api.data[endpoint + "/jobs"] = [{"steps": []}]
        with tempfile.TemporaryDirectory() as root:
            result = audit(api, Evidence(root), 90, CUTOFF)
        self.assertEqual(result["attempts_without_steps"], 1)
        self.assertEqual(result["run_archives"], 4)

    def test_small_expanded_budget_fails_visibly(self):
        with tempfile.TemporaryDirectory() as root:
            evidence = Evidence(root, max_member=4, max_expanded=5)
            evidence.store(io.BytesIO(b"abc"), 3)
            with self.assertRaisesRegex(ValueError, "expanded byte budget exceeded"):
                evidence.store(io.BytesIO(b"def"), 3)

    def test_actual_size_is_checked_without_constructing_an_archive(self):
        for declared in (2, 4):
            with self.subTest(declared=declared), tempfile.TemporaryDirectory() as root:
                with self.assertRaisesRegex(ValueError, "declared/actual size mismatch"):
                    Evidence(root, max_member=8).store(io.BytesIO(b"abc"), declared)
