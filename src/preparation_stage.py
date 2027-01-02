"""Run the preparation stage using scheduled collection slots and a fenced lease."""

from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from src.collect_digest import collection_run_id
from src.collection_runner import read_run
from src.collection_store import _utc
from src.daily_snapshot import _CHICAGO, freeze_from_collection_runs
from src.editorial_scope import VERSION
from src.editorial_selection import EditorialAssessment
from src.failure_notes import note
from src.preparation_state import (
    PreparationLease,
    acquire_preparation,
    publish_ready,
    read_preparation,
    record_failure,
    record_skip,
)
from src.prepare_snapshot import (
    PreparationEvidence,
    PreparationResult,
    prepare_snapshot,
)
from src.waiting_launches import Waiting, read_waiting


@dataclass(frozen=True)
class PreparationStageResult:
    status: Literal["ready", "skipped", "failed", "busy"]
    reason: str
    snapshot_id: str | None = None


def _manifests(
    namespace: str,
    slots: Iterable[datetime],
    cutoff: datetime,
    expected_sources: tuple[str, ...],
) -> Iterator[dict]:
    normalized = sorted({datetime.fromisoformat(_utc(slot)) for slot in slots})
    for slot in normalized:
        if slot > cutoff:
            break
        manifest = read_run(namespace, collection_run_id(slot))
        if manifest is None:
            # A missing newer slot must not make an older healthy run appear current.
            yield {
                "run": {"started_at": _utc(slot), "sources": expected_sources},
                "observations": {},
            }
            continue
        header = manifest["run"]
        if (
            datetime.fromisoformat(_utc(datetime.fromisoformat(header["started_at"])))
            != slot
        ):
            raise ValueError("Collection manifest does not match its scheduled slot")
        if not set(manifest["observations"]) <= set(header["sources"]):
            raise ValueError(
                "Collection manifest contains observations outside its registry"
            )
        # Sources absent from an earlier registry version count as pending.
        yield {**manifest, "run": {**header, "sources": expected_sources}}


def _commit(
    lease: PreparationLease,
    finished_at: datetime,
    result: PreparationResult,
    snapshot_id: str,
    verifier_version: str,
    usage: dict | None = None,
    code_commit: str | None = None,
) -> PreparationStageResult:
    if result.snapshot_id not in (None, snapshot_id):
        saved = record_failure(
            lease, finished_at, reason="snapshot_changed", usage=usage
        )
        status = PreparationStageResult("failed", "snapshot_changed", snapshot_id)
    elif result.status == "ready" and result.brief is not None:
        saved = publish_ready(
            lease,
            finished_at,
            verified_payload=result.brief.payload,
            evidence_revision=result.brief.evidence_revision,
            verifier_version=verifier_version,
            editorial=result.editorial,
            usage=usage,
            code_commit=code_commit,
        )
        status = PreparationStageResult("ready", "verified", snapshot_id)
    elif result.status == "skipped":
        # Keep diagnostics limited to names that don't contain model/source data.
        reason = (
            result.reason
            if result.reason in {"empty_collection", "previously_delivered"}
            else "no_verified_candidate"
        )
        saved = record_skip(
            lease,
            finished_at,
            reason=reason,
            editorial=result.editorial,
            usage=usage,
        )
        status = PreparationStageResult("skipped", reason, snapshot_id)
    else:
        known_failures = {
            "policy_mismatch",
            "snapshot_missing",
            "evidence_unavailable",
            "event_history_unavailable",
            "empty_collection",
            "assessment_failed",
            "draft_failed",
            "budget_refused",
            "no_verified_candidate",
        }
        reason = (
            result.reason if result.reason in known_failures else "preparation_failed"
        )
        saved = record_failure(lease, finished_at, reason=reason, usage=usage)
        status = PreparationStageResult("failed", reason, snapshot_id)
    if not saved:
        return PreparationStageResult("busy", "lease_lost", snapshot_id)
    return status


def run_preparation(
    namespace: str,
    cutoff: datetime,
    *,
    collection_slots: Iterable[datetime],
    expected_sources: Collection[str],
    policy_version: str,
    verifier_version: str,
    lease_for: timedelta,
    clock: Callable[[], datetime],
    assess: Callable[[tuple[PreparationEvidence, ...]], Sequence[EditorialAssessment]],
    draft: Callable[[PreparationEvidence], object],
    read_delivered_identities: Callable[[str], Collection[str]],
    assessment_limit: int | None = None,
    read_usage: Callable[[], dict] | None = None,
    code_commit: str | None = None,
) -> PreparationStageResult:
    """Freeze collection once, then atomically record the outcome of its owner."""
    cutoff = datetime.fromisoformat(_utc(cutoff))
    day = cutoff.astimezone(_CHICAGO).date()
    if (
        not namespace.strip()
        or not expected_sources
        or not policy_version.strip()
        or not verifier_version.strip()
    ):
        raise ValueError("Preparation configuration is incomplete")

    try:
        started = datetime.fromisoformat(_utc(clock()))
        if started < cutoff:
            return PreparationStageResult("busy", "before_cutoff")
        current = read_preparation(namespace, day)
        if current is not None:
            if current["status"] in {"ready", "skipped"} and (
                current.get("editorial", {}).get("policy_version") == VERSION
            ) != (policy_version == VERSION):
                return PreparationStageResult("failed", "policy_mismatch")
            # Terminal outcomes remain authoritative even if the snapshot expired.
            if current["status"] == "ready":
                return PreparationStageResult(
                    "ready", "already_prepared", current["snapshot_id"]
                )
            if current["status"] == "skipped":
                return PreparationStageResult(
                    "skipped", "already_prepared", current["snapshot_id"]
                )
        sources = tuple(sorted(set(expected_sources)))
        waiting = (
            read_waiting(namespace, day) if policy_version == VERSION else Waiting()
        )
        snapshot = freeze_from_collection_runs(
            namespace,
            cutoff,
            _manifests(namespace, collection_slots, cutoff, sources),
            expected_sources=sources,
            policy_version=policy_version,
            held=waiting.held,
        )
        if snapshot["inputs"]["policy_version"] != policy_version and VERSION in (
            policy_version,
            snapshot["inputs"]["policy_version"],
        ):
            return PreparationStageResult("failed", "policy_mismatch")
        lease = acquire_preparation(
            namespace, day, datetime.fromisoformat(_utc(clock())), lease_for
        )
    except Exception as error:
        note(error)
        return PreparationStageResult("failed", "snapshot_or_lease_unavailable")

    snapshot_id = snapshot["id"]
    if lease is None:
        return PreparationStageResult("busy", "preparation_owned", snapshot_id)

    try:
        coverage = snapshot["inputs"]["coverage"]
        result = prepare_snapshot(
            namespace,
            day,
            collection_complete=bool(coverage)
            and all(status == "confirmed" for status in coverage.values()),
            v2=policy_version == VERSION,
            assess=assess,
            draft=draft,
            read_delivered_identities=read_delivered_identities,
            assessment_limit=assessment_limit,
            waiting=waiting,
        )
    except Exception as error:
        note(error)
        result = PreparationResult("failed", "preparation_failed", snapshot_id)

    usage = None
    if read_usage is not None:
        try:
            usage = read_usage()
        except Exception as error:
            note(error)
            # The spending record itself stays in Redis. Never lose the outcome.
            usage = {"unavailable": True}

    try:
        return _commit(
            lease, clock(), result, snapshot_id, verifier_version, usage, code_commit
        )
    except Exception as error:
        note(error)
        return PreparationStageResult(
            "failed", "outcome_write_unconfirmed", snapshot_id
        )
