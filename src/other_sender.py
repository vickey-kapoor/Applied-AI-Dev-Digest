"""Remember deliveries that only the current sender's daily claim proves.

That sender records a delivery in Redis first and in its ledger later. If the
ledger write is lost, the claim is the only evidence, and it expires in two days.
"""

import json
from datetime import date

from src.collection_store import _hash
from src.digest_claim import PREPARED_OWNER, claim_key
from src.kv_client import kv_compare_and_set_persistent, kv_get_raw, kv_set_if_absent
from src.openai_call import unique_fields

_SENT = {"delivered", "ambiguous_delivery"}


def _key(namespace: str) -> str:
    return f"digest:other-sender:{_hash(namespace)}"


def _load(raw: str | None) -> dict[str, dict[str, str]]:
    if raw is None:
        return {}
    days = json.loads(raw, object_pairs_hook=unique_fields)
    if not isinstance(days, dict) or any(
        set(record) != {"status", "top_paper_id"} or record["status"] not in _SENT
        for record in days.values()
    ):
        raise ValueError("Invalid record of the other sender's deliveries")
    return days


def read_other_deliveries(namespace: str) -> dict[str, dict[str, str]]:
    """Return the status and story ID by local day."""
    return _load(kv_get_raw(_key(namespace)))


def remember_other_delivery(namespace: str, day: date) -> None:
    """Keep what another sender's claim proves about this day, without expiry."""
    claimed = kv_get_raw(claim_key(day.isoformat()))
    if claimed is None:
        return
    claim = json.loads(claimed, object_pairs_hook=unique_fields)
    if claim.get("status") not in _SENT or str(claim.get("owner")).startswith(
        PREPARED_OWNER
    ):
        return
    record = {
        "status": claim["status"],
        "top_paper_id": str(claim.get("top_paper_id") or ""),
    }
    key = _key(namespace)
    for _ in range(4):
        raw = kv_get_raw(key)
        days = _load(raw)
        if days.get(day.isoformat()) == record:
            return
        days[day.isoformat()] = record
        if (
            kv_set_if_absent(key, days)
            if raw is None
            else kv_compare_and_set_persistent(key, raw, days)
        ):
            return
    raise RuntimeError("The other sender's record changed during every attempt")
