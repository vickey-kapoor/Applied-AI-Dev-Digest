import unittest
from unittest.mock import patch

import history
import report


class RolloutTests(unittest.TestCase):
    @patch("report.api")
    def test_effective_reviews(self, api):
        pr = dict(state="open", head=dict(sha="h"), base=dict(sha="b"))
        bot = dict(login="chatgpt-codex-connector[bot]", type="Bot")
        old = dict(user=bot, commit_id="old", state="CHANGES_REQUESTED")
        approval = dict(user=bot, commit_id="h", state="APPROVED", html_url="url")
        for previous, expected in [(old, "PASS"), (dict(old, user=dict(login="other")), "BLOCKED")]:
            api.side_effect = [pr, [previous, approval], []]
            self.assertEqual(report.review(7, "h", "b")[0], expected)

    def test_third_failure(self):
        rows = {h: dict(head=h, gates={"G03":"FAIL"}, failed=[], pr=8) for h in "ab"}
        for head, stop in [("b", False), ("c", True)]:
            self.assertEqual(history.feedback(rows, {}, 8, 3, head, {"G03":"FAIL"})["escalate"], stop)

    def test_partial_rerun(self):
        jobs = [dict(name=f"measure ({side})", run_attempt=i, conclusion="success")
                for i, side in enumerate(["base", "candidate"], 1)]
        self.assertEqual(report.producers(jobs, 3), {"base":1, "candidate":2})
        jobs[0]["conclusion"] = "failure"
        with self.assertRaises(ValueError):
            report.producers(jobs, 3)

    @patch("report.api")
    def test_dismissal_does_not_restore_an_older_approval(self, api):
        owner = dict(login="owner", type="User")
        pr = dict(state="open", head=dict(sha="h"), base=dict(sha="b", repo=dict(owner=owner)),
                  user=dict(login="author"))
        approval = dict(user=owner, commit_id="h", state="APPROVED", html_url="url")
        dismissed = dict(approval, state="DISMISSED")
        for items, expected in [([approval, dismissed], "BLOCKED"),
                                ([dismissed, approval], "PASS"),
                                ([approval, dict(approval, commit_id="other")], "BLOCKED")]:
            api.side_effect = [pr, items, []]
            self.assertEqual(report.review(7, "h", "b")[0], expected)
