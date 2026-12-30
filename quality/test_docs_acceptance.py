"""A documentation receipt can omit only evaluations, never live verification."""

import copy
import hashlib
import io
import json
import sys
import types
import zipfile
from unittest.mock import Mock

import pytest

import archive
import enforce
import history
import recheck

BASE, HEAD, CANDIDATE, TREE = (char * 40 for char in "abcd")
REPO = "example/project"
RUN = dict(
    id=18,
    run_attempt=2,
    event="pull_request",
    conclusion="success",
    path=".github/workflows/quality.yml",
    head_repository={"full_name": REPO},
    head_sha=HEAD,
    pull_requests=[{"number": 8}],
    updated_at="2026-12-19T00:00:00Z",
)
GATES = (
    "G01 requirements",
    "G02 static",
    "G03 tests",
    "G04 evaluation",
    "G05 regression",
    "G06 security",
    "G07 review",
    "G08 evidence",
)


def evidence():
    report = dict(
        path="docs",
        ci=dict(run=30, attempt=1, artifact=70),
        repo=REPO,
        base=BASE,
        head=HEAD,
        candidate=CANDIDATE,
        tree=TREE,
        pr=8,
        run=18,
        attempt=2,
        policy=enforce.POLICY["version"],
        history=dict(status="PASS", escalate=False),
        scope=dict(owner_review=False),
        contract=None,
        decision="PASS",
        failed=[],
        red_to_green=[],
        counts=[{"passed": 2}],
        coverage=[],
        metrics={},
        hashes={},
        inputs={name + ".json": "e" * 64 for name in ("base", "candidate", "tests")},
        gates={g: "N/A" if g == "G04 evaluation" else "PASS" for g in GATES},
    )
    return report


def test_docs_receipt_is_distinct_and_can_refresh_only_review():
    report = evidence()
    report["gates"]["G07 review"] = "BLOCKED"
    record = history.receipt(report)
    assert record["path"] == "docs" and record["ci"] == report["ci"]
    assert recheck.refresh(report, record)
    assert record["gates"]["G04"] == "N/A"
    enforce.validate(report, record, RUN)
    for gate in GATES:
        if gate == "G07 review":
            continue
        blocked = copy.deepcopy(report)
        blocked["gates"][gate] = "FAIL"
        assert not recheck.refresh(blocked, record)


def test_no_ordinary_or_ambiguous_receipt_can_omit_evaluation():
    for change in (
        {"path": "other"},
        {"path": None},
        {"ci": {}},
        {"ci": {"run": True, "attempt": 1, "artifact": 7}},
    ):
        with pytest.raises(ValueError):
            history.receipt(dict(evidence(), **change))
    report = evidence()
    report["gates"]["G04 extra"] = "PASS"
    with pytest.raises(ValueError):
        history.receipt(report)
    with pytest.raises(ValueError):
        history.receipt(dict(report, path=None))
    del report["gates"]["G04 extra"]
    report["gates"]["G05 regression"] = "N/A"
    with pytest.raises(ValueError):
        history.receipt(report)


def test_docs_can_never_replace_cost_or_full_checks():
    report = evidence()
    record = history.receipt(report)
    with pytest.raises(ValueError):
        enforce.validate(report, record, RUN, protected=True)
    with pytest.raises(ValueError):
        enforce.validate(report, record, dict(RUN, event="workflow_dispatch"))
    for change in (
        {"path": None},
        {"counts": []},
        {"counts": [{"passed": 2, "failure": 1}]},
        {"metrics": {"ranker": [1, 1]}},
        {"digests": {"base.json": "e" * 64, "candidate.json": "e" * 64}},
    ):
        with pytest.raises(ValueError):
            enforce.validate(report, dict(record, **change), RUN)


def test_static_and_security_jobs_must_belong_to_this_run(monkeypatch):
    pr = dict(
        state="open",
        draft=False,
        mergeable=True,
        merge_commit_sha=CANDIDATE,
        base=dict(ref="main", sha=BASE),
        head=dict(sha=HEAD, repo=dict(full_name=REPO)),
    )
    jobs = [
        dict(
            name=name,
            run_id=18,
            head_sha=HEAD,
            run_attempt=2,
            status="completed",
            conclusion="success",
        )
        for name in ("security", "measure (base)", "measure (candidate)")
    ]
    record = dict(
        path="docs", pr=8, base=BASE, head=HEAD, candidate=CANDIDATE, run=18, attempt=2
    )

    def check(rows):
        responses = [pr, dict(total_count=len(rows), jobs=rows)]
        monkeypatch.setattr(enforce, "api", Mock(side_effect=responses))
        return enforce.current(record, REPO)

    monkeypatch.setattr(enforce, "review", Mock(return_value=("PASS", "ok")))
    assert check(jobs) == pr
    for rows in (
        jobs[:2],
        jobs + [jobs[1]],
        [*jobs[:2], dict(jobs[2], run_id=17)],
        [*jobs[:2], dict(jobs[2], conclusion="failure")],
        [*jobs[:2], dict(jobs[2], head_sha=BASE)],
    ):
        with pytest.raises(ValueError):
            check(rows)


