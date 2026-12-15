import unittest
from compare import evaluate, replay
from plan import LESSONS, POLICY, plan


class PolicyTests(unittest.TestCase):
    def test_incomplete_runs_never_prove_a_fix(self):
        new = {"a::case": "passed"}
        for old in ({}, {"a::case": "error"}, {"a::case": "skipped"}):
            self.assertEqual(replay(old, new, "case"), "BLOCKED")
        self.assertEqual(replay({"a::case": "failure"}, new, "case"), "RED_TO_GREEN")
        self.assertEqual(replay(new, {}, "case"), "BLOCKED")
        self.assertEqual(replay(new, {"a::case": "skipped"}, "case"), "FAIL")

    def test_parameter_deletion(self):
        old = {"a::case[1]": "passed", "a::case[2]": "failure"}
        self.assertEqual(replay(old, {"a::case[1]": "passed"}, "case"), "BLOCKED")

    def test_registry(self):
        self.assertEqual(len(LESSONS), len({r["id"] for r in LESSONS}))
        for row in LESSONS:
            self.assertIn(row["area"], POLICY["areas"])
            self.assertRegex(row["failed"], "^[a-f0-9]{40}$")
            self.assertTrue(row["test"].startswith("test_"))

    def test_scope(self):
        scope = plan(["src/grounding.py", "src/telegram_sender.py"])
        self.assertTrue(scope["owner_review"])
        self.assertIn("85-paraphrase", [r["id"] for r in scope["prior_failures"]])
        self.assertTrue(plan(["quality/policy.json"])["owner_review"])

    def test_precision_regression(self):
        old = {s: dict(dataset=s, total_items=10, **dict.fromkeys(POLICY["metrics"], .9))
               for s in POLICY["required_suites"]}
        old["adversarial"] = dict(grounding_cases_total=12, grounding_cases_passed=12,
                                  ranker_cases_total=6, ranker_cases_passed=6,
                                  false_positive_merges=0, starvation_failures=0)
        new = dict(old, holdout=dict(old["holdout"], candidate_gate_precision=.8))
        self.assertEqual(evaluate(old, new)["holdout.candidate_gate_precision"][2], "FAIL")
