"""Record that a morning ended without an attempt that could have arrived."""

import json
from collections.abc import Callable
from datetime import date, datetime

from src.collection_store import _hash, _utc
from src.delivery_intent import TerminalOutcome, read_delivery_intent
from src.digest_claim import STATUS_PRE_DELIVERY_FAILED, claim_key
from src.kv_client import kv_eval, kv_get_raw
from src.openai_call import unique_fields
from src.pending_archive import recorded_archive_events
from src.preparation_state import read_preparation

_TTL = 14 * 24 * 60 * 60
# One step: runners with different clocks may close the day and claim it at once.
# The sender checks for a missed record after it has the claim.
_CLOSE = """
local claim = redis.call('GET', KEYS[1])
if (claim or '') ~= ARGV[1] then
  return 0
end
if not redis.call('SET', KEYS[2], ARGV[2], 'NX', 'EX', tonumber(ARGV[3])) then
  return 0
end
return 1
"""


def _key(namespace: str, day: date) -> str:
    return f"digest:missed:{_hash(namespace)}:{day.isoformat()}"


def read_missed(namespace: str, day: date) -> dict | None:
    raw = kv_get_raw(_key(namespace, day))
    if raw is None:
        return None
    record = json.loads(raw, object_pairs_hook=unique_fields)
    if (
        not isinstance(record, dict)
        or record.keys() != {"day", "reason", "recorded_at"}
        or record["day"] != day.isoformat()
        or not isinstance(record["reason"], str)
        or not record["reason"].strip()
        or datetime.fromisoformat(record["recorded_at"]).utcoffset() is None
    ):
        raise ValueError("Invalid missed delivery record")
    return record


def _possibly_sent(namespace: str, day: date, raw: str | None) -> bool:
    """Either sender's claim or an attempt without proof rules out a missed day."""
    if (
        raw is not None
        and json.loads(raw, object_pairs_hook=unique_fields).get("status")
        != STATUS_PRE_DELIVERY_FAILED
    ):
        return True
    fence = read_delivery_intent(namespace, day)
    if fence is None:
        return False
    intent, proof = fence
    if proof is not None:
        return proof.outcome is not TerminalOutcome.PROVEN_NON_DELIVERY
    return [
        event.event_type
        for event in recorded_archive_events(namespace, day)
        if event.attempt_id == intent.attempt_id and event.event_type != "claimed"
    ] != ["proven_non_delivery"]


def close_if_missed(
    namespace: str,
    day: date,
    now: datetime,
    *,
    preparation_closed: datetime,
    delivery_closed: datetime,
    closed_elsewhere: Callable[[], bool] = lambda: False,
) -> dict | None:
    """Close a day that can no longer send, and return its permanent record.

    A ready brief is missed when the delivery window ends. Without one, the day
    is already missed when no stage may prepare it any more. A justified skip,
    a running preparation and any possible transmission are never missed. The
    optional ledger check runs last, only when a record is about to be written.
    """
    existing = read_missed(namespace, day)
    if existing is not None:
        return existing
    prepared = read_preparation(namespace, day)
    status = "missing" if prepared is None else prepared["status"]
    if status == "skipped" or now < (
        delivery_closed if status == "ready" else preparation_closed
    ):
        return None
    if (
        prepared is not None
        and status == "processing"
        and now < datetime.fromisoformat(prepared["expires_at"])
    ):
        return None
    claim = kv_get_raw(claim_key(day.isoformat()))
    if _possibly_sent(namespace, day, claim) or closed_elsewhere():
        return None
    if prepared is None or status == "processing":
        reason = f"preparation_{status}"
    elif status == "failed":
        reason = f"preparation_failed:{prepared['reason']}"
    elif read_delivery_intent(namespace, day) is None:
        reason = "not_sent"
    else:
        reason = "rejected"
    record = {"day": day.isoformat(), "reason": reason, "recorded_at": _utc(now)}
    reply = kv_eval(
        _CLOSE,
        [claim_key(day.isoformat()), _key(namespace, day)],
        [claim or "", json.dumps(record), str(_TTL)],
    )
    if type(reply) is not int or reply not in (0, 1):
        raise ValueError("Invalid missed delivery acknowledgement")
    # Without our write, another run closed the day or has just claimed it.
    return record if reply == 1 else read_missed(namespace, day)
