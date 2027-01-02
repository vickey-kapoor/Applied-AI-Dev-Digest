"""Prepare one digest from a frozen set of primary evidence revisions."""

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from src.collection_store import read_revision
from src.daily_snapshot import read_snapshot
from src.editorial_scope import BRIEF_NAMES, VERSION
from src.editorial_selection import EditorialAssessment, rank_assessed_candidates
from src.editorial_shortlist import NOT_ASSESSED, shortlist
from src.event_match import is_secondary, same_event
from src.failure_notes import note
from src.model_budget import BudgetRefused
from src.prepared_brief import PreparedBrief, UnsupportedBriefError, prepare_brief
from src.url_guard import check_url_shape
from src.waiting_launches import Waiting, list_launches


@dataclass(frozen=True)
class PreparationEvidence:
    revision: str
    source_url: str
    published_at: datetime
    text: str
    canonical_id: str | None = None
    truncated: bool = False
    discovered_via: str | None = None


@dataclass(frozen=True)
class PreparationResult:
    status: Literal["ready", "skipped", "failed"]
    reason: str
    snapshot_id: str | None = None
    attempted: tuple[str, ...] = ()
    brief: PreparedBrief | None = None
    editorial: dict | None = None


def _load_evidence(namespace: str, revision: str) -> PreparationEvidence:
    return decode_evidence(revision, read_revision(namespace, revision))


def decode_evidence(
    revision: str, record: dict[str, str | bool]
) -> PreparationEvidence:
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
    discovered_via = record.get("discovered_via")
    if discovered_via is not None and not isinstance(discovered_via, str):
        raise ValueError("Invalid stored discovery source")
    if not isinstance(truncated, bool):
        raise ValueError("Invalid stored truncation flag")
    return PreparationEvidence(
        revision,
        source_url,
        timestamp,
        text,
        canonical_id,
        truncated,
        discovered_via,
    )


def _undelivered(
    evidence: dict[str, PreparationEvidence], delivered: Collection[str]
) -> dict[str, PreparationEvidence]:
    return _resolve_events(evidence, delivered)[0]


def _resolve_events(
    evidence: dict[str, PreparationEvidence], delivered: Collection[str]
) -> tuple[dict[str, PreparationEvidence], dict[str, dict[str, str]]]:
    """Keep one source per undelivered event and explain every other revision.

    A delivered event also blocks its copies at other URLs, but only while the
    delivered revision is still in this frozen pool. The history holds IDs only.
    """
    if (
        not isinstance(delivered, Collection)
        or isinstance(delivered, (str, bytes, dict))
        or any(
            not isinstance(event_id, str)
            or not event_id
            or event_id != event_id.strip()
            for event_id in delivered
        )
    ):
        raise ValueError("Invalid delivered event history")
    delivered_ids = set(delivered)
    if any(source.canonical_id is None for source in evidence.values()):
        raise ValueError("A canonical event identity is required when using history")
    # Prefer an approved source over a page found through a discussion site, then
    # the publisher over hosts that republish, then untruncated evidence, fuller
    # text and a stable revision tie-break.
    ordered = sorted(
        evidence.values(),
        key=lambda item: (
            item.discovered_via is not None,
            is_secondary(item),
            item.truncated,
            -len(item.text),
            item.revision,
        ),
    )
    sent = [source for source in ordered if source.canonical_id in delivered_ids]
    kept: list[PreparationEvidence] = []
    explained: dict[str, dict[str, str]] = {}
    for source in ordered:
        for label, others in (
            ("previously-delivered", sent),
            ("duplicate-event", kept),
        ):
            match = next((other for other in others if same_event(source, other)), None)
            if match is not None:
                explained[source.revision] = {
                    "reason": label,
                    "matched": match.revision,
                }
                break
        else:
            kept.append(source)
    return {source.revision: source for source in kept}, explained


def prepare_snapshot(
    namespace: str,
    day: date,
    *,
    collection_complete: bool,
    assess: Callable[[tuple[PreparationEvidence, ...]], Sequence[EditorialAssessment]],
    draft: Callable[[PreparationEvidence], object],
    v2: bool = False,
    read_delivered_identities: Callable[[str], Collection[str]] | None = None,
    assessment_limit: int | None = None,
    waiting: Waiting = Waiting(),
) -> PreparationResult:
    """Assess the frozen pool and verify no more than two ranked drafts.

    Model adapters must validate completion and schema before returning. They
    raise an exception on failed calls or malformed responses. The collection
    owner supplies completeness from source health for this frozen snapshot.
    With an archive reader, assess one representative per undelivered event and
    fail when history or a canonical identity is unavailable. An assessment
    limit bounds paid work and records every candidate left unassessed.
    """
    try:
        snapshot = read_snapshot(namespace, day)
        if snapshot is None:
            return PreparationResult("failed", "snapshot_missing")
        snapshot_id = snapshot["id"]
        if (snapshot["inputs"].get("policy_version") == VERSION) != v2:
            return PreparationResult("failed", "policy_mismatch", snapshot_id)
        evidence = {
            revision: _load_evidence(namespace, revision)
            for revision in snapshot["inputs"]["revisions"]
        }
    except Exception as error:
        note(error)
        return PreparationResult("failed", "evidence_unavailable")

    return prepare_evidence(
        namespace,
        snapshot_id,
        evidence,
        collection_complete=collection_complete,
        assess=assess,
        draft=draft,
        v2=v2,
        read_delivered_identities=read_delivered_identities,
        assessment_limit=assessment_limit,
        waiting=waiting,
        day=day,
    )


