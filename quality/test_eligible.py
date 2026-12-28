"""Native merge policy tests. No calls to GitHub."""

import json
import unittest
from unittest.mock import Mock, patch

import enforce
from history import fingerprint
from routine import LEDGER, additions, corpora_retained, costs, lessons_proven, tests_retained

COST = enforce.POLICY["cost"]


def patch_for(path, *lines):
    return "\n".join([f"diff --git a/{path} b/{path}", "@@ -1 +1 @@", *lines]) + "\n"


class Eligibility(unittest.TestCase):
    def test_business_code_and_protected_boundaries(self):
        for path, line in (
            ("src/telegram_sender.py", "+    send(message)"),
            ("src/news_ranker.py", "+from src.openai_call import unique_fields"),
            ("src/news_ranker.py", "+# OPENAI_MODEL is chosen elsewhere"),
            ("src/fetchers/feed.py", "+    OPENAI_CHANGELOG_MAX_ITEMS"),
            ("src/fetchers/feed.py", '+_OPENAI_CANONICAL = "https://developers.openai.com"'),
            ("tests/test_x.py", '+    env["OPENAI_API_KEY"] = "test"'),
            ("docs/x.md", "+Set OPENAI_API_KEY"),
            (".github/workflows/collect.yml", "+    - cron: '0 1 * * *'"),
            (".github/workflows/ci.yml", "+    runs-on: ubuntu-latest"),
            (".github/workflows/quality.yml", "+      - uses: actions/checkout@" + "a" * 40),
            ("requirements.txt", "+openai==3.74.1"),
        ):
            self.assertEqual(costs(patch_for(path, line), COST), [], (path, line))
        paid = ".github/workflows/daily-news.yml"
        for path, line in (
            ("src/constants.py", '-    os.getenv("OPENAI_MODEL_RANKING") or "gpt-6-luna"'),
            ("src/constants.py", "+OPENAI_MAX_TOKENS_BUNDLE = 64000"),
            ("src/news_summarizer.py", "+ARTICLE_CHAR_BUDGET = 80000"),
            ("src/new.py", "+    client = Anthropic()"),
            ("main.py", "-MAX_GROUNDING_ATTEMPTS = 2"),
            ("main.py", "+    extra = summarize_release(item, key)"),
            ("src/model_budget.py", "+limit = 5"),
            ("src/constants.py", "+DIGEST_DAILY_MODEL_BUDGET_USD = 9"),
            ("src/new.py", '+    if env.get("PHASE4_LIVE_OPENAI_ENABLED"):'),
            ("src/new.py", "+    reply = call_json(client)"),
            ("main.py", '+    key = os.getenv("OPENAI_API_KEY")'),
            ("src/new.py", '+++ OpenAI("x")'),
            (paid, "+    - cron: '*/5 * * * *'"),
            (".github/workflows/new.yml", "+          OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}"),
            (".github/workflows/ci.yml", "+    runs-on: ubuntu-latest-16-cores"),
            ("quality/owner_files.json", "+{}"),
        ):
            self.assertTrue(costs(patch_for(path, line), COST, {paid}), (path, line))

    def test_any_request_size_in_a_model_module_is_a_cost(self):
        path = "src/news_ranker.py"
        for line in ("-RANKING_ARTICLE_CHARS = 900", "+_NEW_LIMIT: int = 12", "+    text = article[:9000]",
                     "+    text = article[:LIMIT]", "+    text = clean(source.text, 80_000)",
                     "+    text = clean(source.text, limit=950)"):
            self.assertTrue(costs(patch_for(path, line), COST, models={path}), line)
            self.assertEqual(costs(patch_for("src/telegram_sender.py", line), COST, models={path}), [], line)
        self.assertEqual(costs(patch_for(path, "+    return kept[0] or gpt4"), COST, models={path}), [])

    def test_candidate_pool_size_is_a_cost(self):
        path = "src/constants.py"
        for line in ('+DIGEST_MIN_CANDIDATES = int(os.getenv("DIGEST_MIN_CANDIDATES", "20"))', "+HN_MAX_STORIES = 50",
                     '+MAX_ITEMS_PER_SOURCE = int(os.getenv("MAX_ITEMS_PER_SOURCE", "5"))',
                     '+    os.getenv("ANTHROPIC_RELEASE_NOTES_MAX_ITEMS", "90")', "+    fetch(max_results=50)"):
            self.assertTrue(costs(patch_for(path, line), COST), line)
        for line in ("+REQUEST_TIMEOUT = 45", "+TELEGRAM_MAX_MESSAGE_LENGTH = 4000", "+_MAX_FEED_BYTES = 9_000",
                     '+    "Example": "https://example.com",'):
            self.assertEqual(costs(patch_for(path, line), COST), [], line)

        paid = ".github/workflows/daily-news.yml"
        for line in ('+          DIGEST_MIN_CANDIDATES: "20"', "+          MAX_ITEMS_PER_SOURCE: ${{ vars.MAX_ITEMS_PER_SOURCE }}",
                     "+        run: DIGEST_MIN_CANDIDATES=20 python main.py", '+          "HN_MAX_STORIES": 50'):
            self.assertTrue(costs(patch_for(paid, line), COST, {paid}), line)
            self.assertEqual(costs(patch_for(paid, line), COST), [], line)
        self.assertEqual(costs(patch_for(paid, "+          TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}"), COST, {paid}), [])

    def test_evaluation_cases_are_append_only(self):
        path, old = "evals/dataset.json", {"version": 1, "items": [{"id": 1}, {"id": 2}]}

        def check(after):
            def git(*args):
                if args[0] == "ls-tree":
                    return path if args[3] == "base" or after is not None else ""
                return json.dumps(old if args[1].startswith("base:") else after)
            return corpora_retained("base", "head", git)

        self.assertTrue(check({**old, "version": 2, "items": [*old["items"], {"id": 3}]}))
        for lost in (None, [], {"version": 1}, {"items": []}, {"items": [{"id": 1}, {"id": 9}]}, {"items": {}}):
            self.assertFalse(check(lost), lost)

    def test_optional_contract_cannot_expand_scope(self):
        # A contract file is just another path. It cannot waive a cost.
        contract = patch_for("quality/contracts/example.json", '+{"kind": "feature"}')
        self.assertEqual(costs(contract, COST), [])
        self.assertTrue(costs(contract + patch_for("quality/owner_files.json", "+{}"), COST))

    def test_unrelated_test_cannot_qualify_a_lesson(self):
        paths = ["src/grounding.py", "tests/test_unrelated.py", LEDGER]
        row = dict(test="test_existing", area="selection")
        self.assertFalse(lessons_proven(paths, [LEDGER], [row], set()))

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
        paths = [LEDGER, "src/topic_config.py", "tests/test_order.py"]

        def check(records):
            read = Mock(side_effect=[json.dumps([old]), json.dumps(records)])
            return additions(paths, "base", "head", 15, read)

        new = check([old, row])
        self.assertEqual(new, [row])
        fixed = {fingerprint("tests.test_order::test_order")}
        self.assertTrue(lessons_proven(paths, [LEDGER], new, fixed))
        for wrong in (
            set(),
            {fingerprint("tests.test_old::test_order")},
            {fingerprint("tests.test_order::test_different")},
        ):
            self.assertFalse(lessons_proven(paths, [LEDGER], new, wrong))
        self.assertFalse(lessons_proven(paths[:-1], [LEDGER], new, fixed))
        self.assertFalse(lessons_proven(paths, [LEDGER, paths[-1]], new, fixed))
        self.assertTrue(lessons_proven(paths[1:], [], [], set()))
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
            self.assertFalse(lessons_proven(paths, [LEDGER], check(records), fixed))

    def test_tests_leave_only_with_their_code(self):
        lost = patch_for("tests/test_old.py", "-    def test_rule(self):", "-        assert rule()")
        self.assertFalse(tests_retained(lost, []))
        self.assertFalse(tests_retained(lost + patch_for("tests/test_new.py", "+def test_rule():"), []))
        self.assertTrue(tests_retained(lost, ["tests/test_old.py", "src/old.py"]))
        for harmless in (
            "",
            patch_for("tests/test_old.py", "-def test_rule():", "+def test_rule(env):"),
            patch_for("tests/test_old.py", "-    assert old", "+    assert new"),
            patch_for("src/old.py", "-def test_connection():"),
        ):
            self.assertTrue(tests_retained(harmless, []))


