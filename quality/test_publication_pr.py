"""Only a current, data-only stage can request the normal PR checks."""

import json

import pytest

import publication
import publication_pr as publisher


def test_latest_healthy_check_must_belong_to_this_pr():
    pr = dict(number=7, base=dict(sha="a"), head=dict(sha="b"))
    good = dict(
        id=4,
        run_attempt=1,
        head_branch="stage",
        head_sha="b",
        event="pull_request",
        status="completed",
        conclusion="success",
        pull_requests=[pr],
    )

    def matched(*rows):
        return publisher.already_running(rows, "stage", 7, "a", "b")

    assert matched(good)
    assert matched(dict(good, status="queued", conclusion=None))
    for newer in (
        dict(good, id=5, conclusion="failure"),
        dict(good, run_attempt=2, conclusion="timed_out"),
        dict(good, id=7, pull_requests=[dict(pr, number=8)]),
        dict(good, id=8, pull_requests=[dict(pr, base=dict(sha="old"))]),
        dict(good, id=9, event="workflow_dispatch", pull_requests=[]),
    ):
        assert not matched(newer, good)


def test_only_the_expected_merge_tree_can_run_checks(monkeypatch):
    repo = dict(full_name="owner/digest")
    pr = dict(
        state="open",
        draft=False,
        merged=False,
        mergeable=True,
        head=dict(repo=repo, sha="head", ref="stage"),
        base=dict(repo=repo, sha="base", ref="main"),
        merge_commit_sha="merge",
    )
    commit = dict(parents=[dict(sha="base"), dict(sha="head")], tree=dict(sha="tree"))
    monkeypatch.setattr(publisher, "git", lambda *args: "tree")

    def check(live, candidate=commit):
        rows = {"/pulls/7": live, "/git/commits/merge": candidate}
        monkeypatch.setattr(publisher, "api", rows.__getitem__)
        return publisher.integration(7, "owner/digest", "stage", "base", "head")

    assert check(pr) == "merge"
    assert check(dict(pr, merged=True, state="closed")) is None
    for changed in (
        dict(pr, draft=True),
        dict(pr, state="closed"),
        dict(pr, base=dict(pr["base"], sha="other")),
        dict(pr, head=dict(pr["head"], ref="other")),
        dict(pr, head=dict(pr["head"], repo=dict(full_name="fork/digest"))),
        dict(pr, head=dict(pr["head"], sha="other")),
    ):
        with pytest.raises(ValueError):
            check(changed)
    with pytest.raises(ValueError):
        check(pr, dict(commit, tree=dict(sha="other")))
    with pytest.raises(ValueError):
        check(pr, dict(commit, parents=commit["parents"][::-1]))


def test_record_preserves_existing_history_and_newer_repairs(monkeypatch):
    day = "2026-12-26"
    previous = dict(local_date="2026-12-25", workflow_run_id="9", telegram_sent=True)
    receipt = dict(local_date=day, workflow_run_id="10", telegram_sent=False)
    docs = {
        "base:data/digests.json": dict(digests=[previous]),
        "base:data/schedule_state.json": dict(last_daily_date="2026-12-25"),
        "head:data/digests.json": dict(digests=[receipt, previous]),
        "head:data/schedule_state.json": dict(
            last_daily_date=day, last_daily_at=day + "T12:00:00-06:00"
        ),
    }
    paths = sorted(publication.DATA)

    def read(op, *args):
        if op == "diff":
            return "\0".join([*paths, ""])
        if op == "ls-tree":
            return "100644 blob file"
        if op == "show" and args[-1] == "head":
            return "base"
        return json.dumps(docs[args[-1]])

    monkeypatch.setattr(publication, "git", read)
    assert publication.inspect_record("base", "head", "10") == day
    for path, changed in (
        ("base:data/schedule_state.json", dict(last_daily_date="2026-12-27")),
        ("head:data/digests.json", dict(digests=[receipt])),
        (
            "head:data/digests.json",
            dict(digests=[dict(receipt, local_date="2026-12-25"), previous]),
        ),
        ("base:data/digests.json", dict(digests=[dict(previous, local_date=day)])),
    ):
        with monkeypatch.context() as patch:
            patch.setitem(docs, path, changed)
            with pytest.raises(ValueError):
                publication.inspect_record("base", "head", "10")
    paths.append("main.py")
    with pytest.raises(ValueError):
        publication.inspect_record("base", "head", "10")
