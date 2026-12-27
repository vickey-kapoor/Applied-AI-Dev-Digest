"""Exercise the read-only CI to Quality handoff, including rejected evidence."""

from hashlib import sha256
import io
import json
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

import docs_report
import docs_scope
import history
import report as reporter
from measure import documentation
from report import blocking, render

BASE, HEAD, CANDIDATE = (c * 40 for c in "abc")
REPO = "local/example"


def test_scope_requires_a_shared_ci_event_and_both_pinned_revisions(monkeypatch):
    workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
    ci, quality = [
        (workflows / f"{name}.yml").read_text() for name in ("ci", "quality")
    ]
    (guard,) = [line for line in ci.splitlines() if "  DOCS_ELIGIBLE:" in line]
    assert guard in quality and "github.event.action != 'ready_for_review'" in guard
    assert "!github.event.pull_request.draft" in guard and "base.ref == 'main'" in guard
    assert "head.repo.full_name == github.repository" in guard
    assert 'git cat-file -e "$BASE:quality/docs_report.py"' in ci
    assert (
        'git archive "$BASE" quality' in ci
        and 'pip install -r "$RUNNER_TEMP/policy/quality/tools.txt"' in ci
    )
    assert "if: steps.scope.outputs.docs != 'true'\n        run: pytest" in ci
    assert "docs-tests-${{ github.sha }}-${{ github.run_attempt }}" in ci
    monkeypatch.setattr(
        docs_scope, "docs_only", lambda *args: args[:3] == (BASE, HEAD, CANDIDATE)
    )
    for key, value in dict(
        BASE=BASE,
        CANDIDATE=CANDIDATE,
        HEAD_SHA=HEAD,
        DOCS_ELIGIBLE="true",
        GITHUB_EVENT_NAME="pull_request",
    ).items():
        monkeypatch.setenv(key, value)
    assert documentation(BASE, CANDIDATE)
    assert not documentation(HEAD, CANDIDATE)
    assert not documentation(BASE, HEAD)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    assert not documentation(BASE, CANDIDATE)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("DOCS_ELIGIBLE")
    assert not documentation(BASE, CANDIDATE)


def proof():
    identity = dict(
        path="docs",
        repo=REPO,
        pr=7,
        head=HEAD,
        base=BASE,
        candidate=CANDIDATE,
        tree="d" * 40,
    )
    tests = dict(**identity, run=18, attempt=2, cases={"tests.a::test_a": "passed"})
    report = dict(
        **identity, ci=dict(run=18, attempt=2, artifact=32), counts=[{"passed": 1}]
    )
    return report, tests


def test_ci_job_artifact_and_freshness(monkeypatch):
    report, _ = proof()
    report["inputs"] = {"tests.json": sha256(b"tests").hexdigest()}
    stream = io.BytesIO()
    with ZipFile(stream, "w") as bundle:
        bundle.writestr("tests.json", b"tests")
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setattr(
        docs_report.subprocess, "check_output", Mock(return_value=stream.getvalue())
    )
    pr = dict(number=7, head={"sha": HEAD}, base={"sha": BASE, "ref": "main"})
    run = dict(
        id=18,
        event="pull_request",
        path=".github/workflows/ci.yml",
        head_repository=dict(full_name=REPO),
        pull_requests=[pr],
        status="completed",
        conclusion="success",
        head_sha=HEAD,
        run_attempt=2,
    )
    job = dict(
        run_id=18,
        name="Python tests",
        status="completed",
        conclusion="success",
        head_sha=HEAD,
        run_attempt=2,
    )
    artifact = dict(
        id=32, name=f"docs-tests-{CANDIDATE}-2", expired=False, size_in_bytes=110
    )

    def verify(runs=None, jobs=None, items=None):
        rows = [run] if runs is None else runs
        api = Mock(
            side_effect=[
                dict(workflow_runs=rows, total_count=len(rows)),
                dict(jobs=[job] if jobs is None else jobs),
                dict(artifacts=[artifact] if items is None else items),
            ]
        )
        return docs_report.verify_ci(report, api)

    assert verify()
    assert not verify(runs=[])
    assert not verify(runs=[dict(run, pull_requests=[])])
    assert not verify(runs=[run, dict(run, id=19, pull_requests=[])])
    assert not verify(runs=[run, dict(run, id=19, status="in_progress")])
    assert not verify(runs=[dict(run, run_attempt=3)])
    assert not verify(runs=[dict(run, conclusion="cancelled")])
    assert not verify(jobs=[])
    assert not verify(jobs=[dict(job, head_sha=BASE)])
    assert not verify(jobs=[job, job])
    assert not verify(items=[])
    assert not verify(items=[dict(artifact, expired=True)])
    assert not verify(items=[dict(artifact, name=f"docs-tests-{HEAD}-2")])
    assert not verify(items=[dict(artifact, id=31)])
    report["inputs"]["tests.json"] = "0" * 64
    assert not verify()