class ApprovalRequests(unittest.TestCase):
    def test_request_must_be_mains_own_run_for_the_exact_head(self):
        run = dict(id=9, display_title="Cost approval for PR #15 at " + "f" * 40, head_branch="main",
                   event="workflow_dispatch", path=".github/workflows/approve-cost.yml")
        others = [dict(run, **change) for change in (
            dict(display_title="Cost approval for PR #1 at " + "f" * 40),
            dict(display_title="Cost approval for PR #15 at " + "e" * 40),
            dict(head_branch="topic"), dict(event="push"), dict(path=".github/workflows/ci.yml"))]
        with patch("enforce.api", return_value=dict(total_count=6, workflow_runs=[*others, run])):
            self.assertEqual(enforce.approval_runs(15, ["f" * 40]), [run])
        # An old decision stays visible behind many newer requests.
        first = dict(total_count=101, workflow_runs=[others[0]] * 100)
        with patch("enforce.api", side_effect=[first, dict(total_count=101, workflow_runs=[run])]):
            self.assertEqual(enforce.approval_runs(15, ["f" * 40]), [run])
        with patch("enforce.api", side_effect=[first, dict(total_count=101, workflow_runs=[])]):
            with self.assertRaises(ValueError):
                enforce.approval_runs(15, ["f" * 40])


class OwnerDecision(unittest.TestCase):
    def setUp(self):
        asked = patch("enforce.approval_runs", return_value=[])
        self.asked = asked.start()
        self.addCleanup(asked.stop)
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
    def test_only_the_owners_own_approval_of_these_changes_counts(self, api):
        pr = dict(self.pr, labels=[])
        self.asked.return_value = [dict(id=9)]
        row = dict(state="approved", user=self.owner, environments=[dict(name=enforce.ENVIRONMENT)])

        def decided(*rows, then=()):
            api.side_effect = [list(rows), list(then)]
            return enforce.owner_approved(pr, self.record)

        self.assertTrue(decided(row))
        self.assertEqual(api.call_args_list[0].args, ("/actions/runs/9/approvals",))
        for change in (dict(state="rejected"), dict(user=dict(id=1, type="User")),
                       dict(user=dict(id=41, type="Bot")), dict(user=None),
                       dict(environments=[dict(name="other")]), dict(environments=[])):
            self.assertFalse(decided(dict(row, **change)), change)
        self.assertFalse(decided())  # Never held for approval.
        self.assertFalse(decided(row, dict(row, state="rejected")))
        # A rejection also outranks an older label.
        api.side_effect = [[dict(row, state="rejected")], [self.event]]
        self.assertFalse(enforce.owner_approved(self.pr, self.record))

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
