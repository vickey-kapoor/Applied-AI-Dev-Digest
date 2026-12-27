"""Pages found through a discussion site share one turn, whoever hosts them."""

from datetime import UTC, datetime, timedelta

from src.editorial_shortlist import shortlist
from src.prepare_snapshot import decode_evidence

NOW = datetime(2026, 12, 23, 11, tzinfo=UTC)
TEXT = (
    "We measured agent retries against a baseline and cut latency by 40% in "
    "production, and the code is available on github.com for every team to use."
)


def item(name, url, hours, **extra):
    record = {
        "source_url": url,
        "canonical_id": url,
        "published_at": (NOW - timedelta(hours=hours)).isoformat(),
        "evidence": TEXT,
        **extra,
    }
    return name, decode_evidence(name, record)


def test_discovered_pages_on_approved_hosts_do_not_take_publisher_turns():
    via = {"discovered_via": "Hacker News"}
    pool = dict(
        [
            item("found-paper", "https://arxiv.org/abs/2612.00001", 1, **via),
            item("found-code", "https://github.com/a/b", 2, **via),
            item("found-post", "https://www.anthropic.com/news/a", 3, **via),
            item("paper", "https://arxiv.org/abs/2612.00002", 4),
            item("release", "https://github.com/c/d", 5),
            item("post", "https://www.anthropic.com/news/b", 6),
        ]
    )
    chosen = shortlist(pool, 4)
    assert set(chosen.selected) == {"found-paper", "paper", "release", "post"}
    assert {row["source"] for row in chosen.omitted.values()} == {"discovery"}


def test_approved_publishers_still_get_one_turn_each():
    pool = dict(
        [
            item("paper-1", "https://arxiv.org/abs/2612.00001", 1),
            item("paper-2", "https://arxiv.org/abs/2612.00002", 2),
            item("release", "https://github.com/c/d", 3),
        ]
    )
    assert set(shortlist(pool, 2).selected) == {"paper-1", "release"}
