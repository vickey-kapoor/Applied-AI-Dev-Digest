"""Late labels and reviews reuse evidence without weakening any gate."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import recheck

HEAD = "a" * 40


class Recheck(unittest.TestCase):
    def setUp(self):
        self.pr = dict(state="open", draft=False, base=dict(ref="main"),
                       head=dict(sha=HEAD, repo=dict(full_name="org/repo")))
        self.states = [dict(context=recheck.CONTEXT, state="failure")]
        self.runs = [dict(id=5, status="completed", conclusion="success", pull_requests=[dict(number=7)])]
        gates = {f"G0{i} x": "PASS" for i in range(1, 9) if i != 7}
        self.report = dict(contract=None, decision="PASS", gates={**gates, recheck.REVIEW: "PASS"})
        self.record = dict(gates={f"G0{i}": "PASS" for i in range(1, 9)})
        self.protected, self.approved = True, True
        self.live = None

    def api(self, path):
        if path == "":
            return dict(allow_auto_merge=True)
        if path == "/pulls/7":
            return self.pr
        if "/statuses" in path:
            return self.states
        self.assertIn(f"head_sha={HEAD}&", path)
        return dict(workflow_runs=self.runs)

    def go(self):
        with patch("recheck.api", side_effect=self.api), patch(
                "recheck.load", return_value=(self.report, self.record)), patch(
                "recheck.inspect_tree", return_value=self.protected), patch(
                "recheck.current", side_effect=self.live, return_value=self.pr), patch(
                "recheck.owner_approved", return_value=self.approved), patch(
                "recheck.enforce") as enforce:
            return recheck.recheck(7, "org/repo"), enforce

    def test_late_label_or_review_reaches_the_controller(self):
        result, enforce = self.go()
        self.assertEqual(result, "accepted")
        enforce.assert_called_once_with(self.report, self.record, self.runs[0], "org/repo", "merge")
        self.report["gates"][recheck.REVIEW] = self.record["gates"]["G07"] = "BLOCKED"
        self.report["decision"] = "BLOCKED"
        self.protected, self.approved = False, False
        result, enforce = self.go()
        self.assertEqual(result, "accepted")
        self.assertEqual((self.report["decision"], self.record["gates"]["G07"]), ("PASS", "PASS"))

    def test_waiting_prs_collect_no_status(self):
        def refused(expected):
            result, enforce = self.go()
            self.assertEqual(result, expected)
            enforce.assert_not_called()

        self.approved = False
        refused("waiting for the owner's label")
        self.approved = True
        self.live = ValueError("No current independent approval")
        refused("No current independent approval")
        self.live = None
        for gate, state in (("G06 security", "FAIL"), ("G03 tests", "BLOCKED")):
            with patch.dict(self.report["gates"], {gate: state}):
                refused("a check failed")
        for change in (dict(status="in_progress"), dict(conclusion="failure")):
            with patch.dict(self.runs[0], change):
                refused("checks have not succeeded")
        with patch.dict(self.runs[0], pull_requests=[]):
            refused("no evidence for this head")
        for state in ("success", "pending"):
            with patch.dict(self.states[0], state=state):
                refused("nothing to recheck")
        for change in (dict(state="closed"), dict(draft=True), dict(base=dict(ref="other")),
                       dict(head=dict(sha=HEAD, repo=None)),
                       dict(head=dict(sha=HEAD, repo=dict(full_name="fork/repo")))):
            with patch.dict(self.pr, change):
                refused("not eligible")

    def test_one_bad_pr_does_not_stop_the_sweep(self):
        with tempfile.TemporaryDirectory() as folder:
            event = Path(folder) / "event.json"
            env = dict(GITHUB_EVENT_PATH=str(event), GITHUB_REPOSITORY="org/repo")
            with patch.dict(os.environ, env), patch(
                    "recheck.api", return_value=[dict(number=7), dict(number=8)]), patch(
                    "recheck.recheck", side_effect=[ValueError("bad"), "accepted", ValueError("bad")]) as check:
                event.write_text("{}")
                recheck.main()
                self.assertEqual([c.args[0] for c in check.call_args_list], [7, 8])
                event.write_text(json.dumps(dict(pull_request=dict(number=9))))
                with self.assertRaises(SystemExit):
                    recheck.main()


if __name__ == "__main__":
    unittest.main()
