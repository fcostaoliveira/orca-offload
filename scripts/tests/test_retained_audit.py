"""Tiny fully paginated fixtures; no GitHub credentials or network calls."""
from datetime import datetime, timezone
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit
import zipfile

import tarfile

from scripts.audit_retained import ApiError, BACKOFF, Evidence, GhApi, audit, collect

OLD = "2026-01-01T00:00:00Z"
FUTURE = "2026-01-03T00:00:00Z"
CUTOFF = datetime(2026, 1, 2, tzinfo=timezone.utc)


class FixtureApi(GhApi):
    def __init__(self):
        super().__init__("fixture/repository", page_size=2)
        self.slept = []
        self.sleep = self.slept.append
        self.transient = {}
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
            raise ApiError(1, endpoint, 404, "fixture unavailable logs")
        if self.transient.get(endpoint):
            http = self.transient[endpoint].pop(0)
            target.write(b"partial response that must be discarded")
            raise ApiError(1, endpoint, http, "fixture transient failure")
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr("harmless.txt", "fixture output")


class RetainedAudit(unittest.TestCase):
    def test_all_pages_attempts_and_completed_artifacts_are_scanned(self):
        api = FixtureApi()
        with tempfile.TemporaryDirectory() as root:
            result = audit(api, Evidence(root), current_run=90, cutoff=CUTOFF)
            self.assertEqual(result, {"completed_runs": 2, "run_archives": 5,
                                      "attempts_without_steps": 0, "expired_logs": 0,
                                      "retained_artifacts": 2,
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

    def test_logs_published_late_are_retried_and_still_scanned(self):
        api = FixtureApi()
        logs = "/actions/runs/60/attempts/2/logs"
        api.transient[logs] = [404, 404, 502]
        api.transient["/actions/artifacts/3/zip"] = [503]
        api.data["/actions/runs/60/attempts/2/jobs"] = [{"steps": [{"name": "fixture"}]}]
        with tempfile.TemporaryDirectory() as root:
            result = audit(api, Evidence(root), 90, CUTOFF)
        # Nothing is skipped: the same archives are scanned as without the outage.
        self.assertEqual((result["run_archives"], result["attempts_without_steps"],
                          result["retained_artifacts"]), (5, 0, 2))
        self.assertEqual(api.downloads.count(logs), 4)
        self.assertEqual(api.slept, [BACKOFF[0], BACKOFF[1], BACKOFF[0]])

    def test_logs_that_never_appear_still_fail_after_the_bounded_wait(self):
        api = FixtureApi()
        endpoint = "/actions/runs/60/attempts/1"
        api.failed_logs.add(endpoint + "/logs")
        api.data[endpoint + "/jobs"] = [{"steps": [{"name": "fixture"}]}]
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(ValueError, "60/1 has steps but logs are unavailable"):
                audit(api, Evidence(root), 90, CUTOFF)
        self.assertEqual(api.slept, list(BACKOFF))

    def test_attempts_without_steps_never_wait(self):
        api = FixtureApi()
        endpoint = "/actions/runs/60/attempts/1"
        api.failed_logs.add(endpoint + "/logs")
        api.data[endpoint + "/jobs"] = [{"steps": []}]
        with tempfile.TemporaryDirectory() as root:
            audit(api, Evidence(root), 90, CUTOFF)
        self.assertEqual(api.slept, [])

    def expired_fixture(self, http, updated_at):
        api = FixtureApi()
        endpoint = "/actions/runs/60/attempts/1"
        api.data["/actions/runs"][3]["updated_at"] = updated_at
        api.transient[endpoint + "/logs"] = [http] * 20
        api.data[endpoint + "/jobs"] = [{"steps": [{"name": "fixture"}]}]
        return api

    def test_logs_deleted_after_retention_are_counted_not_failed(self):
        for http in (410, 404):
            with self.subTest(http=http), tempfile.TemporaryDirectory() as root:
                api = self.expired_fixture(http, "2025-09-01T00:00:00Z")
                result = audit(api, Evidence(root), 90, CUTOFF)
                self.assertEqual((result["expired_logs"], result["run_archives"],
                                  result["attempts_without_steps"]), (1, 4, 0))
                # Nothing is still being published for an old run: no waiting.
                self.assertEqual(api.slept, [])

    def test_gone_logs_inside_the_retention_window_still_fail(self):
        for http, updated_at in ((410, OLD), (404, OLD), (410, "2025-10-05T00:00:00Z")):
            with self.subTest(http=http, updated_at=updated_at), tempfile.TemporaryDirectory() as root:
                api = self.expired_fixture(http, updated_at)
                with self.assertRaisesRegex(ValueError, r"60/1 has steps .*HTTP %d.*audit incomplete" % http):
                    audit(api, Evidence(root), 90, CUTOFF)

    def test_old_logs_that_fail_for_another_reason_still_fail(self):
        api = self.expired_fixture(403, "2025-09-01T00:00:00Z")
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(ValueError, "HTTP 403.*audit incomplete"):
                audit(api, Evidence(root), 90, CUTOFF)

    def test_retention_window_is_configurable(self):
        api = self.expired_fixture(410, OLD)
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(audit(api, Evidence(root), 90, CUTOFF, retention_days=1)["expired_logs"], 1)

    def test_local_release_files_are_expanded_like_artifacts(self):
        with tempfile.TemporaryDirectory() as root:
            assets = Path(root) / "release"
            evidence = Path(root) / "evidence"
            assets.mkdir()
            evidence.mkdir()
            (assets / "install.sh").write_text("outer fixture text\n")
            (assets / "payload").write_text("packaged fixture text\n")
            with tarfile.open(assets / "helper.tar.gz", "w:gz") as tar:
                tar.add(assets / "payload", arcname="payload")
            (assets / "payload").unlink()
            self.assertEqual(collect(assets, Evidence(evidence)), 2)
            content = b"\n".join(p.read_bytes() for p in evidence.iterdir())
            self.assertIn(b"outer fixture text", content)
            self.assertIn(b"packaged fixture text", content)
            (assets / "link").symlink_to("install.sh")
            with self.assertRaisesRegex(ValueError, "unexpected audit input"):
                collect(assets, Evidence(evidence))
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(ValueError, "no files to audit"):
                collect(root, Evidence(root))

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
