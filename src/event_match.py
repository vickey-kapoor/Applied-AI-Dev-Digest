"""Recognize one event published at two URLs. Prefer a missed match to a wrong one."""

import re
from difflib import SequenceMatcher
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from src.prepare_snapshot import PreparationEvidence

_SIMILARITY = 0.9
_MIN_WORDS = 4
_MAX_WORDS = 25
# Unrelated articles in a 32-day sample shared about 23% of the shorter one's
# distinct words, and 61% at the 99.9th percentile. The two real copies shared all.
_BODY_OVERLAP = 0.7
_MIN_BODY_WORDS = 5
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


def _headline(text: str) -> tuple[str, str]:
    """Return the page's title and the text after it, or two empty strings.

    Only the first real line can be the title. Later lines, and any line written
    as a sentence, are body text that unrelated articles may share.
    """
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    for position, line in enumerate(lines[:3]):
        title = re.sub(r"^title:\s*", "", line, flags=re.IGNORECASE)
        if len(title.split()) < _MIN_WORDS or _NOT_A_HEADLINE.match(title):
            continue
        if title.endswith((".", ":", ";")) or len(title.split()) > _MAX_WORDS:
            break
        return title, "\n".join(lines[position + 1 :])
    return "", ""


def _same_body(first: str, second: str) -> bool:
    """Require shared detail, so that a stock title alone never matches."""
    words = [
        {word for word in re.findall(r"\w+", body.casefold()) if len(word) > 3}
        for body in (first, second)
    ]
    shorter = min(len(item) for item in words)
    return (
        shorter >= _MIN_BODY_WORDS
        and len(words[0] & words[1]) >= _BODY_OVERLAP * shorter
    )


def _opening(text: str) -> str:
    return " ".join([line for line in text.split("\n") if line.strip()][:3])


def _words(line: str) -> str:
    return " ".join(re.findall(r"\w+", line.casefold()))


def _numbers(line: str) -> list[str]:
    return sorted(re.findall(r"\w*\d[\w.]*", line.casefold()))


def same_event(a: "PreparationEvidence", b: "PreparationEvidence") -> bool:
    """Match one paper, one text, or one titled article across two publishers."""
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
    (first, first_body), (second, second_body) = _headline(a.text), _headline(b.text)
    if not first or not second or _numbers(first) != _numbers(second):
        return False
    openings = [_opening(item.text) for item in (a, b)]
    # A repeated headline can introduce different versions or prices.
    if _numbers(openings[0]) != _numbers(openings[1]):
        return False
    signals = [
        {match.casefold() for match in _FOLLOW_UP.findall(opening)}
        for opening in openings
    ]
    return (
        signals[0] == signals[1]
        and SequenceMatcher(None, _words(first), _words(second)).ratio() >= _SIMILARITY
        and _same_body(first_body, second_body)
    )
