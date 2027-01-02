"""Rank assessed digest candidates for preparation."""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

from src.editorial_scope import Exclusion


class Domain(str, Enum):
    AGENT_HARNESSES = "agent-harnesses"
    CONTEXT_MEMORY = "context-memory"
    INFRASTRUCTURE = "infrastructure"
    EVALUATION = "evaluation"
    RELIABILITY = "reliability"
    INFERENCE = "inference"
    RESEARCH_TOOLS = "research-tools"


@dataclass(frozen=True)
class EditorialAssessment:
    """Evidence and editorial judgments made before ranking."""

    candidate_id: str
    domain: Domain | None
    primary_evidence: bool
    substantive: bool
    experiment: int
    evidence: int
    project_fit: bool
    published_at: datetime
    exclusion: Exclusion | None = None
    # The model's evidence did not check out, so its judgment counts for nothing.
    unverified: bool = False
    # The model's name, when the item launches one that developers can use now.
    launch: str = ""

    @property
    def rejection_reason(self) -> str:
        if self.unverified:
            return "unverified-assessment"
        if self.exclusion is not None:
            return self.exclusion.value
        if self.domain is None:
            return "outside-domain"
        if not self.primary_evidence or not self.evidence:
            return "no-primary-evidence"
        if not self.substantive:
            return "insubstantial"
        if not self.experiment:
            return "no-experiment"
        return ""

    def __post_init__(self) -> None:
        if self.exclusion is not None and not isinstance(self.exclusion, Exclusion):
            raise ValueError("Unknown editorial exclusion")
        if not self.candidate_id.strip() or self.published_at.utcoffset() is None:
            raise ValueError(
                "Candidate ID and timezone-aware publication time are required"
            )
        if self.domain is not None and not isinstance(self.domain, Domain):
            raise ValueError("Unknown editorial domain")
        if any(
            type(value) is not bool
            for value in (
                self.primary_evidence,
                self.substantive,
                self.project_fit,
                self.unverified,
            )
        ):
            raise ValueError("Editorial flags must be boolean")
        # Zero means absent, one means present, two means strong.
        if any(
            type(value) is not int or value not in (0, 1, 2)
            for value in (self.experiment, self.evidence)
        ):
            raise ValueError("Editorial scores must be integers from zero through two")


def rank_assessed_candidates(
    candidate_ids: Collection[str],
    assessments: Sequence[EditorialAssessment],
    *,
    collection_complete: bool,
    held: Collection[str] = (),
) -> tuple[str, ...]:
    """Return the first and optional second candidate to verify.

    An empty tuple is a justified abstention. Incomplete assessment, or an
    incomplete collection with no eligible item, raises a retryable error.

    A held launch was passed over on an earlier morning. It ranks as if its
    experiment were strong, so only a story that is strong itself stays ahead.
    """
    expected = set(candidate_ids)
    assessed = {assessment.candidate_id for assessment in assessments}
    if (
        expected != assessed
        or len(assessed) != len(assessments)
        or len(expected) != len(candidate_ids)
    ):
        raise ValueError("Expected one assessment for each distinct candidate")

    eligible = [
        assessment for assessment in assessments if not assessment.rejection_reason
    ]
    if not eligible and not collection_complete:
        raise ValueError("No eligible candidates from an incomplete collection")

    # Stable candidate IDs resolve fully equal judgments independent of input order.
    eligible.sort(key=lambda assessment: assessment.candidate_id)
    eligible.sort(
        key=lambda assessment: (
            2 if assessment.candidate_id in held else assessment.experiment,
            assessment.evidence,
            assessment.project_fit,
            assessment.published_at.astimezone(timezone.utc),
        ),
        reverse=True,
    )
    return tuple(assessment.candidate_id for assessment in eligible[:2])
