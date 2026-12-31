"""The owner hears before 07:30 that the last repair failed or never started."""

import importlib.util
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ALERT = ROOT / ".github/workflows/morning-recover-alert.yml"
# 07:10 in Chicago.
NOW = datetime(2027, 1, 4, 13, 10, tzinfo=timezone.utc)


def run(at="2027-01-04T12:30:20Z", conclusion="success", **changes):
    return {
        "created_at": at,
        "head_branch": "main",
        "display_title": "morning recover",
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "html_url": "https://github.com/o/r/actions/runs/1",
        **changes,
    }


@pytest.fixture
def check():
    def result(*runs, alerts=()):
        assert importlib.util.find_spec("src.morning_watch"), "The check is required"
        from src.morning_watch import check

        found = {"morning.yml": [*runs], "morning-recover-alert.yml": [*alerts]}
        return check(NOW, found.__getitem__)

    return result


def test_a_good_recovery_needs_no_alert(check):
    assert check(run()) == {"status": "ready", "alert": None}


@pytest.mark.parametrize(
    "runs",
    [
        [],
        [run("2027-01-03T12:30:20Z")],
        [run(display_title="morning collect")],
        [run(head_branch="other")],
        [run("2027-01-04T11:00:10Z")],
    ],
    ids=["none", "yesterday", "another stage", "another branch", "too early"],
)
def test_a_recovery_that_never_started_is_reported(check, runs):
    report = check(*runs)
    assert report["status"] == "never_started"
    assert "never started" in report["alert"]


@pytest.mark.parametrize(
    "conclusion, status",
    [("failure", "failed"), ("cancelled", "failed"), (None, "unfinished")],
)
def test_a_bad_or_unfinished_recovery_is_reported_with_its_run(
    check, conclusion, status
):
    report = check(run(conclusion=conclusion))
    assert report["status"] == status
    assert report["alert"].endswith("Run: https://github.com/o/r/actions/runs/1")


def test_the_latest_recovery_decides(check):
    first, second = "2027-01-04T12:30:20Z", "2027-01-04T12:50:00Z"
    assert check(run(first, "failure"), run(second))["status"] == "ready"
    assert check(run(first), run(second, "failure"))["status"] == "failed"


def test_one_failure_gives_one_alert(check):
    failed = run(conclusion="failure")
    sent = check(failed, alerts=[run()])
    assert sent["alert"] is None and sent["already_alerted"] is True
    # An alert that failed, or yesterday's, does not count.
    for other in (run(conclusion="failure"), run("2027-01-03T12:40:00Z")):
        assert check(failed, alerts=[other])["alert"]


def test_nothing_is_expected_while_another_sender_is_selected(check):
    report = check(run(conclusion="skipped"))
    assert report == {"status": "sender_inactive", "alert": None}


def test_unreadable_runs_are_never_good_news(check, monkeypatch, capsys):
    check(run())
    from src import morning_watch

    def refuse(*_, **__):
        raise OSError("gh is missing")

    monkeypatch.setattr(morning_watch.subprocess, "run", refuse)
    assert morning_watch.main() == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "unknown" and "can't tell" in report["alert"]


def test_the_command_reads_both_workflows(check, monkeypatch, capsys):
    check(run())
    from types import SimpleNamespace

    from src import morning_watch

    asked = []

    def reply(command, **_):
        asked.append(command[-1])
        return SimpleNamespace(stdout=json.dumps({"workflow_runs": []}))

    monkeypatch.setattr(morning_watch.subprocess, "run", reply)
    assert morning_watch.main() == 1
    assert json.loads(capsys.readouterr().out)["status"] == "never_started"
    assert asked[0].endswith("/workflows/morning.yml/runs?per_page=50")


def test_a_failed_recovery_starts_the_alert_job():
    assert ALERT.is_file(), "The recovery alert is required"
    text = ALERT.read_text(encoding="utf-8")
    assert 'workflows: ["Morning digest"]\n    types: [completed]' in text
    morning = (ROOT / ".github/workflows/morning.yml").read_text(encoding="utf-8")
    assert "\nrun-name: 'morning ${{ inputs.stage }}'\n" in morning
    condition = re.search(r"    if: >-\n((?:      .+\n)+)", text)[1]
    for needed in (
        "vars.DIGEST_ACTIVE_SENDER == 'morning'",
        "display_title == 'morning recover'",
        "event == 'workflow_dispatch'",
        "head_branch == 'main'",
        "head_repository.full_name == 'vickey-kapoor/Applied-AI-Dev-Digest'",
        '["failure","cancelled","timed_out","startup_failure"]',
    ):
        assert needed in condition
    assert "||" not in condition


def test_the_alert_command_sends_its_text(monkeypatch):
    import runpy

    from src import owner_alert

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "7")
    monkeypatch.delenv("ALERT_TEXT", raising=False)
    with pytest.raises(RuntimeError, match="between 1 and"):
        runpy.run_path(owner_alert.__file__, run_name="__main__")
