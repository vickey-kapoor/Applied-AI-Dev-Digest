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
        scope = plan(["src/grounding.py", "src/openai_call.py"])
        self.assertTrue(scope["owner_review"])
        self.assertIn("85-paraphrase", [r["id"] for r in scope["prior_failures"]])
        self.assertTrue(plan(["quality/owner_files.json"])["owner_review"])
        self.assertFalse(plan(["quality/policy.json"])["owner_review"])

    def test_precision_regression(self):
        old = {s: dict(dataset=s, total_items=10, **dict.fromkeys(POLICY["metrics"], .9))
               for s in POLICY["required_suites"]}
        old["adversarial"] = dict(grounding_cases_total=12, grounding_cases_passed=12,
                                  ranker_cases_total=6, ranker_cases_passed=6,
                                  false_positive_merges=0, starvation_failures=0)
        new = dict(old, holdout=dict(old["holdout"], candidate_gate_precision=.8))
        self.assertEqual(evaluate(old, new)["holdout.candidate_gate_precision"][2], "FAIL")


class FeedbackTests(unittest.TestCase):
    def test_repetition_and_missing_evidence(self):
        from history import feedback, fingerprint
        record = dict(pr=85, head="first", failed=[fingerprint("case")], gates={"G03": "FAIL"})
        rows = {"one": record, "retry": record}
        result = feedback(rows, {"case": "passed"}, 85, 3)
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["failed_heads"], 1)
        for cases in ({}, {"case": "failure"}, {"case": "skipped"}):
            self.assertEqual(feedback(rows, cases, 86, 3)["status"], "BLOCKED")
        rows.update(two=dict(record, head="second"), three=dict(record, head="third"))
        self.assertTrue(feedback(rows, {"case": "passed"}, 85, 3)["escalate"])
        self.assertFalse(feedback(rows, {"case": "passed"}, 86, 3)["escalate"])
        self.assertEqual(feedback(None, {}, 85, 3)["status"], "BLOCKED")

    def test_receipt_drops_free_text(self):
        from history import receipt
        report = dict.fromkeys(["head", "base", "candidate", "tree"], "a" * 40)
        report.update(pr=85, policy=1, gates={f"G0{i}": "PASS" for i in range(1, 9)},
                      counts=[], coverage=[90, 91], hashes={}, inputs={}, metrics={},
                      failed=["example private case"], red_to_green=[], notes="private")
        self.assertNotIn("private", str(receipt(report)))
        report["head"] = "bad revision"
        with self.assertRaises(ValueError):
            receipt(report)

    def test_historical_witnesses(self):
        import json
        from plan import ROOT
        from measure import digest
        rows = json.loads((ROOT / "history-85.json").read_text())
        states = {r["sha"]: r["cases"] for r in rows}
        for row in rows:
            self.assertEqual(row["test_sha256"], digest(ROOT / "replay.py"))
        for lesson in LESSONS:
            if lesson["pr"] == 85:
                key = "test_memory::" + lesson["test"]
                self.assertEqual(states[lesson["failed"]][key], "failure")
                self.assertEqual(states[lesson["corrected"]][key], "passed")
