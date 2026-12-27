"""Items already sent by the legacy digest stay excluded under evidence identities."""

import json
from datetime import date, datetime, timezone

import pytest

from src import cloud_inputs, digest_archive
from src.collection_store import Candidate, _hash, _revision_key
from src.constants import ANTHROPIC_RELEASE_NOTES_URL, OPENAI_CHANGELOG_URL
from src.json_exporter import _paper_id_for_item
from src.prepare_snapshot import _undelivered, decode_evidence

DAY = date(2026, 12, 24)
ARXIV = "https://arxiv.org/abs/"
OPENAI = "openai-changelog:2026-12-23:alpha"
ANTHROPIC = "anthropic-release-notes:2026-12-23:alpha"

# canonical identity, evidence URL, item recorded by the legacy sender
SENT = {
    "openai": (
        OPENAI,
        OPENAI_CHANGELOG_URL,
        {"identity": OPENAI, "url": OPENAI_CHANGELOG_URL},
    ),
    "anthropic": (
        ANTHROPIC,
        ANTHROPIC_RELEASE_NOTES_URL,
        {"identity": ANTHROPIC, "url": ANTHROPIC_RELEASE_NOTES_URL},
    ),
    "paper": (
        ARXIV + "2612.01234",
        ARXIV + "2612.01234",
        {"url": "https://huggingface.co/papers/2612.01234"},
    ),
    "versioned-paper": (
        ARXIV + "2612.0123v2",
        ARXIV + "2612.0123v2",
        {"url": "https://huggingface.co/papers/2612.0123v2"},
    ),
}
sent_items = pytest.mark.parametrize("canonical,url,item", SENT.values(), ids=SENT)


def ledger(item):
    row = {
        "date": "2026-12-23",
        "telegram_sent": True,
        "top_paper_id": _paper_id_for_item(item),
    }
    return json.dumps({"digests": [row]}).encode()


def neighbor(canonical, url):
    """An unsent entry: same page for changelogs, a different URL otherwise."""
    other = canonical + "-other" if canonical != url else ARXIV + "2612.09999"
    return other, url if canonical != url else other


def archive_ids(raw, events):
    return digest_archive.delivered_identities(
        digest_archive.bootstrap(raw),
        {canonical: {"url": url} for canonical, url in events},
    )


def review_retained(monkeypatch, tmp_path, raw, events):
    """Seal validation followed by the real selection filter."""
    path = tmp_path / "digests.json"
    path.write_bytes(raw)
    monkeypatch.setattr(cloud_inputs, "LEDGER", path)
    db, evidence = {}, {}
    for canonical, url in events:
        record = Candidate(
            canonical,
            url,
            datetime(2026, 12, 23, tzinfo=timezone.utc),
            "direct",
            "fixture",
        ).record()
        text = json.dumps(record, sort_keys=True)
        revision = _hash(text)
        db[_revision_key(cloud_inputs.NS, revision)] = text
        evidence[revision] = decode_evidence(revision, record)
    packet = {
        "namespace": cloud_inputs.NS,
        "day": str(DAY),
        "delivery": "pending",
        "responses": {r: {"assessment": {}, "draft": {}} for r in evidence},
    }
    _, history, _ = cloud_inputs._validated(db.get, DAY, packet)
    retained = _undelivered(evidence, history).values()
    assert all((e.canonical_id, e.source_url) in events for e in retained)
    return {e.canonical_id for e in retained}


@sent_items
def test_archive_excludes_only_the_legacy_sent_event(canonical, url, item):
    events = [(canonical, url), neighbor(canonical, url)]
    assert archive_ids(ledger(item), events) == {canonical}


@sent_items
def test_review_excludes_only_the_legacy_sent_event(
    monkeypatch, tmp_path, canonical, url, item
):
    events = [(canonical, url), neighbor(canonical, url)]
    retained = review_retained(monkeypatch, tmp_path, ledger(item), events)
    assert retained == {events[1][0]}


def test_url_matches_and_unsent_items_are_unchanged(monkeypatch, tmp_path):
    """Supported control: this already holds without the identity mapping."""
    release = "https://github.com/openai/openai-python/releases/tag/v3.0.0"
    events = [(release, release), (ARXIV + "2612.01234", ARXIV + "2612.01234")]
    for item, expected in (
        ({"url": release}, {release}),
        ({"url": "https://example.org/unrelated"}, set()),
    ):
        raw = ledger(item)
        assert archive_ids(raw, events) == expected
        assert (
            review_retained(monkeypatch, tmp_path, raw, events)
            == {canonical for canonical, _ in events} - expected
        )
