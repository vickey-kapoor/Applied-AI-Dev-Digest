"""One unreadable article must not discard the readable ones from its source."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from src import (
    collection_runner,
    collection_store,
    kv_client,
    shadow_live_review,
    source_collection,
)
from src.collect_digest import collect_digest, collection_run_id
from src.collection_schedule import expected_collection_slots
from src.daily_snapshot import freeze_from_collection_runs
from src.phase4_schedule import TIMES
from src.shadow_rehearsal import _MemoryRedis
from src.source_collection import SourceItem, SourcePage

NOW = datetime(2026, 12, 18, 11, tzinfo=timezone.utc)
GOOD, BAD = "https://example.org/good", "https://example.org/unreadable"


@pytest.fixture
def unreadable(monkeypatch):
    """The URLs that currently fail. Tests edit the set to heal a page."""
    failing = {BAD}
    monkeypatch.setattr(kv_client, "_kv_request", _MemoryRedis().request)
    monkeypatch.setattr(collection_runner, "_now", lambda: NOW)
    monkeypatch.setattr(
        source_collection,
        "fetch_article_with_provenance",
        lambda url, **_: ("", "none")
        if url in failing
        else (f"Text of {url}", "direct"),
    )
    return failing


def adapter(*urls, published=NOW - timedelta(hours=2)):
    return lambda start, cursor: SourcePage(
        tuple(SourceItem(url, published) for url in urls), "next"
    )


def run(*urls, **kwargs):
    manifest = collection_runner.run_collection(
        "offline", "run", NOW, {"feed": adapter(*urls, **kwargs)}
    )
    return manifest, manifest["observations"]["feed"]


def test_readable_articles_survive_and_the_checkpoint_stays(unreadable):
    _, seen = run(GOOD, BAD)
    assert (seen["status"], seen["attempted"], seen["failed"]) == ("degraded", 2, 1)
    (revision,) = seen["revision_ids"]
    assert collection_store.read_revision("offline", revision)["source_url"] == GOOD
    assert collection_store.read_checkpoint("offline", "feed") is None


def test_recovered_article_confirms_the_source_and_moves_the_checkpoint(unreadable):
    run(GOOD, BAD)
    unreadable.clear()
    _, seen = run(GOOD, BAD)
    assert seen["status"] == "confirmed" and len(seen["revision_ids"]) == 2
    checkpoint = collection_store.read_checkpoint("offline", "feed")
    assert json.loads(checkpoint)["cursor"] == "next"


def test_worse_retry_keeps_the_stored_evidence(unreadable):
    first = run(GOOD, BAD)[1]
    unreadable.add(GOOD)
    assert run(GOOD, BAD)[1] == first


def test_snapshot_uses_degraded_evidence_but_reports_incomplete_coverage(unreadable):
    manifest, seen = run(GOOD, BAD)
    snapshot = freeze_from_collection_runs(
        "offline", NOW, [manifest], expected_sources=["feed"], policy_version="v"
    )
    assert snapshot["inputs"]["revisions"] == seen["revision_ids"]
    assert snapshot["inputs"]["coverage"] == {"feed": "degraded"}


def test_nothing_readable_is_still_a_failure(unreadable):
    _, seen = run(BAD)
    assert seen["status"] == "evidence_failed" and seen["revision_ids"] == []


def test_undated_or_unsafe_entry_still_rejects_the_listing(unreadable):
    unreadable.clear()
    _, seen = run(GOOD, "http://localhost/private")
    assert seen["status"] == "evidence_failed" and seen["revision_ids"] == []


def test_collection_summary_reports_the_degraded_source(unreadable):
    summary = collect_digest("offline", NOW, adapters={"feed": adapter(GOOD, BAD)})
    assert summary["status"] == "incomplete"
    assert summary["sources"]["feed"] == {
        "status": "degraded",
        "attempted": 2,
        "failed": 1,
    }


THIRD = "https://example.org/third"


def urls(manifest):
    ids = manifest["observations"]["feed"]["revision_ids"]
    return {
        collection_store.read_revision("offline", item)["source_url"] for item in ids
    }


def frozen(manifests, cutoff):
    inputs = freeze_from_collection_runs(
        "offline", cutoff, manifests, expected_sources=["feed"], policy_version="v"
    )["inputs"]
    read = collection_store.read_revision
    found = {read("offline", item)["source_url"] for item in inputs["revisions"]}
    return found, inputs["coverage"]


def test_retries_that_read_different_articles_keep_all_of_them(unreadable):
    unreadable.update({BAD, THIRD})
    assert urls(run(GOOD, BAD, THIRD)[0]) == {GOOD}
    unreadable.symmetric_difference_update({GOOD, BAD, THIRD})
    assert urls(run(GOOD, BAD, THIRD)[0]) == {GOOD, BAD, THIRD}


def test_equal_sized_retry_with_another_article_is_not_ignored(unreadable):
    run(GOOD, BAD)
    unreadable.symmetric_difference_update({GOOD, BAD})
    assert urls(run(GOOD, BAD)[0]) == {GOOD, BAD}


@pytest.mark.parametrize("recovered", [False, True])
def test_late_retry_leaves_earlier_evidence_eligible(
    unreadable, monkeypatch, recovered
):
    """Only what was read by the cutoff counts, whatever a later attempt adds."""
    run(GOOD, BAD)
    cutoff = NOW + timedelta(minutes=5)
    monkeypatch.setattr(collection_runner, "_now", lambda: NOW + timedelta(minutes=10))
    unreadable.clear()
    if not recovered:
        unreadable.add(GOOD)
    manifest, seen = run(GOOD, BAD)
    assert seen["status"] == ("confirmed" if recovered else "degraded")
    assert frozen([manifest], cutoff) == ({GOOD}, {"feed": "pending"})


def test_late_retry_counts_in_full_for_a_later_cutoff(unreadable, monkeypatch):
    run(GOOD, BAD)
    monkeypatch.setattr(collection_runner, "_now", lambda: NOW + timedelta(minutes=10))
    unreadable.clear()
    manifest, _ = run(GOOD, BAD)
    assert frozen([manifest], NOW + timedelta(minutes=15)) == (
        {GOOD, BAD},
        {"feed": "confirmed"},
    )


def test_live_review_reads_the_same_articles_as_the_snapshot(unreadable, monkeypatch):
    """An article missing from the review would break preparation later."""
    space = shadow_live_review.NS
    cutoff = datetime(2026, 12, 20, 11, tzinfo=timezone.utc)
    slots = expected_collection_slots(
        cutoff - timedelta(hours=72), cutoff, TIMES["collect"]
    )
    published = cutoff - timedelta(hours=30)

    def sweep(slot, *listed):
        monkeypatch.setattr(collection_runner, "_now", lambda: slot)
        collection_runner.run_collection(
            space,
            collection_run_id(slot),
            slot,
            {"feed": adapter(*listed, published=published)},
        )

    sweep(slots[-2], GOOD, BAD)
    sweep(slots[-1])
    pool, coverage = shadow_live_review._collect_pool(cutoff, adapters={"feed": None})
    manifests = [
        collection_runner.read_run(space, collection_run_id(slot))
        for slot in slots[-2:]
    ]
    inputs = freeze_from_collection_runs(
        space, cutoff, manifests, expected_sources=["feed"], policy_version="v"
    )["inputs"]
    assert [item.source_url for item in pool] == [GOOD]
    assert [item.revision for item in pool] == inputs["revisions"]
    assert coverage == inputs["coverage"] == {"feed": "confirmed"}