def prepare_evidence(
    namespace: str,
    snapshot_id: str,
    evidence: dict[str, PreparationEvidence],
    *,
    collection_complete: bool,
    assess: Callable[[tuple[PreparationEvidence, ...]], Sequence[EditorialAssessment]],
    draft: Callable[[PreparationEvidence], object],
    v2: bool,
    read_delivered_identities: Callable[[str], Collection[str]] | None,
    assessment_limit: int | None = None,
    waiting: Waiting = Waiting(),
    day: date | None = None,
) -> PreparationResult:
    """Apply the same policy to validated evidence without accessing storage."""
    reasons: dict[str, str] = {}
    editorial: dict | None = (
        {"policy_version": VERSION, "decisions": reasons} if v2 else None
    )
    status: Literal["failed", "skipped"]
    if not evidence:
        status = "skipped" if collection_complete else "failed"
        return PreparationResult(
            status, "empty_collection", snapshot_id, editorial=editorial
        )

    if assessment_limit is not None and editorial is None:
        # Without a decision log the omissions would be silent.
        return PreparationResult("failed", "assessment_failed", snapshot_id)
    if v2 and read_delivered_identities is None:
        return PreparationResult("failed", "event_history_unavailable", snapshot_id)
    if read_delivered_identities is not None:
        try:
            history = read_delivered_identities(namespace)
            evidence, explained = _resolve_events(evidence, history)
            reasons.update({key: row["reason"] for key, row in explained.items()})
            if editorial is not None and explained:
                # Lets a reviewer check every merge against the kept source.
                editorial["event_matches"] = {
                    key: row["matched"] for key, row in explained.items()
                }
        except Exception as error:
            note(error)
            return PreparationResult("failed", "event_history_unavailable", snapshot_id)
        if not evidence:
            status = "skipped" if collection_complete else "failed"
            return PreparationResult(
                status, "previously_delivered", snapshot_id, editorial=editorial
            )

    try:
        if editorial is not None and assessment_limit is not None:
            chosen = shortlist(evidence, assessment_limit, waiting.held)
            reasons.update(dict.fromkeys(chosen.omitted, NOT_ASSESSED))
            editorial["shortlist"] = {
                "limit": assessment_limit,
                "available": len(evidence),
                "assessed": len(chosen.selected),
                "omitted": chosen.omitted,
            }
            evidence = chosen.selected
        assessments = assess(tuple(evidence.values()))
        for assessment in assessments:
            if (
                assessment.published_at
                != evidence[assessment.candidate_id].published_at
            ):
                raise ValueError("Assessment changed the publication timestamp")
        if any(assessment.unverified for assessment in assessments):
            # A story nobody judged properly cannot justify a quiet day.
            collection_complete = False
        ranked = rank_assessed_candidates(
            evidence.keys(),
            assessments,
            collection_complete=collection_complete,
            held={
                row.candidate_id
                for row in assessments
                if row.launch and waiting.since(row.candidate_id, row.launch)
            },
        )
    except BudgetRefused:
        return PreparationResult("failed", "budget_refused", snapshot_id)
    except Exception as error:
        note(error)
        return PreparationResult("failed", "assessment_failed", snapshot_id)

    by_id = {a.candidate_id: a for a in assessments}
    for key, assessment in by_id.items():
        reasons[key] = assessment.rejection_reason or "lower-ranked"

    def record_launches(selected: str | None) -> None:
        if editorial is not None and day is not None:
            editorial["launches"] = list_launches(
                day, evidence, assessments, reasons, selected, waiting
            )

    attempts: list[str] = []
    operational_failure = False
    for revision in ranked:
        attempts.append(revision)
        source = evidence[revision]
        try:
            proposed = draft(source)
        except BudgetRefused:
            return PreparationResult(
                "failed", "budget_refused", snapshot_id, tuple(attempts)
            )
        except Exception as error:
            note(error)
            if v2:
                return PreparationResult(
                    "failed", "draft_failed", snapshot_id, tuple(attempts)
                )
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
            reasons[revision] = "grounding-rejected"
            continue
        except ValueError as error:
            note(error)
            if v2:
                return PreparationResult(
                    "failed", "draft_failed", snapshot_id, tuple(attempts)
                )
            operational_failure = True
            continue
        if editorial is not None:
            assert isinstance(
                proposed, dict
            )  # prepare_brief validated the exact fields
            reasons[revision] = "selected"
            editorial.update(
                candidate_id=revision,
                canonical_event_id=source.canonical_id,
                focus_area=by_id[revision].domain,
                brief={
                    name: proposed[key].strip() for key, name in BRIEF_NAMES.items()
                },
                word_count=brief.word_count,
                grounding_report={
                    "deterministic_checks_passed": True,
                    "verification_scope": "deterministic_artifacts_only",
                    "violations": [],
                },
            )
            record_launches(revision)
        return PreparationResult(
            "ready", "verified", snapshot_id, tuple(attempts), brief, editorial
        )

    record_launches(None)
    status = "failed" if operational_failure or not collection_complete else "skipped"
    reason = "draft_failed" if operational_failure else "no_verified_candidate"
    return PreparationResult(
        status, reason, snapshot_id, tuple(attempts), editorial=editorial
    )
