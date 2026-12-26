"""Reproduce the copied Actions jobs from run 51881332269, attempt 2."""

from unittest.mock import patch

import pytest

import report


def measurement(side, attempt=1):
    return dict(
        name=f"measure ({side})",
        run_id=51881332269,
        head_sha="6971cb98ae17ddc9643915bed9fc819f167d1844",
        run_attempt=attempt,
        status="completed",
        conclusion="success",
        runner_id=1000061736,
        created_at="2026-12-26T02:03:35Z",
        started_at="2026-12-26T02:03:42Z",
        completed_at="2026-12-26T02:04:47Z",
    )


def copied(job, attempt=2):
    return dict(job, run_attempt=attempt, created_at="2026-12-26T02:24:01Z")


@pytest.fixture
def history(monkeypatch):
    base = measurement("base")
    monkeypatch.setenv("GITHUB_RUN_ID", str(base["run_id"]))
    monkeypatch.setenv("HEAD_SHA", base["head_sha"])
    with patch("report.api") as api:
        yield api


def test_copied_measurements_use_original_artifacts(history):
    originals = [measurement("base"), measurement("candidate")]
    latest = [copied(job) for job in originals]
    history.return_value = dict(total_count=4, jobs=originals + latest)
    assert report.producers(latest, 2) == {"base": 1, "candidate": 1}
    history.assert_called_once_with(
        "/actions/runs/51881332269/jobs?filter=all&per_page=100"
    )


def test_only_the_copied_side_uses_its_original(history):
    base = measurement("base")
    latest = [copied(base, 3), measurement("candidate", 3)]
    history.return_value = dict(total_count=4, jobs=[base, copied(base), *latest])
    assert report.producers(latest, 3) == {"base": 1, "candidate": 3}


def test_fresh_measurements_skip_history(history):
    jobs = [measurement("base", 2), measurement("candidate", 2)]
    assert report.producers(jobs, 2) == {"base": 2, "candidate": 2}
    history.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        dict(head_sha="old"),
        dict(run_id=1),
        dict(name="measure (candidate)"),
        dict(conclusion="failure"),
        dict(status="in_progress"),
        dict(run_attempt=3),
        dict(runner_id=1),
        dict(started_at="2026-12-26T02:03:41Z"),
        dict(completed_at="2026-12-26T02:04:46Z"),
    ],
)
def test_wrong_original_is_rejected(history, change):
    base = measurement("base")
    latest = [copied(base), measurement("candidate", 2)]
    history.return_value = dict(total_count=3, jobs=[dict(base, **change), *latest])
    with pytest.raises(ValueError):
        report.producers(latest, 2)


def test_missing_or_ambiguous_origins_fail_closed(history):
    base = measurement("base")
    latest = [copied(base), measurement("candidate", 2)]
    for jobs, total in ((latest, 2), ([base, *latest], 4), ([base, base, *latest], 4)):
        history.return_value = dict(total_count=total, jobs=jobs)
        with pytest.raises(ValueError):
            report.producers(latest, 2)


@pytest.mark.parametrize(
    "change", [dict(head_sha="old"), dict(run_id=1), dict(status="queued")]
)
def test_copy_must_belong_to_current_execution(history, change):
    base = dict(measurement("base"), **change)
    latest = [copied(base), measurement("candidate", 2)]
    history.return_value = dict(total_count=3, jobs=[base, *latest])
    with pytest.raises(ValueError):
        report.producers(latest, 2)
