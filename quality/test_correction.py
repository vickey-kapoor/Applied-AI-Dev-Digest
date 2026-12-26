"""Control cases for the one authorized pair of calendar fixtures."""

import hashlib
import io
import json
import zipfile
import unittest
from copy import deepcopy
from unittest.mock import patch
from xml.sax.saxutils import quoteattr

import correction as c
import enforce
from history import fingerprint, receipt


def measurement(revision, pin):
    inputs = {k: c.original(pin)[k] for k in (c.CLOCK, c.WATCHDOG)}
    inputs["tests/unrelated.py"] = "unchanged"
    cases = dict.fromkeys([c.CASE, c.CONTROL, "governance.control", "other"], "passed")
    side = dict(
        revision=revision,
        base="b",
        candidate="m",
        inputs=inputs,
        cases=cases,
        pytest_exit=0,
        policy_exit=0,
        coverage=95,
        python="3.11",
        platform="Linux",
        packages={"pytest": "9"},
        eval_exit=0,
        evaluation={"test": 1},
        static={},
    )
    replay = deepcopy(side)
    replay["inputs"].update({k: c.AFTER[k] for k in (c.CLOCK, c.WATCHDOG)})
    side["clock_failure"] = pin == c.BOTH
    if side["clock_failure"]:
        side["cases"][c.CASE] = "failure"
        side["pytest_exit"] = 1
    side["calendar_replay"] = replay
    return side


class CalendarCorrection(unittest.TestCase):
    def test_signature(self):
        module, name = c.CASE.split("::")
        for value in (0, 2):
            message = f"AssertionError: assert {value} == 1\n + where <module 'src.shadow_live_review'>.main"
            xml = f'<testcase classname="{module}" name="{name}"><failure message={quoteattr(message)}/></testcase>'
            self.assertEqual(c.clock_failure(io.StringIO(xml)), value == 0)

    @patch("correction.subprocess.check_output", return_value=b"unrelated diff")
    def test_wrong_change(self, output):
        self.assertIsNone(c.match("b", "m"))
        with patch("correction.hashlib.sha256") as sha:
            sha.return_value.hexdigest.side_effect = [c.BOTH, "other blob"]
            self.assertIsNone(c.match("b", "m"))

    @patch("correction.match")
    def test_paired_replays(self, match):
        def pair(a, b, number=c.PR):
            return c.pair("b", "m", number, "h", a, b)

        for pin in (c.BOTH, c.REMAINING):
            match.return_value = pin
            a, b = measurement("b", pin), measurement("m", pin)
            frozen = deepcopy(a)
            self.assertEqual(pair(a, b), pin)
            self.assertEqual(a, frozen)
            self.assertIsNone(pair(a, b, 141))
            for i in range(2):
                for change in (
                    {"clock_failure": pin != c.BOTH},
                    {"policy_exit": 1},
                    {"cases": {**a["cases"], "other": "failure"}},
                    {"inputs": {}},
                    {"revision": "wrong"},
                ):
                    sides = deepcopy([a, b])
                    sides[i].update(change)
                    with self.assertRaises((ValueError, KeyError)):
                        pair(*sides)
                for change in (
                    {"pytest_exit": 1},
                    {"policy_exit": 1},
                    {"eval_exit": 1},
                    {"coverage": 94},
                    {"cases": {c.CASE: "passed"}},
                    {"cases": {**a["calendar_replay"]["cases"], c.CONTROL: "skipped"}},
                    {"inputs": a["inputs"]},
                    {"static": {"lint": ["new"]}},
                    {"evaluation": {}},
                    {"packages": {}},
                ):
                    sides = deepcopy([a, b])
                    sides[i]["calendar_replay"].update(change)
                    with self.assertRaises(ValueError):
                        pair(*sides)
            match.side_effect = [pin, None]
            with self.assertRaises(ValueError):
                pair(a, b)
            match.side_effect = None

    @patch("enforce.subprocess.check_output", return_value=b"")
    @patch("enforce.git")
    @patch("enforce.api")
    @patch("correction.match")
    def test_controller_checks_actual_patch(self, match, api, git, output):
        record = dict(base="b", head="h", candidate="m", tree="tree", pr=142)
        api.return_value = dict(
            parents=[dict(sha="b"), dict(sha="h")], tree=dict(sha="tree")
        )
        for pinned, marker in [
            (None, c.BOTH),
            (c.BOTH, None),
            (c.BOTH, c.REMAINING),
            (c.BOTH, c.BOTH),
            (c.REMAINING, c.REMAINING),
        ]:
            match.return_value = pinned
            git.side_effect = ["b", "b", "tree"]
            current = dict(record, calendar_correction=marker)
            if pinned == marker:
                self.assertTrue(enforce.inspect_tree(current, None))
            else:
                with self.assertRaisesRegex(ValueError, "Calendar evidence mismatch"):
                    enforce.inspect_tree(current, None)

    def test_persist_original_failure(self):
        report = dict.fromkeys(["head", "base", "candidate", "tree"], "a" * 40)
        report.update(
            pr=142,
            policy=2,
            gates={f"G0{i}": "PASS" for i in range(1, 9)},
            counts=[{"passed": 3}] * 2,
            coverage=[90, 90],
            hashes={},
            inputs={},
            metrics={},
            failed=[],
            red_to_green=[],
            calendar_correction=c.BOTH,
            frozen_failed=[c.CASE],
        )
        self.assertEqual(receipt(report)["frozen_failed"], [fingerprint(c.CASE)])
        for change in (
            dict(pr=141),
            dict(frozen_failed=[]),
            dict(calendar_correction="unknown"),
        ):
            with self.assertRaises(ValueError):
                receipt(dict(report, **change))

    def test_archive_rechecks_independent_pair(self):
        c.check_bundle({"pr": 141}, None)
        raw = {
            name + ".json": json.dumps(measurement(ref, c.BOTH)).encode()
            for name, ref in (("base", "b"), ("candidate", "m"))
        }
        report = dict(
            pr=142,
            base="b",
            candidate="m",
            calendar_correction=c.BOTH,
            inputs={k: hashlib.sha256(v).hexdigest() for k, v in raw.items()},
        )
        with zipfile.ZipFile(io.BytesIO(), "w") as bundle:
            for name, data in raw.items():
                bundle.writestr(name, data)
            c.check_bundle(report, bundle)
            for bad in (
                dict(candidate="wrong"),
                dict(pr=141),
                dict(inputs=dict(report["inputs"], **{"base.json": "fake"})),
            ):
                with self.assertRaises(ValueError):
                    c.check_bundle(dict(report, **bad), bundle)
