"""Offline sent-history mapping for expanded evidence and independent replay."""

import json
from datetime import date, datetime, timezone

import pytest

from src import cloud_inputs as cloud
from src.collection_store import Candidate, _hash, _revision_key
from src.constants import ANTHROPIC_RELEASE_NOTES_URL, OPENAI_CHANGELOG_URL
from src.json_exporter import _paper_id_for_item
from src.prepare_snapshot import _undelivered, decode_evidence


@pytest.mark.parametrize(
    "canonical,url,legacy",
    [
        ("openai-changelog:2026-12-23:alpha", OPENAI_CHANGELOG_URL, "identity"),
        (
            "anthropic-release-notes:2026-12-23:alpha",
            ANTHROPIC_RELEASE_NOTES_URL,
            "identity",
        ),
        ("https://arxiv.org/abs/2612.01234", "https://arxiv.org/abs/2612.01234", "hf"),
        (
            "https://arxiv.org/abs/2612.0123v2",
            "https://arxiv.org/abs/2612.0123v2",
            "hf",
        ),
        ("https://example.org/release", "https://example.org/release?ref=new", "url"),
    ],
)
def test_exclude_only_the_sent_event(monkeypatch, tmp_path, canonical, url, legacy):
    historical = {
        "identity": {"identity": canonical},
        "hf": {"url": "https://huggingface.co/papers/" + url.rsplit("/", 1)[-1]},
        "url": {"url": canonical},
    }[legacy]
    ledger = tmp_path / "history.json"
    monkeypatch.setattr(cloud, "LEDGER", ledger)
    db, evidence = {}, {}
    neighbor = "https://arxiv.org/abs/2612.09999" if legacy == "hf" else canonical + "b"
    for event, link in [
        (canonical, url),
        (neighbor, url if legacy == "identity" else neighbor),
    ]:
        item = Candidate(
            event,
            link,
            datetime(2026, 12, 23, tzinfo=timezone.utc),
            "direct",
            "fixture",
        )
        record = item.record()
        raw = json.dumps(record, sort_keys=True)
        revision = _hash(raw)
        db[_revision_key(cloud.NS, revision)] = raw
        evidence[revision] = decode_evidence(revision, record)
    day = date(2026, 12, 24)
    packet = dict(
        namespace=cloud.NS,
        day=str(day),
        delivery="pending",
        responses={revision: dict(assessment={}, draft={}) for revision in evidence},
    )
    for same in (False, True):
        alternate = url if legacy == "identity" else "https://example.org/different"
        item = historical if same else {"url": alternate}
        ledger.write_text(
            json.dumps(
                {
                    "digests": [
                        dict(
                            date="2026-12-23",
                            telegram_sent=True,
                            top_paper_id=_paper_id_for_item(item),
                        )
                    ]
                }
            )
        )
        _, sent, _ = cloud._validated(db.get, day, packet)
        retained = _undelivered(evidence, sent)
        expected = {neighbor} if same else {canonical, neighbor}
        assert {item.canonical_id for item in retained.values()} == expected
        assert evidence[next(iter(evidence))].source_url == url
