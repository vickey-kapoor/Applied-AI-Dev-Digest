import unittest
from unittest.mock import patch

import enforce
import report
from routine import costs


class EnforcementTests(unittest.TestCase):
    def setUp(self):
        self.contract = dict(kind="docs", path="quality/contracts/help.json")
        self.record = dict(policy=enforce.POLICY["version"], gates={f"G0{i}": "PASS" for i in range(1, 9)},
                           failed=[], counts=[{}, {"passed": 10}], coverage=[90, 90],
                           metrics={"ranker": [6, 6]}, digests={"base.json": "a", "candidate.json": "b"},
                           pr=7, head="a"*40, base="b"*40, candidate="c"*40, run=1, attempt=2)
        self.report = dict(decision="PASS", scope={"owner_review": False}, changed_harness=[],
                           history=dict(status="PASS", escalate=False), contract=self.contract)
        self.run = dict(event="pull_request", conclusion="success")
        self.rules = [dict(type="required_status_checks", parameters=dict(
            strict_required_status_checks_policy=True, required_status_checks=[
                dict(context=c, integration_id=15368) for c in enforce.REQUIRED]))]

    def test_routine_scope(self):
        diff = "diff --git a/{0} b/{0}\n@@ -1 +1 @@\n+changed = True\n".format
        files = enforce.POLICY["cost"]
        for path in ["src/a.py", "docs/guide.md", ".github/workflows/ci.yml", "main.py", "data/digests.json"]:
            self.assertEqual(costs(diff(path), files), [], path)
        for path in ["quality/enforce.py", ".github/workflows/recheck-quality.yml", "src/openai_call.py"]:
            self.assertTrue(costs(diff("docs/guide.md") + diff(path), files), path)

    def test_missing_evidence(self):
        enforce.validate(self.report, self.record, self.run)
        for change in [dict(gates={}), dict(metrics={}), dict(digests={}), dict(failed=["case"]),
                       dict(counts=[]), dict(policy=0)]:
            with self.assertRaises(ValueError):
                enforce.validate(self.report, dict(self.record, **change), self.run)
        for i in range(1, 9):
            gates = dict(self.record["gates"], **{f"G0{i}": "BLOCKED"})
            with self.assertRaises(ValueError):
                enforce.validate(self.report, dict(self.record, gates=gates), self.run)
        for change in [dict(scope=dict(owner_review=True)), dict(history=dict(status="BLOCKED")),
                       dict(decision="FAIL")]:
            with self.assertRaises(ValueError):
                enforce.validate(dict(self.report, **change), self.record, self.run)

    @patch("enforce.send", return_value={"data": {"enablePullRequestAutoMerge": {"pullRequest": {"id": "pr"}}}})
    @patch("enforce.api")
    @patch("enforce.merge_rules", new=lambda *args: [])
    @patch("enforce.inspect_tree")
    @patch("enforce.current")
    def test_merge_guards(self, current, tree, api, send):
        def run(mode, rules):
            send.reset_mock()
            api.side_effect = [dict(run_attempt=2, conclusion="success"), rules]
            enforce.enforce(self.report, self.record, self.run, "org/repo", mode)

        run("check", self.rules)
        self.assertEqual(send.call_count, 2)
        with self.assertRaises(ValueError):
            run("merge", [])
        self.assertEqual(send.call_count, 2)
        current.side_effect = [None, ValueError("stale")]
        with self.assertRaises(ValueError):
            run("merge", self.rules)
        self.assertEqual(send.call_count, 2)
        current.side_effect = None
        current.return_value = {"node_id": "pr"}
        run("merge", self.rules)
        pending, request, success = send.call_args_list
        self.assertEqual(pending.args[1]["state"], "pending")
        self.assertEqual(request.args[0], "graphql")
        self.assertIn("enablePullRequestAutoMerge", request.args[1]["query"])
        self.assertEqual(request.args[1]["variables"]["head"], self.record["head"])
        self.assertEqual(success.args[1]["state"], "success")
        self.rules[0]["parameters"]["strict_required_status_checks_policy"] = False
        self.assertFalse(enforce.strict(self.rules))

    @patch("report.api")
    def test_approval(self, api):
        pr = dict(state="open", head=dict(sha="h"), base=dict(sha="b", repo=dict(owner=dict(login="owner"))),
                  user=dict(login="author"))
        approval = dict(commit_id="h", state="APPROVED", user=dict(login="owner", type="User"), html_url="url")
        for item, expected in [(approval, "PASS"), (dict(approval, commit_id="old"), "BLOCKED"),
                               (dict(approval, state="COMMENTED"), "BLOCKED"),
                               (dict(approval, user=dict(login="author", type="User")), "BLOCKED")]:
            api.side_effect = [pr, [item], []]
            self.assertEqual(report.review(7, "h", "b")[0], expected)
