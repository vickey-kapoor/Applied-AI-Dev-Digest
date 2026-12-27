"""Read staged outcomes from a real, throwaway git remote."""

import importlib
import subprocess

import pytest

TODAY = "2026-12-25"
MODULE = "src.staged_record"  # imported per test so a missing module is a failure


def _git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def stage(tmp_path, monkeypatch):
    """Return a function that stages a schedule state; run from a clone."""
    origin, writer, runner = (tmp_path / n for n in ("origin.git", "writer", "runner"))
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(writer))
    state = writer / "data/schedule_state.json"
    state.parent.mkdir()

    def write(ref, text):
        state.write_text(text)
        _git(writer, "add", "-A")
        _git(writer, "commit", "-q", "-m", ref)
        _git(writer, "push", "-q", "origin", f"HEAD:refs/heads/{ref}")

    write("main", "{}")
    _git(tmp_path, "clone", "-q", str(origin), str(runner))
    monkeypatch.chdir(runner)
    return write


def test_no_staging_branch_means_no_outcome(stage):
    assert importlib.import_module(MODULE).staged_for(TODAY) is None


def test_todays_record_is_found_among_older_ones(stage):
    stage("digest-stage/1-old", '{"last_daily_date": "2026-12-20"}')
    stage("digest-stage/2-new", f'{{"last_daily_date": "{TODAY}"}}')
    module = importlib.import_module(MODULE)
    assert module.staged_for(TODAY) == "digest-stage/2-new"


def test_another_days_record_is_ignored(stage):
    stage("digest-stage/1-old", '{"last_daily_date": "2026-12-20"}')
    assert importlib.import_module(MODULE).staged_for(TODAY) is None


def test_an_unreadable_record_stops_the_run(stage):
    stage("digest-stage/1-bad", "{")
    module = importlib.import_module(MODULE)
    with pytest.raises(ValueError):
        module.staged_for(TODAY)


def test_an_unreachable_remote_stops_the_run(stage):
    _git(".", "remote", "set-url", "origin", "missing.git")
    module = importlib.import_module(MODULE)
    with pytest.raises(subprocess.CalledProcessError):
        module.staged_for(TODAY)


@pytest.mark.parametrize("staged", [True, False])
def test_stdout_carries_only_the_decision(stage, capsys, staged):
    """The workflow captures stdout, so the warning belongs on stderr."""
    module = importlib.import_module(MODULE)
    if staged:
        today = module.now_local().date().isoformat()
        stage("digest-stage/7-abc", f'{{"last_daily_date": "{today}"}}')
    assert module.main() == 0
    captured = capsys.readouterr()
    assert captured.out == ("true\n" if staged else "false\n")
    assert ("::warning::" in captured.err) is staged
    assert ("digest-stage/7-abc" in captured.err) is staged


def test_previous_unpublished_day_pauses_until_reconciliation(stage):
    module = importlib.import_module(MODULE)
    stage("main", '{"last_daily_date":"2026-12-23"}')
    _git(".", "pull", "--ff-only", "origin", "main")
    stage("digest-stage/1-old", '{"last_daily_date":"2026-12-24"}')
    assert module.staged_for(TODAY) == "digest-stage/1-old"
    # A separate, reviewed reconciliation covers the pending date. The
    # original staging branch may still be on the remote after a squash.
    stage("main", '{"last_daily_date":"2026-12-24","reconciled":true}')
    _git(".", "fetch", "origin")
    _git(".", "merge", "--ff-only", "origin/main")
    assert module.staged_for(TODAY) is None
    with pytest.raises(ValueError, match="later day"):
        module.staged_for("2026-12-23")


def test_accepted_same_day_stage_allows_retry_only_for_matching_run(stage):
    module = importlib.import_module(MODULE)
    stage("digest-stage/12-copy", '{"last_daily_date":"2026-12-25"}')
    _git(".", "fetch", "origin")
    _git(".", "merge", "--ff-only", "origin/digest-stage/12-copy")
    from pathlib import Path

    history = Path("data/digests.json")
    for run, answer in [("12", None), ("21", "digest-stage/12-copy")]:
        history.write_text('{"digests":[{"workflow_run_id":"' + run + '"}]}')
        _git(".", "add", "data/digests.json")
        _git(".", "commit", "-m", "receipt " + run)
        assert module.staged_for(TODAY) == answer


def test_complete_stage_blocks_bootstrap_across_midnight(stage):
    stage(
        "digest-stage/11-old",
        '{"last_daily_date":"2026-12-24","last_daily_at":"2026-12-24T12:00:00-06:00"}',
    )
    assert importlib.import_module(MODULE).staged_for(TODAY) == "digest-stage/11-old"
