"""Recognize one event published at two URLs. Prefer a missed match to a wrong one."""

import json
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from hashlib import sha256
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
# An archived delivery keeps this many hashed words, the smallest ones, so the
# sample is random but repeatable. It keeps an archive row under its size limit.
_ARCHIVED_WORDS = 192
_MAX_ARCHIVED_TITLE = 300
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


def _opening(text: str) -> str:
    return " ".join([line for line in text.split("\n") if line.strip()][:3])


def _words(line: str) -> str:
    return " ".join(re.findall(r"\w+", line.casefold()))


def _numbers(line: str) -> list[str]:
    return sorted(re.findall(r"\w*\d[\w.]*", line.casefold()))


def _hash(value: object) -> str:
    return sha256(json.dumps(value).encode()).hexdigest()


@dataclass(frozen=True)
class EventPrint:
    """What the matcher compares. It can be archived without the article."""

    title: str
    # Numbers and follow-up wording in the opening lines.
    opening: str
    # Empty when the text is too short to identify an article.
    text: str
    body_size: int
    # Hashes of distinct body words. A sample if there are fewer than body_size.
    body: frozenset[str]


@lru_cache(maxsize=4096)
def _print(text: str) -> EventPrint:
    title, body = _headline(text)
    opening = _opening(text)
    signals = {match.casefold() for match in _FOLLOW_UP.findall(opening)}
    words = text.split()
    distinct = {word for word in re.findall(r"\w+", body.casefold()) if len(word) > 3}
    return EventPrint(
        title=title,
        opening=_hash([_numbers(opening), sorted(signals)]),
        text=_hash(words) if len(words) >= _MIN_IDENTICAL_WORDS else "",
        body_size=len(distinct),
        body=frozenset(sha256(word.encode()).hexdigest()[:8] for word in distinct),
    )


def archive_print(text: str) -> dict[str, str | int]:
    """Return the bounded record that lets a later copy of this text be found."""
    found = _print(text)
    return {
        # An overlong title is dropped. That can miss a copy but not invent one.
        "title": found.title if len(found.title) <= _MAX_ARCHIVED_TITLE else "",
        "opening": found.opening,
        "text": found.text,
        "body_size": found.body_size,
        "body": "".join(sorted(found.body)[:_ARCHIVED_WORDS]),
    }


def read_archive_print(record: object) -> EventPrint:
    """Validate an archived record before it can exclude a story."""
    if not isinstance(record, dict) or set(record) != {
        "title",
        "opening",
        "text",
        "body_size",
        "body",
    }:
        raise ValueError("Invalid archived event fingerprint")
    title, size, body = record["title"], record["body_size"], record["body"]
    if (
        not isinstance(title, str)
        or len(title) > _MAX_ARCHIVED_TITLE
        or not isinstance(body, str)
        or not re.fullmatch(r"(?:[0-9a-f]{8})*", body)
        or type(size) is not int
        or not isinstance(record["opening"], str)
        or not re.fullmatch("[0-9a-f]{64}", record["opening"])
        or not isinstance(record["text"], str)
        or not re.fullmatch("(?:[0-9a-f]{64})?", record["text"])
    ):
        raise ValueError("Invalid archived event fingerprint")
    words = [body[start : start + 8] for start in range(0, len(body), 8)]
    if words != sorted(set(words)) or len(words) != min(size, _ARCHIVED_WORDS):
        raise ValueError("Invalid archived event fingerprint")
    return EventPrint(title, record["opening"], record["text"], size, frozenset(words))


def _same_body(first: EventPrint, second: EventPrint) -> bool:
    """Require shared detail, so that a stock title alone never matches."""
    shorter = min(first.body_size, second.body_size)
    if shorter < _MIN_BODY_WORDS:
        return False
    # An archived side can hold a sample. Its share of matches is then scaled up.
    sample, whole = first, second
    if len(second.body) < second.body_size:
        sample, whole = second, first
    shared = len(sample.body & whole.body) * sample.body_size / len(sample.body)
    return shared >= _BODY_OVERLAP * shorter


@dataclass(frozen=True)
class Event:
    """One article, either collected now or archived when it was delivered."""

    canonical_id: str | None
    source_url: str
    fingerprint: EventPrint


def event_of(item: "PreparationEvidence") -> Event:
    return Event(item.canonical_id, item.source_url, _print(item.text))


def same_event(a: "PreparationEvidence", b: "PreparationEvidence") -> bool:
    """Match one paper, one text, or one titled article across two publishers."""
    return events_match(event_of(a), event_of(b))


def events_match(a: Event, b: Event) -> bool:
    """Apply one rule to collected articles and to archived deliveries."""
    if a.canonical_id == b.canonical_id:
        return True
    if a.source_url == b.source_url:
        # One page with many entries. Its identities already separate them.
        return False
    papers = [_PAPER.search(item.source_url) for item in (a, b)]
    if papers[0] and papers[1]:
        return papers[0][1] == papers[1][1]
    first, second = a.fingerprint, b.fingerprint
    if first.text and first.text == second.text:
        return True
    if _host(a.source_url) == _host(b.source_url):
        # Consecutive releases on one site often differ by a single word.
        return False
    titles = first.title, second.title
    if not all(titles) or _numbers(titles[0]) != _numbers(titles[1]):
        return False
    # A repeated headline can introduce different versions, prices or incidents.
    return (
        first.opening == second.opening
        and SequenceMatcher(None, _words(titles[0]), _words(titles[1])).ratio()
        >= _SIMILARITY
        and _same_body(first, second)
    )
