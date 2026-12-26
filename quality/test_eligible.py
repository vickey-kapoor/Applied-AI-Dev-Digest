"""Native merge policy tests. No calls to GitHub."""

import json
import unittest
from unittest.mock import Mock, patch

import enforce
from history import fingerprint
from routine import LEDGER, additions, routine

PROTECTED = enforce.POLICY["protected"]


class Eligibility(unittest.TestCase):
    def test_business_code_and_protected_boundaries(self):
        for path in (
            "src/grounding.py",
            "src/fetchers/new_feed.py",
            "src/features/search/ranking.py",
            "src/editorial_selection.py",
            "src/selection/filters.py",
            "src/formatting/summary.py",
            "src/news_ranker.py",
            "src/news_summarizer.py",
            "src/fetchers/github_fetcher.py",
            "src/features/__init__.py",
            "src/phase4.py",
            "preview.py",
            "AGENTS.md",
            "data/digests.json",
            "tests/fixtures/final_selection_v1.json",
        ):
            self.assertTrue(routine([path, "docs/feature.md"], None, protected=PROTECTED), path)
        for path in ("src/grounding.py", "src/selection/filters.py"):
            self.assertFalse(routine([path], None, protected=["src/*"]))
        for path in (
            "main.py",
            "src/telegram_sender.py",
            "src/openai_call.py",
            "src/digest_claim.py",
            "src/kv_client.py",
            "src/schedule_guard.py",
            "src/json_exporter.py",
            "src/fenced_delivery.py",
            "src/delivery_intent.py",
            "src/active_sender.py",
            "src/shadow_live_review.py",
            "src/features/redis_client.py",
            "src/../unsafe.py",
            "src/new.sh",
            "unknown.py",
            "tests/conftest.py",
            "tests/nested/conftest.py",
            "tests/test_quality_memory.py",
            "pytest.ini",
            ".github/workflows/ci.yml",
            "quality/compare.py",
            "requirements.txt",
            "data/nested/example.json",
            "evals/holdout.json",
        ):
            self.assertFalse(
                routine([path, "src/grounding.py"], None, protected=PROTECTED), path
            )

    def test_edited_tests_are_routine_but_deletions_are_not(self):
        old = ["tests/test_old.py"]
        self.assertTrue(routine(old, None, old, protected=PROTECTED))
        self.assertFalse(routine(old, None, old, deleted=old, protected=PROTECTED))
        data = ["data/digests.json"]
        self.assertFalse(routine(data, None, deleted=data, protected=PROTECTED))
        gone = ["src/news_ranker.py"]
        self.assertTrue(routine(gone, None, deleted=gone, protected=PROTECTED))

    def test_optional_contract_cannot_expand_scope(self):
        contract = dict(path="quality/contracts/example.json", kind="feature")
        source = [contract["path"], "src/fetchers/new_feed.py"]
        self.assertTrue(routine(source, contract))
        self.assertFalse(routine(source, dict(contract, kind="docs")))
        self.assertFalse(routine(source, dict(contract, kind="fix")))
        self.assertFalse(routine(source + ["quality/policy.json"], contract))

    def test_unrelated_test_cannot_qualify_a_lesson(self):
        paths = ["src/grounding.py", "tests/test_unrelated.py", LEDGER]
        self.assertFalse(
            routine(paths, None, [LEDGER], added=[{"test": "test_existing"}])
        )

    def test_additive_lesson_only(self):
        old = {"id": "old"}
        row = dict(
            id="15-topic",
            pr=15,
            area="selection",
            requirement="4",
            failed="a" * 40,
            corrected="b" * 40,
            observation="Wrong ordering",
            invariant="Preserve ordering",
            test="test_order",
        )
        contract = dict(path="quality/contracts/order.json", kind="fix")
        paths = [contract["path"], LEDGER, "src/topic_config.py", "tests/test_order.py"]

        def check(records):
            read = Mock(side_effect=[json.dumps([old]), json.dumps(records)])
            return additions(paths, "base", "head", 15, read)

        new = check([old, row])
        self.assertEqual(new, [row])
        fixed = {fingerprint("tests.test_order::test_order")}
        self.assertTrue(
            routine(
                paths,
                contract,
                [LEDGER],
                added=new,
                protected=enforce.POLICY["protected"],
                fixed=fixed,
            )
        )
        for wrong in (
            set(),
            {fingerprint("tests.test_old::test_order")},
            {fingerprint("tests.test_order::test_different")},
        ):
            self.assertFalse(routine(paths, contract, [LEDGER], added=new, fixed=wrong))
        self.assertFalse(
            routine(paths[:-1], contract, [LEDGER], added=new, fixed=fixed)
        )
        self.assertFalse(
            routine(paths, contract, [LEDGER, paths[-1]], added=new, fixed=fixed)
        )
        for records in (
            [row],
            [old],
            [old, row, row],
            [old, dict(row, id="old")],
            [old, dict(row, pr=3)],
            [old, dict(row, test="")],
            [old, dict(row, failed="")],
            [old, dict(row, corrected=row["failed"])],
            [old, dict(row, extra=True)],
            [dict(old, changed=True), row],
        ):
            self.assertFalse(check(records))
            self.assertFalse(routine(paths, contract, [LEDGER], added=check(records)))


