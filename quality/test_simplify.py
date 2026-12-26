import json
import os
import unittest
from unittest.mock import patch

import enforce
import report
import reviews
from history import feedback, fingerprint
from routine import routine


class SimplifyTests(unittest.TestCase):
    def setUp(self):
        self.head = "a" * 40
        self.owner = dict(type="User", login="owner", id=4)
        self.pr = dict(number=7, state="open", draft=False, user=self.owner,
                       head=dict(sha=self.head), base=dict(sha="b", ref="main", repo=dict(owner=self.owner)))
        bot = dict(login=reviews.BOT, type="Bot", id=199175422)
        state = dict(commit_sha=self.head, status="completed", has_unresolved_findings=False,
                     has_any_findings=False)
        self.summary = dict(id=1, updated_at="now", user=bot, html_url="review",
                            body=reviews.SUMMARY + "\n<!-- codex-review-state:v1 " +
                            json.dumps(dict(code_review=state)) + " -->")
        self.approve = dict(id=2, updated_at="now", user=self.owner, html_url="owner",
                            body="/approve " + self.head)

    def check(self, messages, decisions=()):
        with patch("report.api", side_effect=[self.pr, decisions, messages]), patch(
                "reviews.threads_clear", return_value=True):
            return report.review(7, self.head, "b", codex=True)[0]

    def test_routine_without_contract(self):
        for path in ["docs/readme.md", "README.md", "tests/test_new.py"]:
            self.assertTrue(routine([path], None))
        for path in ["tests/test_quality_memory.py", "tests/conftest.py", "quality/policy.json",
                     "quality/contracts/bad.json", "src/telegram_sender.py", ".github/workflows/ci.yml"]:
            self.assertFalse(routine(["README.md", path], None, protected=enforce.POLICY["protected"]))
        self.assertFalse(routine(["tests/test_new.py"], None, deleted=["tests/test_new.py"]))

    def test_codex_summary(self):
        self.assertEqual(self.check([self.summary]), "PASS")
        for item in [dict(self.summary, user=dict(self.summary["user"], id=77)),
                     dict(self.summary, body="Looks good"),
                     dict(self.summary, body=self.summary["body"].replace(self.head, "old")),
                     dict(self.summary, body=self.summary["body"].replace("completed", "running"))]:
            self.assertEqual(self.check([item]), "BLOCKED")
        self.assertEqual(self.check([self.summary], decisions=[
            dict(state="CHANGES_REQUESTED", user=self.owner)]), "BLOCKED")

    def test_single_owner_decision(self):
        # Only GitHub controls owner consent. A comment cannot grant or revoke review.
        for command in (self.approve, dict(self.approve, body="/revoke " + self.head)):
            self.assertEqual(self.check([command]), "BLOCKED")
            self.assertEqual(self.check([self.summary, command]), "PASS")

    @patch.dict(os.environ, GITHUB_REPOSITORY="org/repo")
    @patch("reviews.subprocess.check_output")
    def test_priorities(self, fetch):
        for resolved, priority, expected in [(False, "P1", False), (True, "P1", True),
                                             (False, "P2", True), (False, "unknown", False)]:
            thread = dict(isResolved=resolved, comments=dict(nodes=[
                dict(body=f"**<sub><sub>![{priority} Badge]")]))
            threads = dict(pageInfo=dict(hasNextPage=False), nodes=[thread])
            fetch.return_value = json.dumps(dict(data=dict(repository=dict(pullRequest=dict(reviewThreads=threads)))))
            self.assertEqual(reviews.threads_clear(7, False), expected)
            threads["pageInfo"]["hasNextPage"] = True
            fetch.return_value = json.dumps(dict(data=dict(repository=dict(pullRequest=dict(reviewThreads=threads)))))
            self.assertFalse(reviews.threads_clear(7, False))

    def test_retry_limit(self):
        rows = {k: dict(pr=7, head=k, gates={"G03": "FAIL"}, failed=[fingerprint("case")]) for k in "abc"}
        self.assertTrue(feedback(rows, {}, 7, 3, "c", {"G03": "FAIL"})["escalate"])
        self.assertEqual(feedback(rows, {}, 7, 3, "d", {"G03": "PASS"})["status"], "BLOCKED")
        result = feedback(rows, {"case": "passed"}, 7, 3, "d", {"G03": "PASS"})
        self.assertFalse(result["escalate"])
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["failed_heads"], 3)

    @patch("enforce.send")
    def test_native_enrollment(self, send):
        enforce.enroll({"auto_merge": {"enabled": True}}, self.head)
        send.assert_not_called()
        send.return_value = {"data": {"enablePullRequestAutoMerge": {"pullRequest": {"id": "wrong"}}}}
        with self.assertRaises(ValueError):
            enforce.enroll({"node_id": "pr"}, self.head)
        send.assert_called_once()

    def test_five_gates(self):
        gates = {f"G0{i}": "PASS" for i in range(1, 9)}
        self.assertEqual(len(dict(report.headline(gates))), 5)
        for gate in gates:
            self.assertIn("FAIL", dict(report.headline(dict(gates, **{gate: "FAIL"}))).values())

    @patch("enforce.send")
    @patch("enforce.api", return_value=dict(run_attempt=1, conclusion="success"))
    @patch("enforce.current")
    @patch("enforce.inspect_tree", return_value=True)
    def test_protected_status_never_auto_merges(self, inspect_tree, current, api, send):
        record = dict(pr=7, head=self.head, base="b", run=1, attempt=1, policy=enforce.POLICY["version"],
                      gates={f"G0{i}": "PASS" for i in range(1, 9)}, failed=[], counts=[{}, {"passed": 1}],
                      coverage=[90, 90], metrics={"ranker": [6, 6]}, digests={"base.json": "a", "candidate.json": "b"})
        evidence = dict(decision="PASS", scope=dict(owner_review=True), contract={}, changed_harness=["quality"],
                        history=dict(status="PASS", escalate=False))
        run = dict(event="pull_request", conclusion="success")
        current.return_value = {"auto_merge": None}
        with self.assertRaisesRegex(ValueError, "current owner authorization"):
            enforce.enforce(evidence, record, run, "org/repo", "merge")
        self.assertEqual([c.args[1]["state"] for c in send.call_args_list], ["pending", "failure"])
        send.reset_mock()
        current.reset_mock()
        # The pinned calendar correction stays manual even with owner approval.
        record["pr"] = 142
        with patch("enforce.owner_approved", return_value=True):
            enforce.enforce(evidence, record, run, "org/repo", "merge")
        current.assert_called_once_with(record, "org/repo")
        self.assertEqual([c.args[1]["state"] for c in send.call_args_list], ["pending", "success"])
        current.return_value = {"auto_merge": {"enabled": True}}
        with self.assertRaises(ValueError):
            enforce.enforce(evidence, record, run, "org/repo", "merge")
        evidence["scope"]["owner_review"] = False
        with self.assertRaises(ValueError):
            enforce.enforce(evidence, record, run, "org/repo", "merge")
        self.assertEqual(send.call_args.args[1]["state"], "failure")

    @patch("compare.git")
    def test_optional_contract(self, git):
        from compare import contract_for
        git.return_value = ""
        self.assertIsNone(contract_for("base", "head"))
        git.side_effect = ["quality/contracts/a.json", "{}", "a.json\nb.json"]
        for _ in range(2):
            with self.assertRaises(ValueError):
                contract_for("base", "head")

    @patch.dict(os.environ, GITHUB_REPOSITORY="org/repo")
    @patch("reviews.subprocess.check_output")
    def test_resolved_summary(self, fetch):
        thread = dict(isResolved=True, comments=dict(nodes=[dict(body="P1")]))
        for nodes, expected in [([], False), ([thread], True), ([dict(thread, isResolved=False)], False)]:
            threads = dict(pageInfo=dict(hasNextPage=False), nodes=nodes)
            fetch.return_value = json.dumps(dict(data=dict(repository=dict(pullRequest=dict(reviewThreads=threads)))))
            self.assertEqual(reviews.threads_clear(7, True), expected)
