"""Recognize one event published at two URLs. Prefer a missed match to a wrong one."""

import re
from difflib import SequenceMatcher
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from src.prepare_snapshot import PreparationEvidence

_SIMILARITY = 0.9
_MIN_WORDS = 4
# Identical short text can be a stub or placeholder rather than one article.
_MIN_IDENTICAL_WORDS = 40
_PAPER = re.compile(
    r"(?:arxiv\.org/abs|huggingface\.co/papers)/([0-9]{4}\.[0-9]{4,5}(?:v[0-9]+)?)"
)
# Dates, bylines and changelog labels are not headlines.
_NOT_A_HEADLINE = re.compile(
    r"(?:published|posted|by|affects|change type|back to)\b|"
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? \d",
    re.IGNORECASE,
)
# A later or different event about the same subject. Any mismatch blocks a match.
_FOLLOW_UP = re.compile(
    r"\b(post-?mortem|outage|incident|regression|vulnerabilit\w+|cve|exploit|breach|"
    r"leak\w*|deprecat\w+|retire\w*|sunset\w*|shut\w*|pric\w+|costs?|cheaper|"
    r"benchmark\w*|critique|audit|fine-?\s?tun\w+|quantiz\w+|distill\w+|update\w*|"
    r"part|follow-?up|revisited|lessons|preview|beta|general availability|"
    r"generally available|fix\w*|patch\w*|rollback|delay\w*)\b",
    re.IGNORECASE,
)
# Hosts that also republish or serve other organizations' work.
_SECONDARY_HOSTS = {"huggingface.co", "together.ai", "blogs.nvidia.com"}


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


def is_secondary(item: "PreparationEvidence") -> bool:
    return _host(item.source_url) in _SECONDARY_HOSTS


def _headlines(text: str) -> list[str]:
    lines = [line.strip() for line in text.split("\n") if line.strip()][:3]
    lines = [re.sub(r"^title:\s*", "", line, flags=re.IGNORECASE) for line in lines]
    return [
        line
        for line in lines
        if len(line.split()) >= _MIN_WORDS and not _NOT_A_HEADLINE.match(line)
    ]


def _words(line: str) -> str:
    return " ".join(re.findall(r"\w+", line.casefold()))


def _numbers(line: str) -> list[str]:
    return sorted(re.findall(r"\w*\d[\w.]*", line.casefold()))


def same_event(a: "PreparationEvidence", b: "PreparationEvidence") -> bool:
    """Match one paper, one text, or one headline across two publishers."""
    if a.canonical_id == b.canonical_id:
        return True
    if a.source_url == b.source_url:
        # One page with many entries. Its identities already separate them.
        return False
    papers = [_PAPER.search(item.source_url) for item in (a, b)]
    if papers[0] and papers[1]:
        return papers[0][1] == papers[1][1]
    words = a.text.split()
    if len(words) >= _MIN_IDENTICAL_WORDS and words == b.text.split():
        return True
    if _host(a.source_url) == _host(b.source_url):
        # Consecutive releases on one site often differ by a single word.
        return False
    first, second = _headlines(a.text), _headlines(b.text)
    signals = [
        {match.casefold() for match in _FOLLOW_UP.findall(" ".join(lines))}
        for lines in (first, second)
    ]
    if signals[0] != signals[1]:
        return False
    return any(
        _numbers(x) == _numbers(y)
        and SequenceMatcher(None, _words(x), _words(y)).ratio() >= _SIMILARITY
        for x in first
        for y in second
    )
