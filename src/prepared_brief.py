"""Validate and render a single seven-field digest brief."""

import hashlib
import re
from dataclasses import dataclass

from src.constants import TELEGRAM_MAX_MESSAGE_LENGTH
from src.grounding import verify_summary_grounding
from src.telegram_sender import _escape_markdown
from src.url_guard import check_url_shape

_SECTIONS = (
    ("what_changed", "What changed"),
    ("how_it_works", "How it works"),
    ("architecture", "Architecture"),
    ("why_it_matters", "Why it matters"),
    ("limitations", "Limitations"),
    ("experiment", "Experiment to try (proposed)"),
    ("primary_source", "Primary source"),
)
DRAFT_FIELDS = tuple(field for field, _ in _SECTIONS if field != "primary_source")
_REQUIRED_DETAIL = {"what_changed", "how_it_works", "why_it_matters", "experiment"}
# The reader is promised 180 to 250 words. Anything past the hard limit fails
# preparation; verified text is never cut to fit.
TARGET_WORDS = (180, 250)
MAX_BRIEF_WORDS = 300
_PLACEHOLDERS = {"unknown", "not stated", "not available", "n/a"}


class UnsupportedBriefError(ValueError):
    """A structured draft lacks support for required claims or its source."""


class OverlongBriefError(ValueError):
    """A brief is too long to send. `words` is safe to show in a public log."""

    def __init__(self, message: str, words: int) -> None:
        super().__init__(message)
        self.words = words


@dataclass(frozen=True)
class PreparedBrief:
    """Exact Markdown payload and the immutable primary evidence it cites."""

    payload: str
    payload_sha256: str
    primary_source: str
    evidence_revision: str

    @property
    def word_count(self) -> int:
        """Words in the message the reader receives, labels and link included."""
        return len(self.payload.split())


def prepare_brief(
    draft: object,
    *,
    verified_primary_source: str,
    evidence_revision: str,
    evidence_text: str,
) -> PreparedBrief:
    """Prepare a draft from an already verified primary-source revision.

    The caller supplies the URL and text from verified collection evidence.
    The grounding verifier checks recognized artifacts against that text.
    """
    fields = {*DRAFT_FIELDS, "primary_source"}
    if not isinstance(draft, dict) or set(draft) != fields:
        raise ValueError("A prepared brief requires exactly seven fields")
    if any(not isinstance(value, str) or not value.strip() for value in draft.values()):
        raise ValueError("Every prepared brief field must contain text")
    brief = {field: value.strip() for field, value in draft.items()}
    if any(
        brief[field].casefold().rstrip(".") in _PLACEHOLDERS
        for field in _REQUIRED_DETAIL
    ):
        raise UnsupportedBriefError("Required editorial detail is missing")
    if (
        not re.fullmatch(r"[a-f0-9]{64}", evidence_revision)
        or not evidence_text.strip()
    ):
        raise ValueError("A stored evidence revision and source text are required")
    source = verified_primary_source
    if brief["primary_source"] != source or any(char.isspace() for char in source):
        raise UnsupportedBriefError(
            "The brief must cite the verified primary source URL"
        )
    check_url_shape(source)

    ok, _ = verify_summary_grounding(
        brief, {"url": source, "article_text": evidence_text}
    )
    if not ok:
        raise UnsupportedBriefError(
            "Prepared brief contains artifacts unsupported by its primary source"
        )

    payload = render_brief(brief)
    return PreparedBrief(
        payload=payload,
        payload_sha256=hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        primary_source=source,
        evidence_revision=evidence_revision,
    )


def payload_cites_primary_source(payload: str, primary_source: str) -> bool:
    """Check the exact primary-source footer emitted by the brief renderer."""
    footer_header = "\n\n*Primary source*\n"
    return payload.count(footer_header) == 1 and payload.endswith(
        footer_header + _escape_markdown(primary_source)
    )


def render_brief(brief: dict[str, str]) -> str:
    """Serialize validated sections identically for transport and audit."""
    payload = "\n\n".join(
        f"*{label}*\n{_escape_markdown(brief[field])}" for field, label in _SECTIONS
    )
    words = len(payload.split())
    if len(payload) > TELEGRAM_MAX_MESSAGE_LENGTH:
        raise OverlongBriefError(
            "Prepared brief exceeds Telegram's single-message limit", words
        )
    if words > MAX_BRIEF_WORDS:
        raise OverlongBriefError(
            f"Prepared brief has {words} words, over {MAX_BRIEF_WORDS}", words
        )
    return payload