def static_pair():
    a = dict(
        path="docs",
        revision=BASE,
        base=BASE,
        candidate=CANDIDATE,
        python="3.11",
        platform="Linux",
        inputs={"tests/a.py": "a"},
        packages={"pytest": "9"},
        static=dict(lint=[], format=[], types=[]),
        commands=[
            dict(argv=[tool], code=0) for tool in ("pip", "ruff", "ruff", "mypy")
        ],
    )
    return a, dict(a, revision=CANDIDATE)


def test_docs_validation_and_summary_are_single_run_only(monkeypatch):
    report, tests = proof()
    monkeypatch.setattr(docs_report, "LESSONS", [dict(test="test_a", area="selection")])
    a, b = static_pair()
    docs_report.validate_inputs(report, a, b, tests)
    for wrong in (
        dict(tests, base=HEAD),
        dict(tests, attempt=3),
        dict(tests, cases={"tests.a::test_a": "skipped"}),
        dict(tests, cases={"tests.a::test_b": "passed"}),
    ):
        with pytest.raises(ValueError):
            docs_report.validate_inputs(report, a, b, wrong)
    for wrong in (
        dict(b, static=dict(a["static"], types=["error"])),
        dict(b, commands=[]),
        dict(b, inputs={}),
    ):
        with pytest.raises(ValueError):
            docs_report.validate_inputs(report, a, wrong, tests)
    report.update(
        review="OK",
        decision="PASS",
        gates={"G04 evaluation": "N/A", "G07 review": "PASS"},
    )
    assert not blocking(report) and blocking(dict(report, path="full"))
    text = render(report)
    assert (
        "G04 evaluation | N/A" in text
        and "Coverage and offline evaluations were not run" in text
    )
    assert "Blocking gates" not in text and "0.00%" not in text


def test_assemble_bound_docs_results_and_replay_prior_failures(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for key, value in dict(
        BASE=BASE,
        HEAD_SHA=HEAD,
        CANDIDATE=CANDIDATE,
        PR_NUMBER="7",
        GITHUB_REPOSITORY=REPO,
        SECURITY_RESULT="success",
        GITHUB_RUN_ID="24",
        GITHUB_RUN_ATTEMPT="1",
    ).items():
        monkeypatch.setenv(key, value)
    report, tests = proof()
    folder = tmp_path / "proof"
    folder.mkdir()
    for name, side in zip(("base", "candidate"), static_pair()):
        (folder / f"{name}.json").write_text(json.dumps(side))
    data = json.dumps(tests).encode()
    monkeypatch.setattr(docs_report, "LESSONS", [dict(test="test_a", area="selection")])
    monkeypatch.setattr(docs_report, "documentation", lambda *args: True)
    monkeypatch.setattr(docs_report, "git", lambda *args: tests["tree"])
    monkeypatch.setattr(docs_report, "_tests", lambda *args: (report["ci"], data))
    monkeypatch.setattr(reporter, "await_review", lambda *args: ("PASS", "reviewed"))
    failed = [history.fingerprint("tests.a::test_a")]
    monkeypatch.setattr(
        reporter, "previous", lambda: {"prior": dict(pr=1, failed=failed)}
    )
    reporter.main()
    accepted = json.loads((folder / "decision.json").read_bytes())
    assert (folder / "tests.json").read_bytes() == data
    assert accepted["inputs"]["tests.json"] == sha256(data).hexdigest()
    assert accepted["decision"] == "PASS" and accepted["counts"] == [{"passed": 1}]
    assert history.receipt(accepted)["gates"]["G04"] == "N/A"
    failed.append(history.fingerprint("tests.a::test_missing"))
    reporter.main()
    assert json.loads((folder / "decision.json").read_bytes())["decision"] == "BLOCKED"
    monkeypatch.setattr(docs_report, "time", Mock(monotonic=Mock(side_effect=[0, 601])))
    with pytest.raises(ValueError, match="CI evidence unavailable"):
        reporter.main()
    monkeypatch.setattr(docs_report, "documentation", lambda *args: False)
    with pytest.raises(ValueError, match="Unproven"):
        reporter.main()


def test_late_ci_stays_eligible_until_ci_timeout(monkeypatch, tmp_path):
    report, tests = proof()
    monkeypatch.setenv("HEAD_SHA", HEAD)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setattr(docs_report, "LESSONS", [dict(test="test_a", area="selection")])
    monkeypatch.setattr(docs_report, "documentation", lambda *args: True)
    monkeypatch.setattr(docs_report, "git", lambda *args: tests["tree"])
    clock = Mock(monotonic=Mock(side_effect=[0, 0, 240]))
    monkeypatch.setattr(docs_report, "time", clock)
    data = json.dumps(tests).encode()
    monkeypatch.setattr(
        docs_report, "_tests", Mock(side_effect=[None, (report["ci"], data)])
    )
    try:
        result, cases = docs_report.assemble(
            BASE, HEAD, CANDIDATE, 7, *static_pair(), tmp_path, None
        )
    except ValueError:
        result, cases = {}, {}
    assert cases == tests["cases"] and result["ci"] == report["ci"]
    clock.sleep.assert_called_once()
