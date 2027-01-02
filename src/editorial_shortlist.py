"""Bound the pool sent to the paid assessment, without judging any candidate.

The shortlist only decides who is assessed. It never selects, scores or rejects
an item for the digest, and it returns everything it leaves out.
"""

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import timezone
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from src.constants import (
    ANTHROPIC_RELEASE_NOTES_URL,
    BLOG_FEEDS,
    OPENAI_CHANGELOG_URL,
)

if TYPE_CHECKING:
    from src.prepare_snapshot import PreparationEvidence

NOT_ASSESSED = "not-assessed"
# Matches the excerpt the assessment model reads.
_EXCERPT_CHARS = 1800
# A bare title or label. The shortest real changelog entries run to 15 words.
_MIN_WORDS = 12

# One signal per editorial domain, then three for a testable, evidenced claim.
SIGNALS = {
    name: re.compile(pattern, re.IGNORECASE)
    for name, pattern in {
        "agent-harnesses": r"\bagent|tool (?:use|call)|computer use|orchestrat|harness|\bmcp\b",
        "context-memory": r"context (?:window|length|engineer)|compaction|retriev|\bmemory\b|\brag\b|prompt cach",
        "infrastructure": r"sandbox|isolat|distributed|kubernetes|\bcluster|webhook",
        "evaluation": r"\beval(?:s|uat)|benchmark|regression|reproducib|leaderboard",
        "reliability": r"reliab|guardrail|observab|\btrac(?:e|ing)\b|failure|incident|postmortem|security|vulnerab|prompt injection|grounding|deprecat",
        "inference": r"inference|latency|throughput|quantiz|kv.?cache|speculative|serving|\bcost",
        "research-tools": r"open.?sourc|open.?weight|github|\bcode\b|\bapi\b|\bsdk\b|fine.?tun|library|toolkit",
        "artifact": r"github\.com|open.?sourc|we release|code (?:is )?available|pip install|```|\bcurl\b",
        "measurement": r"\d(?:\.\d+)?\s?(?:%|x\b|×|ms\b|gb\b|tokens?\b|gpus?\b)",
        "comparison": r"benchmark|ablation|baseline|compared (?:to|with)|outperform|measure",
    }.items()
}


@dataclass(frozen=True)
class Shortlist:
    selected: dict[str, "PreparationEvidence"]
    omitted: dict[str, dict]


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


_PUBLISHERS = {
    *map(_host, BLOG_FEEDS.values()),
    _host(OPENAI_CHANGELOG_URL),
    _host(ANTHROPIC_RELEASE_NOTES_URL),
    "anthropic.com",
    "arxiv.org",
    "github.com",
}


def _source(item: "PreparationEvidence") -> str:
    """Name the approved publisher. Links found by discovery share one turn."""
    if item.discovered_via is not None:
        return "discovery"
    host = _host(item.source_url)
    return host if host in _PUBLISHERS else "discovery"


def shortlist(
    evidence: Mapping[str, "PreparationEvidence"],
    limit: int,
    first: Collection[str] = (),
) -> Shortlist:
    """Give each source a turn, best-signalled items first, until the limit.

    Turns keep a long paper listing from displacing changelogs and engineering
    blogs. Recency and then the revision only break ties. Bare titles wait
    until every candidate with usable text has had a turn. Launches held from an
    earlier morning go first.
    """
    if type(limit) is not int or limit < 1:
        raise ValueError("The shortlist limit must be a positive integer")

    signals = {
        key: [
            name
            for name, pattern in SIGNALS.items()
            if pattern.search(item.text[:_EXCERPT_CHARS])
        ]
        for key, item in evidence.items()
    }

    def order(key: str) -> tuple[bool, int, float, str]:
        item = evidence[key]
        return (
            len(item.text.split()) < _MIN_WORDS,
            -len(signals[key]),
            -item.published_at.astimezone(timezone.utc).timestamp(),
            key,
        )

    turns: dict[str, int] = {}
    queue = []
    for key in sorted(evidence, key=order):
        source = _source(evidence[key])
        turns[source] = turns.get(source, 0) + 1
        thin, score, recency, revision = order(key)
        queue.append((thin, turns[source], score, recency, revision))
    queue.sort()
    keys = [entry[-1] for entry in queue]
    keys.sort(key=lambda key: key not in first)
    return Shortlist(
        {key: evidence[key] for key in keys[:limit]},
        {
            key: {
                "source": _source(evidence[key]),
                "position": position,
                "signals": signals[key],
            }
            for position, key in enumerate(keys[limit:], limit + 1)
        },
    )
