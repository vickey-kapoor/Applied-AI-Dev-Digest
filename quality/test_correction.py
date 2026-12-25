"""Clock corrections require two complete replays and a current owner decision."""

import io
import unittest
from unittest.mock import patch
from xml.sax.saxutils import quoteattr

import correction as c
import enforce
from history import fingerprint, receipt


class ClockCorrection(unittest.TestCase):
    def setUp(self):
        self.head = "a" * 40
        self.owner = dict(type="User", id=123)
        self.label = dict(name="baseline-" + self.head)
        self.event = dict(actor=self.owner, label=self.label, event="labeled")
        self.events = [self.event]
        self.old = {
            c.CASE: "failure",
            "control": "passed",
            "governance.check": "passed",
        }
        self.replay = dict(
            signature=True, exit=0, cases={c.CASE: "passed", "control": "passed"}
        )
        self.side = dict(
            cases=self.old, pytest_exit=1, policy_exit=0, clock_replay=self.replay
        )

    def api(self, path):
        return {
            "": dict(owner=self.owner),
            "/issues/139": dict(labels=[self.label]),
            "/issues/139/events?per_page=100": self.events,
        }[path]

    def test_approval(self):
        self.assertTrue(c.approved(self.api, 139, self.head))
        self.assertFalse(c.approved(self.api, 139, "b" * 40))
        for self.events in (
            [],
            [self.event] * 100,
            [self.event, dict(self.event, event="unlabeled")],
            [dict(self.event, actor=dict(type="User", id=456))],
            [dict(self.event, actor=dict(type="Bot", id=123))],
        ):
            self.assertFalse(c.approved(self.api, 139, self.head))

    def test_signature(self):
        module, name = c.CASE.split("::")
        for value in (0, 2):
            message = f"AssertionError: assert {value} == 1\n + where <module 'src.shadow_live_review'>.main"
            xml = f'<testcase classname="{module}" name="{name}"><failure message={quoteattr(message)}/></testcase>'
            self.assertEqual(c.clock_failure(io.StringIO(xml)), value == 0)

    @patch("correction.matches", return_value=True)
    def test_two_replays(self, matches):
        def select(a, b):
            return c.select("base", "candidate", 139, self.head, a, b, self.api)

        for side in select(self.side, self.side):
            self.assertEqual(side["pytest_exit"], 0)
            self.assertEqual(set(side["cases"].values()), {"passed"})
        self.assertEqual(self.old[c.CASE], "failure")
        for bad in (
            dict(policy_exit=1),
            dict(pytest_exit=2),
            dict(clock_replay={}),
            dict(cases={**self.old, "control": "failure"}),
            *(
                dict(clock_replay=dict(self.replay, **change))
                for change in [
                    dict(signature=False),
                    dict(exit=1),
                    dict(cases={c.CASE: "passed"}),
                    dict(cases={c.CASE: "skipped", "control": "passed"}),
                ]
            ),
        ):
            broken = dict(self.side, **bad)
            self.assertEqual(select(broken, self.side), (broken, self.side))
            self.assertEqual(select(self.side, broken), (self.side, broken))
        matches.return_value = False
        self.assertIs(select(self.side, self.side)[0], self.side)

    @patch("enforce.subprocess.check_output")
    @patch("enforce.git")
    @patch("enforce.api")
    @patch("correction.matches")
    def test_controller_checks_actual_patch(self, matches, api, git, output):
        record = dict(base="b", head=self.head, candidate="c", tree="tree")
        api.return_value = dict(
            parents=[dict(sha="b"), dict(sha=self.head)], tree=dict(sha="tree")
        )
        output.return_value = (c.FILE + "\0").encode()
        for pinned, marked in [(True, False), (False, True), (True, True)]:
            matches.return_value = pinned
            git.side_effect = ["b", "b", "tree", c.FILE]
            current = dict(record, clock_correction=c.PATCH) if marked else record
            if pinned and marked:
                self.assertTrue(enforce.inspect_tree(current, None))
            else:
                with self.assertRaisesRegex(ValueError, "Clock evidence mismatch"):
                    enforce.inspect_tree(current, None)

    def test_receipt_and_revocation(self):
        report = dict.fromkeys(["head", "base", "candidate", "tree"], self.head)
        report.update(
            pr=139,
            policy=enforce.POLICY["version"],
            gates={f"G0{i}": "PASS" for i in range(1, 9)},
            counts=[{"passed": 2}] * 2,
            coverage=[90, 90],
            hashes={},
            inputs={"base.json": "a" * 64, "candidate.json": "b" * 64},
            metrics={"test": (1, 1, "PASS")},
            failed=[],
            red_to_green=[],
            clock_correction=c.PATCH,
            decision="PASS",
            scope={"owner_review": True},
            history={"status": "PASS", "escalate": False},
            contract=None,
        )
        record = dict(receipt(report), attempt=1, run=12)
        self.assertEqual(record["frozen_failed"], [fingerprint(c.CASE)])
        self.events = []
        with (
            patch("enforce.inspect_tree", return_value=True),
            patch("enforce.current"),
            patch("enforce.api", self.api),
            patch("enforce.send") as send,
        ):
            with self.assertRaisesRegex(ValueError, "owner approval"):
                enforce.enforce(
                    report,
                    record,
                    dict(event="pull_request", conclusion="success"),
                    "owner/repo",
                    "check",
                )
            self.assertEqual(send.call_args.args[1]["state"], "failure")
