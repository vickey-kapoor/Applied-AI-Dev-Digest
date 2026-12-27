"""Late decisions and stale branches move on without weakening any gate."""

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import recheck

HEAD, MAIN, NEXT, MERGE = "a" * 40, "b" * 40, "c" * 40, "d" * 40


class Recheck(unittest.TestCase):
    def setUp(self):
        self.pr = dict(number=7, state="open", draft=False, mergeable=True, base=dict(ref="main", sha=MAIN),
                       head=dict(sha=HEAD, ref="topic", repo=dict(full_name="org/repo")))
        self.states = [dict(context=recheck.CONTEXT, state="failure", created_at="2026-01-01T00:00:00Z")]
        self.runs = [dict(id=5, event="pull_request", status="completed", conclusion="success")]
        gates = {f"G0{i} x": "PASS" for i in range(1, 9) if i != 7}
        self.report = dict(contract=None, decision="PASS", gates={**gates, recheck.REVIEW: "PASS"})
        self.record = dict(pr=7, gates={f"G0{i}": "PASS" for i in range(1, 9)})
        self.protected, self.approved, self.stale = True, True, False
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

    def go(self, **options):
        with patch("recheck.api", side_effect=self.api), patch(
                "recheck.git", return_value=NEXT if self.stale else MAIN), patch(
                "recheck.load", return_value=(self.report, self.record)), patch(
                "recheck.inspect_tree", return_value=self.protected), patch(
                "recheck.current", side_effect=self.live, return_value=self.pr), patch(
                "recheck.owner_approved", return_value=self.approved), patch(
                "recheck.update", return_value="updated") as self.update, patch(
                "recheck.ask", return_value=recheck.WAITING) as self.asked, patch(
                "recheck.enforce") as enforce:
            return recheck.recheck(7, "org/repo", MAIN, **options), enforce

    def refused(self, expected, **options):
        result, enforce = self.go(**options)
        self.assertEqual(result, expected)
        enforce.assert_not_called()

    def test_late_label_or_review_reaches_the_controller(self):
        result, enforce = self.go()
        self.assertEqual(result, "accepted")
        enforce.assert_called_once_with(self.report, self.record, self.runs[0], "org/repo", "merge")
        self.report["gates"][recheck.REVIEW] = self.record["gates"]["G07"] = "BLOCKED"
        self.report["decision"] = "BLOCKED"
        self.protected, self.approved, self.states = False, False, []
        self.assertEqual(self.go()[0], "accepted")
        self.assertEqual((self.report["decision"], self.record["gates"]["G07"]), ("PASS", "PASS"))

    def test_abandoned_pending_status_is_retried(self):
        self.states[0]["state"] = "pending"
        self.assertEqual(self.go()[0], "accepted")

    def test_waiting_prs_collect_no_status(self):
        self.approved = False
        self.refused(recheck.WAITING)
        self.asked.assert_called_once_with(self.pr, "org/repo")
        self.approved = True
        self.live = ValueError("No current independent approval")
        self.refused("No current independent approval")
        self.asked.assert_not_called()
        self.live = None
        for gate, state in (("G06 security", "FAIL"), ("G03 tests", "BLOCKED")):
            with patch.dict(self.report["gates"], {gate: state}):
                self.refused("a check failed")
        for change, reason in ((dict(status="in_progress", conclusion=None), "checks are running"),
                               (dict(conclusion="failure"), "a check failed"),
                               (dict(conclusion="action_required"), "no evidence for this head"),
                               (dict(event="push"), "no evidence for this head")):
            with patch.dict(self.runs[0], change):
                self.refused(reason)
        with patch.dict(self.record, pr=8):
            self.refused("a check failed")
        now = datetime.now(timezone.utc).isoformat()
        for change in (dict(state="success"), dict(state="pending", created_at=now)):
            with patch.dict(self.states[0], change):
                self.refused("nothing to recheck")
        for change in (dict(state="closed"), dict(draft=True), dict(base=dict(ref="other")),
                       dict(head=dict(sha=HEAD, repo=None)),
                       dict(head=dict(sha=HEAD, repo=dict(full_name="fork/repo")))):
            with patch.dict(self.pr, change):
                self.refused("not eligible")

    def test_only_ready_stale_branches_are_updated(self):
        self.stale = True
        self.states[0]["state"] = "success"
        self.refused("updated")
        self.update.assert_called_once_with(self.pr, "org/repo", MAIN)
        self.refused("waiting for its turn", may_update=False)
        self.update.assert_not_called()
        self.pr["mergeable"] = False
        self.refused("conflicts with main")
        self.pr["mergeable"] = None
        self.refused("mergeability not known yet")
        self.update.assert_not_called()
        self.report["gates"]["G03 tests"] = "FAIL"
        self.refused("a check failed")

    def test_missing_checks_are_started_on_a_later_sweep(self):
        self.runs, self.states = [], []
        with patch("recheck.lineage", return_value=[HEAD, NEXT]), patch(
                "recheck.start", side_effect=[False, True]) as start:
            self.refused("checks not started")
            self.refused("updated")
            start.assert_called_with(7, "org/repo", MAIN)
            self.refused(recheck.NONE, may_update=False)
        with patch("recheck.lineage", return_value=[HEAD]), patch("recheck.start") as start:
            self.refused(recheck.NONE)
            start.assert_not_called()

    @patch("recheck.time.sleep")
    @patch("recheck.subprocess.run")
    @patch("recheck.git", return_value=NEXT)
    def test_update_starts_checks_for_the_exact_merge(self, git, run, sleep):
        new = dict(self.pr, head=dict(self.pr["head"], sha=NEXT), merge_commit_sha=MERGE)
        parents = dict(parents=[dict(sha=MAIN), dict(sha=NEXT)])
        stale = dict(parents=[dict(sha=MAIN), dict(sha=HEAD)])
        with patch("recheck.spending", return_value=[]), patch(
                "recheck.api", side_effect=[self.pr, new, stale, new, parents]):
            self.assertEqual(recheck.update(self.pr, "org/repo", MAIN), "updated")
        branch, ci, quality = run.call_args_list
        self.assertIn("expected_head_sha=" + HEAD, branch.args[0])
        self.assertEqual(json.loads(ci.kwargs["input"]), dict(ref="topic"))
        self.assertEqual(json.loads(quality.kwargs["input"]),
                         dict(ref="topic", inputs=dict(pr="7", base=MAIN, candidate=MERGE)))
        run.reset_mock()
        with patch("recheck.spending", return_value=["cost"]), patch(
                "recheck.owner_approved", return_value=False), patch(
                "recheck.ask", return_value=recheck.WAITING) as asked:
            self.assertEqual(recheck.update(self.pr, "org/repo", MAIN), recheck.WAITING)
        asked.assert_called_once_with(self.pr, "org/repo")
        run.assert_not_called()
        with patch("recheck.spending", return_value=[]), patch("recheck.api", return_value=self.pr):
            self.assertIn("not started", recheck.update(self.pr, "org/repo", MAIN))
        self.assertEqual(run.call_count, 1)

    @patch("recheck.lineage", return_value=[HEAD])
    @patch("recheck.subprocess.run")
    def test_owner_is_asked_once_and_only_when_ready(self, run, lineage):
        for earlier, state, asked in (([], "PASS", True), ([dict(id=9)], "PASS", False), ([], "BLOCKED", False)):
            run.reset_mock()
            with patch("recheck.approval_runs", return_value=earlier), patch(
                    "recheck.review", return_value=(state, "")):
                self.assertEqual(recheck.ask(self.pr, "org/repo"), recheck.WAITING)
            self.assertEqual(run.called, asked)
        with patch("recheck.approval_runs", return_value=[]), patch("recheck.review", return_value=("PASS", "")):
            recheck.ask(self.pr, "org/repo")
        self.assertIn("approve-cost.yml", run.call_args.args[0][-1])
        self.assertEqual(json.loads(run.call_args.kwargs["input"]),
                         dict(ref="main", inputs=dict(pr="7", head=HEAD)))

    def test_no_workflow_waits_for_an_event_github_blocks(self):
        # Public repositories refuse pull_request_target since December 2026.
        for path in (Path(__file__).parents[1] / ".github" / "workflows").glob("*.yml"):
            self.assertNotIn("pull_request_target", path.read_text(), path.name)

    def test_one_bad_pr_does_not_stop_the_sweep(self):
        with tempfile.TemporaryDirectory() as folder:
            event = Path(folder) / "event.json"
            env = dict(GITHUB_EVENT_PATH=str(event), GITHUB_REPOSITORY="org/repo")
            results = [ValueError("bad"), "updated", "waiting for its turn", ValueError("bad")]
            with patch.dict(os.environ, env), patch("recheck.git", return_value=MAIN), patch(
                    "recheck.api", return_value=[dict(number=n) for n in (9, 7, 8)]), patch(
                    "recheck.recheck", side_effect=results) as check:
                event.write_text("{}")
                recheck.main()
                self.assertEqual([(c.args[0], c.kwargs["may_update"]) for c in check.call_args_list],
                                 [(7, True), (8, True), (9, False)])
                event.write_text(json.dumps(dict(inputs=dict(pr="9", head=HEAD))))
                with self.assertRaises(SystemExit):
                    recheck.main()
                check.side_effect = ["accepted"]
                event.write_text(json.dumps(dict(inputs=dict(pr="12", head=HEAD))))
                recheck.main()
                self.assertEqual(check.call_args.args[0], 12)
                check.side_effect = ["accepted"] * 3
                event.write_text(json.dumps(dict(inputs=None, workflow_run=dict(id=1))))
                recheck.main()
                self.assertEqual([c.args[0] for c in check.call_args_list[-3:]], [7, 8, 9])


if __name__ == "__main__":
    unittest.main()
