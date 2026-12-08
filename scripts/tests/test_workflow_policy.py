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
