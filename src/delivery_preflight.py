"""Check prepared delivery inputs before acquiring a claim."""

from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from zoneinfo import ZoneInfo

from src.collection_store import read_revision
from src.constants import TELEGRAM_MAX_MESSAGE_LENGTH
from src.daily_snapshot import read_snapshot
from src.digest_claim import payload_hash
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
    STORAGE_UNAVAILABLE = "storage_unavailable"


def preflight_prepared_delivery(
    namespace: str, now: datetime, *, verifier_version: str
) -> PreparedDelivery | DeliveryRefusal:
    """Load and verify today's ready payload and frozen evidence before claim acquisition."""
    if now.utcoffset() is None:
        raise ValueError("Delivery time must include a timezone")
    if not verifier_version.strip():
        raise ValueError("A trusted verifier version is required")

    day = now.astimezone(_CHICAGO).date()
    try:
        prepared = read_preparation(namespace, day)
    except (OSError, RuntimeError):
        return DeliveryRefusal.STORAGE_UNAVAILABLE
    except (KeyError, TypeError, ValueError):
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
        snapshot = read_snapshot(namespace, day)
        if (
            not isinstance(revision, str)
            or snapshot is None
            or snapshot["id"] != prepared.get("snapshot_id")
            or revision not in snapshot["inputs"]["revisions"]
        ):
            return DeliveryRefusal.INVALID_EVIDENCE
        evidence = read_revision(namespace, revision)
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
    except (KeyError, TypeError, ValueError):
        return DeliveryRefusal.INVALID_EVIDENCE
    except (OSError, RuntimeError):
        return DeliveryRefusal.STORAGE_UNAVAILABLE

    return PreparedDelivery(day, payload, prepared["payload_sha256"], primary, revision)
