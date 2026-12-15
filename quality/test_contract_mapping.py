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
