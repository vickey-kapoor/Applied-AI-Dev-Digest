"""Prepare one digest from a frozen set of primary evidence revisions."""

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from src.collection_store import read_revision
from src.daily_snapshot import read_snapshot
from src.editorial_selection import EditorialAssessment, rank_assessed_candidates
from src.prepared_brief import PreparedBrief, UnsupportedBriefError, prepare_brief
from src.url_guard import check_url_shape


@dataclass(frozen=True)
class PreparationEvidence:
    revision: str
    source_url: str
    published_at: datetime
    text: str
    canonical_id: str | None = None
    truncated: bool = False


@dataclass(frozen=True)
class PreparationResult:
    status: Literal["ready", "skipped", "failed"]
    reason: str
    snapshot_id: str | None = None
    attempted: tuple[str, ...] = ()
    brief: PreparedBrief | None = None


def _load_evidence(namespace: str, revision: str) -> PreparationEvidence:
    record = read_revision(namespace, revision)
    source_url, published_at, text = (
        record["source_url"],
        record["published_at"],
        record["evidence"],
    )
    if (
        not isinstance(source_url, str)
        or not isinstance(published_at, str)
        or not isinstance(text, str)
    ):
        raise ValueError("Invalid stored evidence")
    check_url_shape(source_url)
    timestamp = datetime.fromisoformat(published_at)
    if not text.strip() or timestamp.utcoffset() is None:
        raise ValueError("Missing evidence or publication timezone")
    canonical_id = record.get("canonical_id")
    truncated = record.get("truncated", False)
    if canonical_id is not None and (
        not isinstance(canonical_id, str)
        or not canonical_id
        or canonical_id != canonical_id.strip()
    ):
        raise ValueError("Invalid canonical event identity")
    if not isinstance(truncated, bool):
        raise ValueError("Invalid stored truncation flag")
    return PreparationEvidence(
        revision, source_url, timestamp, text, canonical_id, truncated
    )


def _undelivered(
    evidence: dict[str, PreparationEvidence], delivered: Collection[str]
) -> dict[str, PreparationEvidence]:
    if isinstance(delivered, (str, bytes, dict)) or any(
        not isinstance(event_id, str) or not event_id or event_id != event_id.strip()
        for event_id in delivered
    ):
        raise ValueError("Invalid delivered event history")
    delivered_ids = set(delivered)
    representatives: dict[str, PreparationEvidence] = {}
    # All revisions come from the primary-source collection path. Prefer
    # untruncated evidence, then fuller text and a stable revision tie-break.
    for source in sorted(
        evidence.values(),
        key=lambda item: (item.truncated, -len(item.text), item.revision),
    ):
        if source.canonical_id is None:
            raise ValueError(
                "A canonical event identity is required when using history"
            )
        if source.canonical_id not in delivered_ids:
            representatives.setdefault(source.canonical_id, source)
    return {source.revision: source for source in representatives.values()}


def prepare_snapshot(
    namespace: str,
    day: date,
    *,
    collection_complete: bool,
    assess: Callable[[tuple[PreparationEvidence, ...]], Sequence[EditorialAssessment]],
    draft: Callable[[PreparationEvidence], object],
    read_delivered_identities: Callable[[str], Collection[str]] | None = None,
) -> PreparationResult:
    """Assess the frozen pool and verify no more than two ranked drafts.

    Model adapters must validate completion and schema before returning. They
    raise an exception on failed calls or malformed responses. The collection
    owner supplies completeness from source health for this frozen snapshot.
    With an archive reader, assess one representative per undelivered event and
    fail when history or a canonical identity is unavailable.
    """
    try:
        snapshot = read_snapshot(namespace, day)
        if snapshot is None:
            return PreparationResult("failed", "snapshot_missing")
        snapshot_id = snapshot["id"]
        evidence = {
            revision: _load_evidence(namespace, revision)
            for revision in snapshot["inputs"]["revisions"]
        }
    except Exception:
        return PreparationResult("failed", "evidence_unavailable")

    status: Literal["failed", "skipped"]
    if not evidence:
        status = "skipped" if collection_complete else "failed"
        return PreparationResult(status, "empty_collection", snapshot_id)

    if read_delivered_identities is not None:
        try:
            evidence = _undelivered(evidence, read_delivered_identities(namespace))
        except Exception:
            return PreparationResult("failed", "event_history_unavailable", snapshot_id)
        if not evidence:
            status = "skipped" if collection_complete else "failed"
            return PreparationResult(status, "previously_delivered", snapshot_id)

    try:
        assessments = assess(tuple(evidence.values()))
        for assessment in assessments:
            if (
                assessment.published_at
                != evidence[assessment.candidate_id].published_at
            ):
                raise ValueError("Assessment changed the publication timestamp")
        ranked = rank_assessed_candidates(
            evidence.keys(), assessments, collection_complete=collection_complete
        )
    except Exception:
        return PreparationResult("failed", "assessment_failed", snapshot_id)

    attempts: list[str] = []
    operational_failure = False
    for revision in ranked:
        attempts.append(revision)
        source = evidence[revision]
        try:
            proposed = draft(source)
        except Exception:
            operational_failure = True
            continue
        try:
            brief = prepare_brief(
                proposed,
                verified_primary_source=source.source_url,
                evidence_revision=revision,
                evidence_text=source.text,
            )
        except UnsupportedBriefError:
            continue
        except ValueError:
            operational_failure = True
            continue
        return PreparationResult(
            "ready", "verified", snapshot_id, tuple(attempts), brief
        )

    status = "failed" if operational_failure or not collection_complete else "skipped"
    reason = "draft_failed" if operational_failure else "no_verified_candidate"
    return PreparationResult(status, reason, snapshot_id, tuple(attempts))