class OwnerDecision(unittest.TestCase):
    def setUp(self):
        self.owner = dict(type="User", id=41)
        self.head = "f" * 40
        self.record = dict(pr=15, head=self.head)
        self.label = {"name": "squash-" + self.head}
        self.pr = dict(
            base=dict(repo=dict(owner=self.owner)),
            user=self.owner,
            labels=[self.label],
            auto_merge=dict(merge_method="squash"),
        )
        self.event = dict(
            event="labeled",
            label=self.label,
            actor=self.owner,
            performed_via_github_app=None,
        )

    @patch("enforce.api")
    def test_owner_label_is_live_human_and_head_bound(self, api):
        api.return_value = [self.event]
        self.assertTrue(enforce.owner_approved(self.pr, self.record))
        self.assertFalse(
            enforce.owner_approved(self.pr, dict(self.record, head="a" * 40))
        )
        self.assertFalse(enforce.owner_approved(dict(self.pr, labels=[]), self.record))
        for rows in (
            [],
            [self.event] * 100,
            [dict(self.event, performed_via_github_app={"id": 3})],
            [self.event, dict(self.event, event="unlabeled")],
            [dict(self.event, actor={"id": 1, "type": "User"})],
            [dict(self.event, actor={"id": 41, "type": "Bot"})],
        ):
            api.return_value = rows
            self.assertFalse(enforce.owner_approved(self.pr, self.record))

    @patch("enforce.api")
    def test_effective_owner_approval_never_self_or_stale(self, api):
        pr = dict(self.pr, user=dict(id=2), labels=[])
        approval = dict(user=self.owner, state="APPROVED", commit_id=self.head)
        api.return_value = [approval]
        self.assertTrue(enforce.owner_approved(pr, self.record))
        self.assertFalse(enforce.owner_approved(dict(pr, user=self.owner), self.record))
        for change in (
            dict(commit_id="old"),
            dict(state="DISMISSED"),
            dict(state="CHANGES_REQUESTED"),
            dict(performed_via_github_app={"id": 9}),
        ):
            api.return_value = [approval, dict(approval, **change)]
            self.assertFalse(enforce.owner_approved(pr, self.record))

    @patch("enforce.api")
    def test_owner_label_after_old_review(self, api):
        pr = dict(self.pr, user=dict(id=2))
        stale = dict(user=self.owner, state="APPROVED", commit_id="old")
        api.side_effect = [[stale], [self.event]]
        self.assertTrue(enforce.owner_approved(pr, self.record))
        api.side_effect = [[dict(stale, state="CHANGES_REQUESTED")]]
        self.assertFalse(enforce.owner_approved(pr, self.record))

    @patch("enforce.send")
    @patch("enforce.current")
    @patch("enforce.inspect_tree", return_value=True)
    @patch("enforce.api")
    def test_enrollment_withdrawn_before_success(self, api, inspect, current, send):
        record = dict(
            self.record,
            base="a" * 40,
            run=7,
            attempt=1,
            policy=enforce.POLICY["version"],
            gates={f"G0{i}": "PASS" for i in range(1, 9)},
            failed=[],
            counts=[{}, {"passed": 4}],
            coverage=[90, 90],
            metrics={"x": 1},
            digests={"base.json": "a", "candidate.json": "b"},
        )
        evidence = dict(
            decision="PASS",
            scope=dict(owner_review=True),
            contract=None,
            changed_harness=["quality/policy.json"],
            history=dict(status="PASS", escalate=False),
        )
        run = dict(event="pull_request", conclusion="success")
        rules = [
            dict(
                type="required_status_checks",
                parameters=dict(
                    strict_required_status_checks_policy=True,
                    required_status_checks=[
                        dict(context=c, integration_id=15368) for c in enforce.REQUIRED
                    ],
                ),
            )
        ]

        def fetch(path):
            if path == "/actions/runs/7":
                return dict(run_attempt=1, conclusion="success")
            if path == "/rules/branches/main":
                return rules
            self.assertEqual(path, "/issues/15/events?per_page=100")
            return [self.event]

        api.side_effect = fetch
        for final, expected in (
            (self.pr, "success"),
            (dict(self.pr, labels=[]), "failure"),
        ):
            current.side_effect = [self.pr, self.pr, final]
            send.reset_mock()
            if expected == "failure":
                with self.assertRaisesRegex(ValueError, "authorization"):
                    enforce.enforce(evidence, record, run, "org/repo", "merge")
            else:
                enforce.enforce(evidence, record, run, "org/repo", "merge")
            self.assertEqual(
                [call.args[1]["state"] for call in send.call_args_list],
                ["pending", expected],
            )

        # No owner action means no green status, even with auto-merge switched off.
        current.side_effect = [dict(self.pr, labels=[], auto_merge=None)]
        send.reset_mock()
        with self.assertRaisesRegex(ValueError, "current owner authorization"):
            enforce.enforce(evidence, record, run, "org/repo", "merge")
        self.assertEqual(
            [c.args[1]["state"] for c in send.call_args_list], ["pending", "failure"]
        )

        # A push invalidates inherited enrollment even if GitHub left the switch on.
        current.side_effect = [self.pr]
        send.reset_mock()
        with self.assertRaisesRegex(ValueError, "current owner authorization"):
            enforce.enforce(
                evidence, dict(record, head="b" * 40), run, "org/repo", "merge"
            )
        self.assertEqual(
            [c.args[1]["state"] for c in send.call_args_list], ["pending", "failure"]
        )

        # A fresh owner authorization still cannot override a later push.
        ready = dict(self.pr, node_id="PR", auto_merge=None)
        current.side_effect = [ready, ready, ValueError("stale head")]
        send.reset_mock()
        send.return_value = {
            "data": {"enablePullRequestAutoMerge": {"pullRequest": {"id": "PR"}}}
        }
        with self.assertRaisesRegex(ValueError, "stale head"):
            enforce.enforce(evidence, record, run, "org/repo", "merge")
        pending, enroll, failure = send.call_args_list
        self.assertEqual(pending.args[1]["state"], "pending")
        self.assertEqual(enroll.args[0], "graphql")
        self.assertEqual(enroll.args[1]["variables"]["head"], self.head)
        self.assertIn("mergeMethod:SQUASH", enroll.args[1]["query"])
        self.assertEqual(failure.args[1]["state"], "failure")

    def test_non_squash_request_is_never_inherited(self):
        for method in ("merge", "rebase", None):
            with self.assertRaises(ValueError):
                enforce.squash_only(dict(auto_merge=dict(merge_method=method)))
