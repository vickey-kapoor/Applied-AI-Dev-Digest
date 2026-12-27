"""Replay exact case identities without losing parametrization or file ownership."""

import io
from unittest.mock import patch

import pytest

import compare
import measure
from history import feedback, fingerprint
from routine import LEDGER

MODULE = "tests/test_story.py"
CASE = "tests.test_story::test_story"
LESSON = {"id": "story", "test": "test_story", "area": "delivery"}


def side(revision, cases, path=MODULE):
    return dict(
        base="base",
        candidate="candidate",
        revision=revision,
        cases=cases,
        case_files=dict.fromkeys(cases, path),
        assertion_failures=[k for k, v in cases.items() if v == "failure"],
        python="3.11",
        packages={},
        inputs={path: "same"},
        static=dict(lint=[], types=[], format=[]),
        lines={},
        coverage=96,
        pytest_exit=int("failure" in cases.values()),
        policy_exit=0,
        eval_exit=0,
        evaluation={},
    )


def report(before, after, *, paths=(MODULE,), touched=(), additions=(LESSON,)):
    def git(*args):
        if "--diff-filter=MDT" in args:
            return "\n".join(touched)
        if "--diff-filter=D" in args:
            return ""
        if args[0] == "rev-parse":
            return "tree"
        return "\n".join([LEDGER, *paths])

    with (
        patch.dict("os.environ", PR_NUMBER="123"),
        patch.multiple(
            compare,
            git=git,
            LESSONS=[],
            additions=lambda *_: additions,
            contract_for=lambda *_: None,
            changed_lines=lambda *_: {"status": "N/A"},
            evaluate=lambda *_: {},
            corpora_retained=lambda *_: True,
            spending=lambda *_: [],
        ),
    ):
        return compare.compare("base", "head", "candidate", before, after)


def pair(*keys, path=MODULE):
    states = dict.fromkeys(keys, "passed")
    return (
        side("base", {**states, keys[0]: "failure"}, path),
        side("candidate", states, path),
    )


def test_parameterized_lesson_keeps_the_exact_failing_case():
    failed = CASE + "[/?utm_source=feed#notes]"
    before, after = pair(failed, CASE + "[]")
    result = report(before, after)
    assert result["lessons"]["story"] == "RED_TO_GREEN"
    assert result["red_to_green"] == [failed]
    assert result["gates"]["G05 regression"] == "PASS"


def test_standalone_case_still_proves_a_lesson():
    assert report(*pair(CASE))["gates"]["G05 regression"] == "PASS"


def test_missing_import_is_not_behavioral_proof():
    before, after = pair(CASE)
    before["assertion_failures"] = []
    assert report(before, after)["gates"]["G05 regression"] == "FAIL"


def test_same_name_on_two_classes_is_ambiguous():
    before, after = pair(CASE, "tests.test_story.TestOther::test_story")
    assert report(before, after)["gates"]["G05 regression"] == "FAIL"


def test_nested_class_uses_its_full_collected_identity():
    path = "tests/unit/test_story.py"
    key = "tests.unit.test_story.TestOuter.TestInner::test_story[ab::other]"
    before, after = pair(key, path=path)
    result = report(before, after, paths=[path])
    assert result["gates"]["G05 regression"] == "PASS"
    assert compare.selected(before["cases"], "other") == {}
    assert result["red_to_green"] == [key]
    history = {"run": {"pr": 1, "failed": [fingerprint(key)]}}
    assert feedback(history, after["cases"], 2, 3)["status"] == "PASS"
    assert feedback(history, {CASE: "passed"}, 2, 3)["status"] == "BLOCKED"


@pytest.mark.parametrize(
    "key",
    [
        "tests.test_story_long::test_story",
        "tests.test_story::test_story_extra",
        "tests.test_story::test_other[p::test_story[a]]",
        "tests.test_story::test_story[unfinished",
        "tests.test_story::test_story[x]extra",
        "governance.tests.test_story::test_story",
    ],
)
def test_unrelated_names_and_malformed_parameters_cannot_prove_a_fix(key):
    assert report(*pair(key))["gates"]["G05 regression"] == "FAIL"


@pytest.mark.parametrize(
    "change", ["lost", "added", "skipped", "error", "red", "all_green"]
)
def test_full_case_group_must_be_stable_and_repaired(change):
    failed = CASE + "[pending]"
    control = CASE + "[ready]"
    before, after = pair(failed, control)
    if change == "lost":
        del after["cases"][control]
    elif change == "added":
        after["cases"][CASE + "[new]"] = "passed"
    elif change in {"skipped", "error"}:
        before["cases"][control] = change
    elif change == "red":
        after["cases"][failed] = "failure"
    else:
        before["cases"][failed] = "passed"
    assert report(before, after)["gates"]["G05 regression"] == "FAIL"


@pytest.mark.parametrize(
    "change", ["existing", "missing", "moved", "different", "alias"]
)
def test_both_revisions_must_use_the_same_new_file(change):
    before, after = pair(CASE)
    if change == "missing":
        del before["case_files"]
    elif change == "moved":
        after["case_files"][CASE] = "tests/test_other.py"
    elif change == "different":
        after["inputs"][MODULE] = "changed"
    elif change == "alias":
        for obj in (before, after):
            obj["case_files"][CASE] = "tests.test_story.py"
    touched = [MODULE] if change == "existing" else []
    assert report(before, after, touched=touched)["gates"]["G05 regression"] == "FAIL"


def test_invalid_ledger_and_missing_case_report_safe_reasons():
    import report as renderer

    invalid = report(*pair(CASE), additions=[])
    assert invalid["gates"]["G05 regression"] == "FAIL"
    assert "order" in invalid["lesson_issue"]
    bad = report(*pair("tests.test_story::test_other[<untrusted>]"))
    assert "identical case IDs" in bad["lesson_issue"]
    bad.update(
        repo="org/repo",
        pr=1,
        run=2,
        decision="FAIL",
        review="ready",
        history={"status": "PASS"},
    )
    with patch.object(renderer, "LESSONS", []):
        text = renderer.render(bad)
    assert bad["lesson_issue"] in text
    assert "<untrusted>" not in text


@pytest.mark.parametrize(
    "message,valid",
    [
        ("assert 0 == 1", True),
        ("AssertionError: mismatched", True),
        ("Failed: DID NOT RAISE ValueError", True),
        ("Failed: DID NOT WARN", True),
        ("ModuleNotFoundError: missing dependency", False),
        ("ImportError: assert missing dependency", False),
        ("ValueError: no data", False),
        ("", False),
    ],
)
def test_measurement_captures_only_assertion_ids_and_origin(message, valid):
    xml = (
        f'<testcase classname="tests.test_story" name="test_story" file="{MODULE}">'
        f'<failure message="{message}"/></testcase>'
    )
    evidence = {}
    assert measure.cases(io.StringIO(xml), evidence=evidence) == {CASE: "failure"}
    assert evidence == {
        "case_files": {CASE: MODULE},
        "assertion_failures": [CASE] if valid else [],
    }
    with pytest.raises(ValueError, match="Duplicate testcase"):
        measure.cases(io.StringIO(f"<suite>{xml}{xml}</suite>"), evidence={})


def test_a_dotted_filename_cannot_borrow_a_sibling_modules_proof():
    path, sibling = "tests/unit.test_story.py", "tests/unit/test_story.py"
    before, after = pair("tests.unit.test_story::test_story", path=path)
    for side in (before, after):
        side["inputs"][sibling] = side["inputs"][path]
    result = report(before, after, paths=[path, sibling])
    assert result["gates"]["G05 regression"] == "FAIL"
