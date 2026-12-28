"""Publication goes through a reviewed data PR even when pushes are forbidden."""

import re

import pytest

from tests.test_live_ledger_durability import WORKFLOW, World


def protected(tmp_path):
    world = World(tmp_path)
    hook = world.origin / "hooks/update"
    hook.write_text(
        '#!/bin/sh\nif [ "$1" = refs/heads/main ]; then\n'
        "  echo rejected >> direct-pushes\n  exit 1\nfi\n"
    )
    hook.chmod(0o700)
    return world


@pytest.mark.parametrize("outcome", ["sent", "abstained"])
def test_protected_publication_requests_review_without_retrying_delivery(
    tmp_path, outcome
):
    world = protected(tmp_path)
    assert world.run("23", outcome) is None
    assert not (world.origin / "direct-pushes").exists()
    (stage,) = world.staged()
    assert world.records(stage) == ["23"]
    assert world.records() == []
    assert world.run("24", "sent") is None
    assert world.run("25", "sent", force="true") is None
    assert world.count("ranked") == 1
    assert world.count("messages") == int(outcome == "sent")
    assert world.requests() == ["pulls", "ci.yml", "quality.yml"]
    retry = world.retry_publication("23")
    assert retry.returncode == 0, retry.stderr
    assert world.requests() == ["pulls", "ci.yml", "quality.yml"]
    world.accept()
    assert world.records() == ["23"]


def test_only_the_publication_job_can_open_a_pr_or_start_checks():
    workflow = WORKFLOW.read_text()
    assert "statuses: write" not in workflow
    sender, publishing = workflow.split("\n  publish:\n")
    assert "actions: write" not in sender and "pull-requests: write" not in sender
    assert "needs: send-news" in publishing
    assert "github.ref == 'refs/heads/main'" in publishing
    assert "ref: refs/heads/main" in publishing
    assert "persist-credentials: false" in publishing
    assert "contents: read" in publishing and "contents: write" not in publishing
    # The one secret it may hold opens the PR as the owner, so checks can start.
    held = set(re.findall(r"\bsecrets\b[.\w]*", publishing))
    assert held <= {"secrets.MERGE_TOKEN"} and "MERGE_TOKEN" not in sender
    assert not held or "    environment: merge-automation\n" in publishing
    assert "python main.py" not in publishing
    assert "quality/publication_pr.py" in publishing


def test_denied_pr_creation_leaves_a_recoverable_data_branch(tmp_path):
    world = protected(tmp_path)
    (tmp_path / "forbid-pr").touch()
    assert world.run("12", "abstained") == "Request reviewed publication"
    (stage,) = world.staged()
    assert world.records(stage) == ["12"]
    assert f"/compare/main...{stage}" in (tmp_path / "summary").read_text()
    assert world.run("13", "sent") is None
    assert world.count("ranked") == 1 and world.count("messages") == 0
    assert world.records() == []


def test_newer_main_requires_reconciliation_without_losing_the_stage(tmp_path):
    world = World(tmp_path)
    (tmp_path / "forbid-pr").touch()
    assert world.run("18", "sent") == "Request reviewed publication"
    (world.seed / "new.md").write_text("independent change")
    world.merge("advance main")
    (tmp_path / "forbid-pr").unlink()
    retry = world.retry_publication("18")
    assert retry.returncode != 0
    assert "fresh data-only PR" in (tmp_path / "summary").read_text()
    assert not (tmp_path / "requests").exists()
    assert [world.records(ref) for ref in world.staged()] == [["18"]]
    assert world.count("messages") == world.count("ranked") == 1