def test_archive_binds_each_docs_measurement_to_its_digest_and_run(monkeypatch):
    report = evidence()
    names = ("base.json", "candidate.json", "tests.json")
    files = {name: json.dumps({"source": name}).encode() for name in names}
    report["inputs"] = {
        name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()
    }
    validate = Mock()
    monkeypatch.setitem(
        sys.modules, "docs_report", types.SimpleNamespace(validate_inputs=validate)
    )
    artifact = dict(name=f"quality-evidence-{CANDIDATE}-2", id=80, size_in_bytes=2000)
    monkeypatch.setattr(archive, "api", Mock(return_value={"artifacts": [artifact]}))

    def load(inputs, run=RUN):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as bundle:
            bundle.writestr("decision.json", json.dumps(report))
            for name, data in inputs.items():
                bundle.writestr(name, data)
        monkeypatch.setattr(
            archive.subprocess, "check_output", Mock(return_value=buf.getvalue())
        )
        return archive.load(run, REPO)

    assert load(files)[1]["ci"] == report["ci"]
    validate.assert_called_once_with(report, *[{"source": name} for name in names])
    for name in names:
        with pytest.raises(ValueError, match="digest"):
            load({**files, name: b"{}"})
        with pytest.raises(ValueError):
            load({k: v for k, v in files.items() if k != name})
    for change in (
        {"head_sha": BASE},
        {"event": "workflow_dispatch"},
        {"run_attempt": 3},
        {"pull_requests": [{"number": 20}]},
    ):
        with pytest.raises(ValueError):
            load(files, dict(RUN, **change))
    validate.side_effect = ValueError("wrong source")
    with pytest.raises(ValueError, match="wrong source"):
        load(files)


def test_documentation_claim_requires_matching_git_facts(monkeypatch):
    record = history.receipt(evidence())
    commit = dict(parents=[dict(sha=BASE), dict(sha=HEAD)], tree=dict(sha=TREE))
    monkeypatch.setattr(enforce, "api", Mock(return_value=commit))
    monkeypatch.setattr(
        enforce, "git", lambda *args: TREE if args[-1].endswith("^{tree}") else BASE
    )
    docs_paths = Mock(return_value=False)
    monkeypatch.setitem(
        sys.modules, "docs_scope", types.SimpleNamespace(docs_paths=docs_paths)
    )
    with pytest.raises(ValueError, match="documentation-only"):
        enforce.inspect_tree(record, None)
    docs_paths.assert_called_once_with(BASE, HEAD, enforce.git)
    docs_paths.reset_mock()
    commit["parents"].reverse()
    with pytest.raises(ValueError, match="tree mismatch"):
        enforce.inspect_tree(record, None)
    docs_paths.assert_not_called()


def test_docs_success_needs_live_ci_even_when_auto_merge_is_off(monkeypatch):
    report = evidence()
    record = dict(history.receipt(report), run=18, attempt=2)
    monkeypatch.setattr(enforce, "current", Mock(return_value={}))
    monkeypatch.setattr(enforce, "inspect_tree", Mock(return_value=False))
    monkeypatch.setattr(enforce, "merge_rules", Mock(return_value=[]))
    send = Mock()
    monkeypatch.setattr(enforce, "send", send)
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
    monkeypatch.setattr(
        enforce, "api", lambda path: RUN if path == "/actions/runs/18" else rules
    )
    verify = Mock(return_value=False)
    monkeypatch.setitem(
        sys.modules, "docs_report", types.SimpleNamespace(verify_ci=verify)
    )
    with pytest.raises(ValueError, match="Python tests"):
        enforce.enforce(report, record, RUN, REPO, "check")
    verify.assert_called_once_with(report, enforce.api)
    assert send.call_args.args[1]["state"] == "failure"
    verify.return_value = True
    enforce.enforce(report, record, RUN, REPO, "check")
    assert send.call_args.args[1]["state"] == "success"
    rules.clear()
    with pytest.raises(ValueError, match="strict"):
        enforce.enforce(report, record, RUN, REPO, "check")
