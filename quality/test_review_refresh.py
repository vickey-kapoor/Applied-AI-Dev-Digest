"""Same-revision review refresh and fail-closed publication."""

import json
import os
import unittest
from unittest.mock import patch

import enforce
import report
import reviews


class ReviewRefresh(unittest.TestCase):
    @patch("report.time.sleep")
    @patch("report.review")
    def test_thread_rechecked_in_existing_wait(self, review, sleep):
        blocked = ("BLOCKED", "Unresolved or unclassified review thread · [Open](link)")
        review.side_effect = [blocked, ("PASS", "current")]
        self.assertEqual(report.await_review(142, "h", "b"), ("PASS", "current"))
        sleep.assert_called_once_with(15)
        review.assert_called_with(142, "h", "b", codex=True)
        for reason in ("changes requested", "stale revision", "Review dismissed"):
            review.side_effect = [("BLOCKED", reason)]
            sleep.reset_mock()
            self.assertEqual(report.await_review(142, "h", "b"), ("BLOCKED", reason))
            sleep.assert_not_called()
        review.side_effect = [blocked] * 13
        self.assertEqual(report.await_review(142, "h", "b"), blocked)
        self.assertEqual(sleep.call_count, 12)

    @patch.dict(os.environ, GITHUB_REPOSITORY="org/repo")
    @patch("reviews.subprocess.check_output")
    def test_links_only_for_blocking_discussions(self, fetch):
        def node(ident, priority, resolved=False, old=False):
            comment = dict(
                databaseId=ident, body=f"**<sub><sub>![{priority} Badge] untrusted"
            )
            return dict(
                isResolved=resolved, isOutdated=old, comments=dict(nodes=[comment])
            )

        threads = dict(
            pageInfo=dict(hasNextPage=False),
            nodes=[
                node(1, "P1", old=True),
                node(2, "P0", resolved=True),
                node(3, "P2"),
                node(4, "unknown"),
            ],
        )
        fetch.return_value = json.dumps(
            dict(data=dict(repository=dict(pullRequest=dict(reviewThreads=threads))))
        )
        links = []
        self.assertFalse(reviews.threads_clear(142, False, links))
        self.assertEqual(
            links,
            [
                "[Outdated thread](https://github.com/org/repo/pull/142#discussion_r1)",
                "[Open thread](https://github.com/org/repo/pull/142#discussion_r4)",
            ],
        )

    def test_rerun_only_for_review_on_same_revision(self):
        case = dict(
            gates={"G07 review": "BLOCKED"},
            review="Waiting for Codex review",
            repo="org/repo",
            pr=12,
            run=456,
            report_job=789,
        )
        help_text = " ".join(report.review_help(case))
        self.assertIn("actions/runs/456/job/789", help_text)
        fallback = " ".join(report.review_help(dict(case, report_job=None)))
        self.assertIn("actions/runs/456)", fallback)
        self.assertNotIn("/job/", fallback)
        self.assertIn("re-run icon", help_text)
        self.assertNotIn(
            "re-run icon",
            " ".join(report.review_help(dict(case, review="stale revision"))),
        )
        case["gates"]["G06 security"] = "FAIL"
        self.assertNotIn("re-run icon", " ".join(report.review_help(case)))

    @patch("enforce.review")
    @patch("enforce.api")
    def test_publication_checks_security_and_fresh_review(self, api, review):
        record = dict(pr=12, head="h", base="b", candidate="m", run=5, attempt=2)
        pr = dict(
            state="open",
            draft=False,
            mergeable=True,
            merge_commit_sha="m",
            head=dict(sha="h", repo=dict(full_name="org/repo")),
            base=dict(ref="main", sha="b"),
        )
        security = dict(
            name="security",
            run_id=5,
            head_sha="h",
            run_attempt=1,
            status="completed",
            conclusion="success",
        )

        def current(jobs):
            api.side_effect = [pr, dict(total_count=len(jobs), jobs=jobs)]
            return enforce.current(record, "org/repo")

        review.return_value = ("PASS", "current")
        self.assertEqual(current([security]), pr)
        for change in (
            dict(conclusion="failure"),
            dict(run_attempt=3),
            dict(run_id=6),
            dict(head_sha="old"),
            dict(status="queued"),
        ):
            with self.assertRaises(ValueError):
                current([dict(security, **change)])
        for jobs in ([], [security, security]):
            with self.assertRaises(ValueError):
                current(jobs)
        review.return_value = ("BLOCKED", "changes requested")
        with self.assertRaisesRegex(ValueError, "independent approval"):
            current([security])
