"""Write a durable daily intent before handing a prepared payload to Telegram."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime
from enum import StrEnum
from zoneinfo import ZoneInfo

from src.kv_client import kv_eval, kv_get_raw, kv_set_if_absent

_CHICAGO = ZoneInfo("America/Chicago")
_CONFLICT = "Conflicting archived delivery proof"
_CONFIRM = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then
  return 0
end
redis.call('SET', KEYS[1], ARGV[2])
return 1
"""


class IntentResult(StrEnum):
    CREATED = "created"
    PENDING = "pending"
    ARCHIVED = "archived"
    BLOCKED = "blocked"


class TerminalOutcome(StrEnum):
    DELIVERED = "delivered"
    AMBIGUOUS = "ambiguous_delivery"
    PROVEN_NON_DELIVERY = "proven_non_delivery"


@dataclass(frozen=True)
class DeliveryIntent:
    day: date
    attempt_id: str
    payload_sha256: str
    canonical_event_id: str

    def __post_init__(self) -> None:
        if (
            type(self.day) is not date
            or not isinstance(self.attempt_id, str)
            or not re.fullmatch(r"[0-9a-f]{32}", self.attempt_id)
            or not isinstance(self.payload_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", self.payload_sha256)
            or not isinstance(self.canonical_event_id, str)
            or not self.canonical_event_id.strip()
        ):
            raise ValueError("Invalid delivery intent")


@dataclass(frozen=True)
class ArchivedIntent:
    """The exact intent and outcome read back from a durable Git commit."""

    intent: DeliveryIntent
    outcome: TerminalOutcome
    git_commit: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.outcome, TerminalOutcome)
            or not isinstance(self.git_commit, str)
            or not re.fullmatch(r"[0-9a-f]{40}", self.git_commit)
        ):
            raise ValueError("Invalid archived delivery proof")


def _key(namespace: str, day: date) -> str:
    digest = hashlib.sha256(namespace.encode("utf-8")).hexdigest()
    return f"delivery:intent:{digest}:{day.isoformat()}"


def _record(intent: DeliveryIntent, archive: ArchivedIntent | None = None) -> dict:
    return {
        "intent": {**asdict(intent), "day": intent.day.isoformat()},
        "archive": (
            {"outcome": archive.outcome.value, "git_commit": archive.git_commit}
            if archive is not None
            else None
        ),
    }


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("Repeated delivery intent field")
    return record


def _load(raw: str, day: date) -> tuple[DeliveryIntent, ArchivedIntent | None]:
    record = json.loads(raw, object_pairs_hook=_unique_keys)
    if not isinstance(record, dict) or record.keys() != {"intent", "archive"}:
        raise ValueError("Invalid persisted delivery intent")
    try:
        data = record["intent"]
        intent = DeliveryIntent(**{**data, "day": date.fromisoformat(data["day"])})
        archive = record["archive"]
        if intent.day != day or data["day"] != day.isoformat():
            raise ValueError("Wrong delivery intent day")
        if archive is None:
            return intent, None
        if archive.keys() != {"outcome", "git_commit"}:
            raise ValueError("Invalid persisted archive proof")
        proof = ArchivedIntent(
            intent, TerminalOutcome(archive["outcome"]), archive["git_commit"]
        )
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise ValueError("Invalid persisted delivery intent") from error
    return intent, proof


def read_delivery_intent(
    namespace: str, day: date
) -> tuple[DeliveryIntent, ArchivedIntent | None] | None:
    """Read the pending fence and any archived outcome for reconciliation."""
    raw = kv_get_raw(_key(namespace, day))
    return None if raw is None else _load(raw, day)


def begin_delivery_intent(
    namespace: str, intent: DeliveryIntent, *, now: datetime
) -> IntentResult:
    """Fence transport before the first send.

    Call after claiming delivery and before the first transport attempt. Only
    CREATED allows the runner to continue toward transport, subject to the
    existing clock and claim ownership checks. If the initial Redis reply is
    lost, reading back the same intent returns PENDING and prevents any send.
    """
    if now.utcoffset() is None or now.astimezone(_CHICAGO).date() != intent.day:
        raise ValueError("Delivery intent must use the current Chicago day")
    key = _key(namespace, intent.day)
    if kv_set_if_absent(key, _record(intent)):
        return IntentResult.CREATED
    raw = kv_get_raw(key)
    if raw is None:
        raise RuntimeError("Delivery intent missing after an occupied key response")
    persisted, archive = _load(raw, intent.day)
    if persisted != intent:
        return IntentResult.BLOCKED
    return IntentResult.PENDING if archive is None else IntentResult.ARCHIVED


def replace_unsent_intent(
    namespace: str, unsent: DeliveryIntent, intent: DeliveryIntent, *, now: datetime
) -> bool:
    """Swap the fence of an attempt that provably never sent for a new attempt.

    The caller must hold the daily claim and have read durable evidence of the
    non-delivery. The day stays fenced throughout, and a competing change fails.
    """
    if (
        now.utcoffset() is None
        or now.astimezone(_CHICAGO).date() != intent.day
        or intent.day != unsent.day
        or intent.attempt_id == unsent.attempt_id
    ):
        raise ValueError("Invalid replacement delivery intent")
    key = _key(namespace, intent.day)
    raw = kv_get_raw(key)
    if raw is None:
        return False
    persisted, archive = _load(raw, intent.day)
    if persisted != unsent or (
        archive is not None
        and archive.outcome is not TerminalOutcome.PROVEN_NON_DELIVERY
    ):
        return False
    result = kv_eval(_CONFIRM, [key], [raw, json.dumps(_record(intent))])
    if type(result) is not int or result not in (0, 1):
        raise ValueError("Invalid delivery intent replacement acknowledgement")
    return result == 1


def confirm_delivery_intent(namespace: str, archive: ArchivedIntent) -> bool:
    """Confirm exact read-back archive evidence; leave the daily fence in place.

    The caller must verify the whole archived intent and terminal outcome in
    the named durable commit before calling. The journal itself performs no
    Git I/O. Confirmed and unresolved intents both retain the daily fence,
    so archive confirmation alone can never reopen the day.
    """
    intent = archive.intent
    key = _key(namespace, intent.day)
    raw = kv_get_raw(key)
    if raw is None:
        return False
    persisted, existing_archive = _load(raw, intent.day)
    if persisted != intent:
        return False
    if existing_archive is not None:
        if existing_archive.outcome != archive.outcome:
            raise ValueError(_CONFLICT)
        return True
    result = kv_eval(_CONFIRM, [key], [raw, json.dumps(_record(intent, archive))])
    if type(result) is not int or result not in (0, 1):
        raise ValueError("Invalid delivery intent confirmation acknowledgement")
    return result == 1
