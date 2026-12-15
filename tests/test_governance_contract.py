"""Exercise the six governance requirements under the frozen pytest harness.

These integration checks share contract names with the governance unit tests.
The base reporter runs this file on both revisions. The new reporter also
checks each matching unit test, using its separate fully qualified case ID.
"""
from inspect import signature
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def quality_path(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "quality"))


def test_policy_evidence(tmp_path):
    from compare import replay
    from measure import cases

    xml = tmp_path / "cases.xml"
    xml.write_text('<testsuite><testcase classname="review" name="approval"/></testsuite>')
    results = {"governance." + key: state for key, state in cases(xml).items()}
    assert replay({}, results, "approval") == "BLOCKED"
    assert "governance" in signature(replay).parameters
    assert replay({}, results, "approval", governance=True) == "PASS"
    assert replay(results, {}, "approval", governance=True) == "BLOCKED"


def test_publication_scope():
    from publication import validate

    state = {"last_daily_date": "2026-12-15", "last_daily_at": "2026-12-15T12:00:00-06:00"}
    receipt = {"digests": [{"workflow_run_id": "41", "telegram_sent": False}]}
    paths = ["data/digests.json", "data/schedule_state.json"]
    validate(paths, receipt, state, "41")
    with pytest.raises(ValueError):
        validate(paths + ["quality/report.py"], receipt, state, "41")
    with pytest.raises(ValueError):
        validate(paths, receipt, state, "42")


def test_merge_guards():
    from enforce import strict

    checks = [{"context": name, "integration_id": 15368} for name in ("verified-quality", "Python tests")]
    params = {"strict_required_status_checks_policy": True, "required_status_checks": checks}
    rules = [{"type": "required_status_checks", "parameters": params}]
    assert strict(rules)
    checks[0]["integration_id"] = 1
    assert not strict(rules)
    checks.pop(0)
    assert not strict(rules)


def test_third_failure():
    from history import feedback

    rows = {sha: {"head": sha, "pr": 4, "failed": [], "gates": {"G03": "FAIL"}}
            for sha in ("a", "b")}
    rows["retry"] = rows["b"]
    assert feedback(rows, {}, 4, 3)["status"] == "PASS"
    assert {"head", "gates"} <= signature(feedback).parameters.keys()
    current = feedback(rows, {}, 4, 3, head="c", gates={"G03": "FAIL"})
    assert current["escalate"] and current["status"] == "BLOCKED"
    assert current["failed_heads"] == 3


def test_effective_reviews():
    from report import review

    owner = {"type": "User", "login": "owner"}
    pr = {"base": {"sha": "base", "repo": {"owner": owner}},
          "head": {"sha": "head"}, "state": "open", "user": {"login": "author"}}
    request = {"user": owner, "commit_id": "old", "state": "CHANGES_REQUESTED"}
    approval = {"user": owner, "commit_id": "head", "state": "APPROVED", "html_url": "review"}
    for reviews, expected in [([request, approval], "PASS"), ([approval, request], "BLOCKED"),
                              ([approval, dict(approval, state="DISMISSED")], "BLOCKED")]:
        with patch("report.api", side_effect=[pr, reviews, []]):
            assert review(4, "head", "base")[0] == expected


def test_partial_rerun():
    import report

    jobs = [{"name": f"measure ({side})", "run_attempt": n, "conclusion": "success"}
            for side, n in (("base", 1), ("candidate", 3))]
    assert callable(getattr(report, "producers", None))
    assert report.producers(jobs, 3) == {"base": 1, "candidate": 3}
    for invalid in (jobs[:1], jobs + jobs[:1], [jobs[0], dict(jobs[1], run_attempt=4)]):
        with pytest.raises(ValueError):
            report.producers(invalid, 3)
