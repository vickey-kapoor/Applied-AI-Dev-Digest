import unittest
from compare import replay


class ContractTests(unittest.TestCase):
    def test_policy_evidence(self):
        case = "governance.test_enforce.EnforcementTests::test_merge_guards"
        passed = {case: "passed"}
        self.assertEqual(replay({}, passed, "test_merge_guards", governance=True), "PASS")
        self.assertEqual(replay({}, passed, "test_merge_guards"), "BLOCKED")
        self.assertEqual(replay(passed, {}, "test_merge_guards", governance=True), "BLOCKED")
        self.assertEqual(replay({}, {case: "skipped"}, "test_merge_guards", governance=True), "FAIL")
        self.assertEqual(replay({}, {"tests.demo::example": "passed"}, "example", governance=True), "BLOCKED")

    def test_cross_suite_outcomes(self):
        app = "tests.integration::case"
        unit = "governance.unit::case"
        before = {app: "failure"}
        after = {app: "passed", unit: "passed"}
        self.assertEqual(replay(before, after, "case", governance=True), "RED_TO_GREEN")
        self.assertEqual(replay(before, after, "case"), "BLOCKED")
        for key in after:
            self.assertEqual(replay(after, {key: "passed"}, "case", governance=True), "BLOCKED")
            for state in ("failure", "skipped", "error"):
                self.assertEqual(replay(before, {**after, key: state}, "case", governance=True), "FAIL")
