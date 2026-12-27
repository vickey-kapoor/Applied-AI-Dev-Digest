"""Automated branch updates and record PRs start their own checks."""

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import yaml

import publication_pr
import recheck

HEAD, MAIN = "a" * 40, "b" * 40
PR = dict(number=7, base=dict(sha=MAIN), head=dict(sha=HEAD, ref="topic"))
WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


class GitHub:
    """Records which token made each call. Refuses the owner's when told to."""

    def __init__(self, refuse=False):
        self.refuse, self.calls = refuse, []

    def __call__(self, command, env=None, **options):
        token = (env or os.environ).get("GH_TOKEN")
        self.calls.append((token, command[-1]))
        if self.refuse and token == "owner":
            raise subprocess.CalledProcessError(
                1, command, stderr=b"HTTP 401: Bad credentials"
            )
        return subprocess.CompletedProcess(command, 0, stdout=b'{"number": 7}')


def update(github, **env):
    with (
        patch.dict(os.environ, dict(GH_TOKEN="actions", **env)),
        patch("recheck.git", return_value=MAIN),
        patch("recheck.spending", return_value=[]),
        patch("recheck.subprocess.run", github),
        patch("recheck.start", return_value=True) as start,
    ):
        assert recheck.update(PR, "org/repo", MAIN) == "updated"
    return [token for token, _ in github.calls], start.called


def test_owner_updates_start_checks_without_a_dispatch(capsys):
    assert update(GitHub(), MERGE_TOKEN="owner") == (["owner"], False)
    assert update(GitHub(), MERGE_TOKEN="") == (["actions"], True)
    assert capsys.readouterr().out == ""
    # An expired token must not stop updates. The log has to say so.
    assert update(GitHub(refuse=True), MERGE_TOKEN="owner") == (
        ["owner", "actions"],
        True,
    )
    out = capsys.readouterr().out
    assert "::warning::MERGE_TOKEN was refused" in out and "401" in out


def test_record_pr_is_opened_by_the_owner():
    for refuse, expected in ((False, ["owner"]), (True, ["owner", "actions"])):
        github = GitHub(refuse)
        with (
            patch.dict(os.environ, GH_TOKEN="actions", MERGE_TOKEN="owner"),
            patch("publication_pr.api", return_value=[]),
            patch("recheck.subprocess.run", github),
        ):
            assert publication_pr.request("org/repo", "stage", "2026-12-28") == 7
        assert [token for token, _ in github.calls] == expected


def sweep(tmp_path, inputs, result, **api):
    event = tmp_path / "event.json"
    event.write_text(json.dumps(dict(inputs=inputs)))
    env = dict(GITHUB_EVENT_PATH=str(event), GITHUB_REPOSITORY="org/repo")
    with (
        patch.dict(os.environ, env),
        patch("recheck.git", return_value=MAIN),
        patch("recheck.api", **api),
        patch("recheck.time.sleep") as sleep,
        patch("recheck.recheck", return_value=result) as check,
        patch("recheck.dispatch") as dispatch,
    ):
        recheck.main()
    return check, dispatch, sleep


def test_sweep_waits_for_the_run_that_asked_for_it(tmp_path):
    rows = [dict(status="in_progress"), dict(status="completed"), [dict(number=7)]]
    check, _, sleep = sweep(tmp_path, dict(run="5"), "accepted", side_effect=rows)
    assert sleep.call_count == 1 and check.call_count == 1


def test_an_approved_stale_pr_is_handed_to_the_sweep(tmp_path):
    for result, handed in (
        (recheck.TURN, True),
        (recheck.UNKNOWN, True),
        ("accepted", False),
    ):
        check, dispatch, _ = sweep(tmp_path, dict(pr="7", head=HEAD), result)
        assert check.call_args.kwargs["may_update"] is False
        assert dispatch.called is handed
    sweep(tmp_path, dict(pr="7", head=HEAD), recheck.TURN)[1].assert_called_once_with(
        "org/repo", "recheck-quality.yml", dict(ref="main")
    )


def test_only_trusted_jobs_can_read_the_token():
    holders = {
        p.name
        for p in WORKFLOWS.glob("*.yml")
        if "secrets.MERGE_TOKEN" in p.read_text()
    }
    assert "recheck-quality.yml" in holders and holders <= {
        "recheck-quality.yml",
        "daily-news.yml",
    }
    for name in holders:
        assert "    environment: merge-automation\n" in (WORKFLOWS / name).read_text()


def test_dispatched_evidence_and_late_reviews_start_the_sweep():
    quality = (WORKFLOWS / "quality.yml").read_text().split("\n  sweep:\n")[1]
    assert (
        "needs: report" in quality
        and "!cancelled() && github.event_name == 'workflow_dispatch'" in quality
    )
    assert (
        "recheck-quality.yml/dispatches" in quality
        and "inputs[run]=$GITHUB_RUN_ID" in quality
    )
    assert "continue-on-error: true" in quality
    late = (WORKFLOWS / "review-finished.yml").read_text()
    assert "comment.user.login == 'chatgpt-codex-connector[bot]'" in late
    condition = yaml.safe_load(late)["jobs"]["sweep"]["if"]
    assert "\n" not in condition
    # The state is JSON, so either spacing is valid.
    assert '"status":"completed"' in condition and '"status": "completed"' in condition
    assert "checkout" not in late and "recheck-quality.yml/dispatches" in late
