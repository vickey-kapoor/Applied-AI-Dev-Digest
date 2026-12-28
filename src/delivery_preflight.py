"""Check prepared delivery inputs before acquiring a claim."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from zoneinfo import ZoneInfo

from src.collection_store import read_revision
from src.constants import TELEGRAM_MAX_MESSAGE_LENGTH
from src.daily_snapshot import read_snapshot
from src.digest_claim import payload_hash
from src.failure_notes import note
from src.preparation_state import read_preparation
from src.prepared_brief import payload_cites_primary_source
from src.url_guard import check_url_shape

_CHICAGO = ZoneInfo("America/Chicago")


@dataclass(frozen=True)
class PreparedDelivery:
    day: date
    payload: str
    payload_sha256: str
    primary_source: str
    evidence_revision: str


class DeliveryRefusal(str, Enum):
    MISSING_PREPARATION = "missing_preparation"
    INVALID_PREPARATION = "invalid_preparation"
    NOT_READY = "not_ready"
    WRONG_DAY = "wrong_day"
    UNSUPPORTED_VERIFIER = "unsupported_verifier"
    INVALID_PAYLOAD = "invalid_payload"
    INVALID_EVIDENCE = "invalid_evidence"
    INVALID_RECORD = "invalid_record"
    STORAGE_UNAVAILABLE = "storage_unavailable"


def preflight_prepared_delivery(
    namespace: str,
    now: datetime,
    *,
    verifier_version: str,
    verify_record: Callable[[dict, dict], bool] | None = None,
) -> PreparedDelivery | DeliveryRefusal:
    """Load and verify today's ready payload and frozen evidence before claim acquisition.

    An optional check receives the exact record and evidence that will be used.
    """
    return _evaluate(
        _local_day(now),
        verifier_version,
        load_preparation=lambda day: read_preparation(namespace, day),
        load_snapshot=lambda day: read_snapshot(namespace, day),
        load_revision=lambda revision: read_revision(namespace, revision),
        verify_record=verify_record,
    )


@dataclass(frozen=True)
class ShadowDeliveryReport:
    """A metadata-only result. A missing refusal means preflight would allow sending."""

    day: date
    refusal: DeliveryRefusal | None
    payload_sha256: str | None = None
    evidence_revision: str | None = None


def evaluate_shadow_delivery(
    now: datetime,
    *,
    verifier_version: str,
    preparations: dict[date, dict],
    snapshots: dict[date, dict],
    revisions: dict[str, dict[str, str | bool]],
) -> ShadowDeliveryReport:
    """Replay delivery preflight with supplied data and return an audit-safe result.

    Only in-memory lookups are used. A successful report represents preflight
    eligibility and leaves time-window and claim acquisition to later stages.
    """
    day = _local_day(now)
    result = _evaluate(
        day,
        verifier_version,
        load_preparation=preparations.get,
        load_snapshot=snapshots.get,
        load_revision=revisions.__getitem__,
    )
    if isinstance(result, DeliveryRefusal):
        return ShadowDeliveryReport(day, result)
    return ShadowDeliveryReport(
        day, None, result.payload_sha256, result.evidence_revision
    )


def _local_day(now: datetime) -> date:
    if now.utcoffset() is None:
        raise ValueError("Delivery time must include a timezone")
    return now.astimezone(_CHICAGO).date()


def _evaluate(
    day: date,
    verifier_version: str,
    *,
    load_preparation: Callable[[date], dict | None],
    load_snapshot: Callable[[date], dict | None],
    load_revision: Callable[[str], dict[str, str | bool]],
    verify_record: Callable[[dict, dict], bool] | None = None,
) -> PreparedDelivery | DeliveryRefusal:
    if not verifier_version.strip():
        raise ValueError("A trusted verifier version is required")

    try:
        prepared = load_preparation(day)
    except (OSError, RuntimeError) as error:
        note(error)
        return DeliveryRefusal.STORAGE_UNAVAILABLE
    except (KeyError, TypeError, ValueError) as error:
        note(error)
        return DeliveryRefusal.INVALID_PREPARATION
    if prepared is None:
        return DeliveryRefusal.MISSING_PREPARATION
    if prepared.get("day") != day.isoformat():
        return DeliveryRefusal.WRONG_DAY
    if prepared.get("status") != "ready":
        return DeliveryRefusal.NOT_READY
    if prepared.get("verifier_version") != verifier_version:
        return DeliveryRefusal.UNSUPPORTED_VERIFIER

    payload = prepared.get("payload")
    if (
        not isinstance(payload, str)
        or not payload.strip()
        or len(payload) > TELEGRAM_MAX_MESSAGE_LENGTH
        or payload_hash(payload) != prepared.get("payload_sha256")
    ):
        return DeliveryRefusal.INVALID_PAYLOAD

    revision = prepared.get("evidence_revision")
    try:
        snapshot = load_snapshot(day)
        if (
            not isinstance(revision, str)
            or snapshot is None
            or snapshot["id"] != prepared.get("snapshot_id")
            or revision not in snapshot["inputs"]["revisions"]
        ):
            return DeliveryRefusal.INVALID_EVIDENCE
        evidence = load_revision(revision)
        primary = evidence["source_url"]
        evidence_text = evidence["evidence"]
        if (
            not isinstance(primary, str)
            or not isinstance(evidence_text, str)
            or not evidence_text.strip()
            or not payload_cites_primary_source(payload, primary)
        ):
            return DeliveryRefusal.INVALID_EVIDENCE
        check_url_shape(primary)
    except (KeyError, TypeError, ValueError) as error:
        note(error)
        return DeliveryRefusal.INVALID_EVIDENCE
    except (OSError, RuntimeError) as error:
        note(error)
        return DeliveryRefusal.STORAGE_UNAVAILABLE

    if verify_record is not None and verify_record(prepared, evidence) is not True:
        return DeliveryRefusal.INVALID_RECORD
    return PreparedDelivery(day, payload, prepared["payload_sha256"], primary, revision)
