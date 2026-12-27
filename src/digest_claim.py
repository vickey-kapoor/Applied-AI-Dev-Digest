"""Ownership-aware, default-locked daily delivery claim stored in Redis (KV).

Guarantees at-most-once duplicate suppression across concurrent GitHub Actions
runners, manual workflow dispatches, and direct production executions:

1. A claim is acquired atomically via Redis ``SET ... NX EX`` right before
   Telegram transmission (born directly in ``sending`` state with an explicit
   ``owner`` token).
2. Claims are **default-locked**: ``sending``, ``claimed``, ``delivered``,
   ``ambiguous_delivery``, missing, malformed, and unreadable claims are NEVER
   deleted by cleanup handlers.
3. A claim may ONLY be released when non-delivery is **positively established**
   (proven ``PreDeliveryError``), transitioning atomically via owner-checked
   compare-and-swap (CAS) to ``pre_delivery_failed`` and then CAS-deleting.
4. No ``force`` flag can delete or bypass an existing daily claim.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import logging
import os
import sys
import uuid

from src.json_exporter import _entry_local_date, load_json
from src.kv_client import (
    kv_compare_and_delete,
    kv_compare_and_set,
    kv_configured,
    kv_get_raw,
    kv_set_if_absent,
)
from src.logger import get_logger
from src.schedule_guard import DIGEST_TIMEZONE, now_local

logger = get_logger(__name__)

# Two days: long enough that an abandoned claim cannot be mistaken for today's
# while today is still running, short enough that the keys do not accumulate.
CLAIM_TTL_SECONDS = 172800

STATUS_CLAIMED = "claimed"
STATUS_SENDING = "sending"
STATUS_PRE_DELIVERY_FAILED = "pre_delivery_failed"
STATUS_DELIVERED = "delivered"
STATUS_AMBIGUOUS = "ambiguous_delivery"

# Statuses that are strictly terminal/locked against downgrade or release.
LOCKED_CLAIM_STATUSES = frozenset(
    {STATUS_DELIVERED, STATUS_AMBIGUOUS, STATUS_SENDING, STATUS_CLAIMED}
)
KNOWN_STATUSES = LOCKED_CLAIM_STATUSES | {STATUS_PRE_DELIVERY_FAILED}

# Owners of claims taken by the prepared delivery path. The attempt ID follows.
PREPARED_OWNER = "prepared-"


@dataclass(frozen=True)
class SendingClaim:
    day: str
    key: str
    owner: str
    payload_hash: str


def payload_hash(message: str) -> str:
    return hashlib.sha256(message.encode("utf-8")).hexdigest()


class ClaimAcquisitionError(RuntimeError):
    """Raised when durable delivery claim acquisition fails (must fail closed)."""


def claim_key(date_iso: str) -> str:
    return f"digest:claim:{date_iso}"


def default_owner() -> str:
    """An Actions rerun can reuse the run ID. Give each attempt its own token."""
    prefix = os.getenv("DIGEST_CLAIM_OWNER") or os.getenv("GITHUB_RUN_ID") or "local"
    return f"{prefix}-{uuid.uuid4().hex}"


def _parse_claim_raw(raw: str | None) -> dict | None:
    """Parse a raw Redis claim string into a dict, or None if missing/malformed."""
    if raw is None or not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _owner_matches(claim_obj: dict, owner: str) -> bool:
    """Check whether `owner` owns `claim_obj`. Missing owner on claim fails closed."""
    stored_owner = claim_obj.get("owner")
    if not isinstance(stored_owner, str) or not stored_owner.strip():
        return False
    return stored_owner == owner


def _completed_previous_legacy_claim(claim: dict, day: str) -> bool:
    """Recognize the old timestamp-only lock with a confirmed same-day receipt."""
    if claim.keys() != {"at"} or not isinstance(claim["at"], str):
        return False
    try:
        began = datetime.fromisoformat(claim["at"])
        if (
            began.utcoffset() is None
            or began.astimezone(DIGEST_TIMEZONE).date().isoformat() != day
        ):
            return False
        matching = [
            entry
            for entry in load_json("digests.json").get("digests", [])
            if _entry_local_date(entry) == day
        ]
        if len(matching) != 1:
            return False
        receipt = matching[0]
        sent = datetime.fromisoformat(receipt["run_at"])
        run_id = receipt.get("workflow_run_id")
        return (
            receipt.get("telegram_sent") is True
            and receipt.get("delivery_status") in (None, "delivered")
            and isinstance(run_id, str)
            and run_id.isdecimal()
            and sent.utcoffset() is not None
            and sent.astimezone(DIGEST_TIMEZONE).date().isoformat() == day
            and began.astimezone(timezone.utc) <= sent.astimezone(timezone.utc)
        )
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return False


def _previous_attempt_blocks(day: str) -> bool:
    # A sender may still be waiting for Telegram across midnight. Check the
    # original lock even if its terminal write or Git export never happened.
    previous = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    raw = kv_get_raw(claim_key(previous))
    if raw is None:
        return False
    prior = _parse_claim_raw(raw)
    if not prior or prior.get("status") not in KNOWN_STATUSES:
        # Older runs left a 48-hour timestamp-only claim after delivery.
        # Only yesterday's confirmed normal delivery can be recognized.
        if prior and _completed_previous_legacy_claim(prior, previous):
            return False
        raise ClaimAcquisitionError("Unreadable previous delivery claim")
    return prior["status"] == STATUS_SENDING or prior.get("crossed_midnight") is True


def _proven_unsent(claim: dict) -> bool:
    """Only a recorded proof of non-delivery on one date may be retried."""
    return (
        claim.get("status") == STATUS_PRE_DELIVERY_FAILED
        and claim.get("crossed_midnight") is not True
    )


def can_send_today(*, retry_unsent: bool = False) -> bool:
    """Return False for contention. Infrastructure failures must fail the job.

    With ``retry_unsent``, a claim whose owner proved that nothing was sent does
    not close the day.
    """
    if not kv_configured():
        raise ClaimAcquisitionError("Redis credentials missing")
    today = now_local().date().isoformat()
    raw = kv_get_raw(claim_key(today))
    if raw is not None:
        claim = _parse_claim_raw(raw)
        if not claim or claim.get("status") not in KNOWN_STATUSES:
            raise ClaimAcquisitionError("Unreadable delivery claim")
        if not (retry_unsent and _proven_unsent(claim)):
            return False
    return not _previous_attempt_blocks(today)


def validate_attempt(handle: SendingClaim, message: str) -> None:
    """Called inside the retry loop, immediately before each HTTP request."""
    current = _parse_claim_raw(kv_get_raw(handle.key))
    if (
        handle.key != claim_key(handle.day)
        or not current
        or current.get("status") != STATUS_SENDING
        or current.get("owner") != handle.owner
        or current.get("payload_hash") != handle.payload_hash
        or payload_hash(message) != handle.payload_hash
        or handle.day != now_local().date().isoformat()
    ):
        raise ClaimAcquisitionError("Stale date, changed payload or lost ownership")


def claim_today(force: bool = False, owner: str | None = None) -> bool:
    """Acquire today's durable claim atomically without EVER deleting an existing claim.

    The ``force`` parameter is intentionally ignored for claim override: maximum
    one topic per day applies equally to scheduled, manual, and forced runs.
    Fails closed (returns False) if KV is required but unconfigured or unreachable.
    """
    today = now_local().date().isoformat()
    claim_owner = (owner or "").strip() or default_owner()

    if force:
        logger.warning(
            "force=True requested for %s, but existing daily delivery claims cannot be bypassed or deleted",
            today,
        )

    if not kv_configured():
        logger.error(
            "KV is required for durable delivery claim on %s but not configured", today
        )
        return False

    payload = {
        "owner": claim_owner,
        "status": STATUS_CLAIMED,
        "at": now_local().isoformat(),
    }
    try:
        acquired = kv_set_if_absent(claim_key(today), payload, CLAIM_TTL_SECONDS)
    except Exception as exc:
        logger.error(
            "Failed to acquire KV claim for %s (%s) — failing closed",
            today,
            type(exc).__name__,
        )
        return False

    if acquired:
        logger.info("Claimed the digest for %s (owner=%s)", today, claim_owner)
    else:
        logger.info("Another run already claimed %s — not sending", today)
    return acquired


def acquire_sending_claim(
    owner: str | None = None,
    *,
    message: str = "",
    expected_day: str | None = None,
    retry_unsent: bool = False,
) -> tuple[bool, SendingClaim]:
    """Bind every subsequent operation to this attempt, even across midnight.

    With ``retry_unsent``, also take over a claim whose owner proved that nothing
    was sent. The caller must check that the day has no other attempt.
    """
    claim_owner = (owner or "").strip() or default_owner()
    today = now_local().date().isoformat()
    if expected_day is not None and expected_day != today:
        raise ClaimAcquisitionError("Local date changed during preparation")
    key = claim_key(today)
    handle = SendingClaim(today, key, claim_owner, payload_hash(message))

    if not kv_configured():
        raise ClaimAcquisitionError(
            f"Durable Redis claim required for {today}, but KV credentials are not configured"
        )

    sending_payload = {
        "owner": claim_owner,
        "payload_hash": handle.payload_hash,
        "status": STATUS_SENDING,
        "at": now_local().isoformat(),
    }
    try:
        if _previous_attempt_blocks(today):
            return False, handle
        acquired = kv_set_if_absent(key, sending_payload, CLAIM_TTL_SECONDS)
    except Exception as exc:
        raise ClaimAcquisitionError(
            f"Could not acquire durable sending claim for {today}: {type(exc).__name__}"
        ) from exc

    if acquired:
        logger.info("Acquired sending claim for %s (owner=%s)", today, claim_owner)
        return True, handle

    # Key already exists: allow transition ONLY if this exact owner holds
    # STATUS_CLAIMED, or the caller retries a proven non-delivery.
    try:
        existing_raw = kv_get_raw(key)
    except Exception as exc:
        raise ClaimAcquisitionError(
            f"Could not inspect existing claim for {today}: {type(exc).__name__}"
        ) from exc

    parsed = _parse_claim_raw(existing_raw)
    if (
        parsed is not None
        and existing_raw is not None
        and (
            (
                parsed.get("status") == STATUS_CLAIMED
                and _owner_matches(parsed, claim_owner)
            )
            or (retry_unsent and _proven_unsent(parsed))
        )
    ):
        try:
            updated = kv_compare_and_set(
                key, existing_raw, sending_payload, CLAIM_TTL_SECONDS
            )
        except Exception as exc:
            raise ClaimAcquisitionError(
                f"Could not transition claim to sending for {today}: {type(exc).__name__}"
            ) from exc
        if updated:
            logger.info(
                "Transitioned claim to sending for %s (owner=%s)", today, claim_owner
            )
            return True, handle

    if not parsed or parsed.get("status") not in KNOWN_STATUSES:
        raise ClaimAcquisitionError("Missing or malformed competing claim")
    existing_status = parsed["status"]
    logger.warning(
        "Refusing delivery for %s: claim already held (status=%s)",
        today,
        existing_status,
    )
    return False, handle


def _transition_owned_claim(
    target_status: str,
    *,
    allowed_from: frozenset[str],
    owner: SendingClaim | str | None = None,
    extra: dict | None = None,
) -> tuple[bool, str | None]:
    """Atomically CAS-transition today's claim if owned by `owner` and in `allowed_from`.

    Returns ``(success, new_raw_json_or_None)``.
    """
    if not kv_configured():
        return False, None

    handle = owner if isinstance(owner, SendingClaim) else None
    claim_owner = handle.owner if handle else (owner or "").strip()
    today = handle.day if handle else now_local().date().isoformat()
    key = handle.key if handle else claim_key(today)

    try:
        existing_raw = kv_get_raw(key)
    except Exception as exc:
        logger.error(
            "Could not read claim %s for transition to %s (%s)",
            key,
            target_status,
            type(exc).__name__,
        )
        return False, None

    parsed = _parse_claim_raw(existing_raw)
    if parsed is None:
        logger.warning(
            "Refusing transition to %s for %s: claim missing or malformed",
            target_status,
            today,
        )
        return False, None

    current_status = parsed.get("status")
    if current_status not in allowed_from:
        logger.warning(
            "Refusing transition %s -> %s for %s (not permitted)",
            current_status,
            target_status,
            today,
        )
        return False, None

    if not _owner_matches(parsed, claim_owner):
        logger.warning(
            "Refusing transition to %s for %s: ownership mismatch",
            target_status,
            today,
        )
        return False, None

    if handle and (
        key != claim_key(today) or parsed.get("payload_hash") != handle.payload_hash
    ):
        return False, None
    now = now_local()
    new_payload = {
        "payload_hash": parsed.get("payload_hash"),
        "crossed_midnight": parsed.get("crossed_midnight", False)
        or now.date().isoformat() != today,
        "owner": claim_owner,
        "status": target_status,
        "at": now.isoformat(),
    }
    if extra:
        new_payload.update(extra)

    try:
        updated = kv_compare_and_set(key, existing_raw, new_payload, CLAIM_TTL_SECONDS)
    except Exception as exc:
        logger.error(
            "CAS transition to %s failed for %s (%s)",
            target_status,
            today,
            type(exc).__name__,
        )
        return False, None

    if not updated:
        logger.warning(
            "CAS conflict transitioning claim for %s to %s", today, target_status
        )
        return False, None

    return True, json.dumps(new_payload)


def mark_delivered_today(
    top_paper_id: str = "", owner: SendingClaim | str | None = None
) -> bool:
    """Atomically mark today's owned sending claim as delivered."""
    ok, _ = _transition_owned_claim(
        STATUS_DELIVERED,
        allowed_from=frozenset({STATUS_SENDING, STATUS_DELIVERED}),
        owner=owner,
        extra={"top_paper_id": top_paper_id or ""},
    )
    if ok:
        logger.info("Marked owned claim as delivered")
    return ok


def mark_ambiguous_today(
    reason: str = "", owner: SendingClaim | str | None = None
) -> bool:
    """Atomically mark today's owned sending claim as ambiguous_delivery."""
    ok, _ = _transition_owned_claim(
        STATUS_AMBIGUOUS,
        allowed_from=frozenset({STATUS_SENDING, STATUS_AMBIGUOUS}),
        owner=owner,
        extra={"reason": (reason or "")[:300]},
    )
    if ok:
        logger.warning(
            "Marked claim as ambiguous_delivery — manual inspection required"
        )
    return ok


def settle_open_claim(day: date, status: str, *, at: datetime, owner: str) -> bool:
    """Close a prepared claim left in ``sending``, from evidence held elsewhere.

    The caller proves the outcome with the durable intent and audit records of
    this day. ``at`` is the time of that evidence, not of this repair, so a late
    repair does not look like a send that crossed midnight.
    """
    if status not in (STATUS_DELIVERED, STATUS_AMBIGUOUS, STATUS_PRE_DELIVERY_FAILED):
        raise ValueError("An open claim can only take a terminal status")
    key = claim_key(day.isoformat())
    raw = kv_get_raw(key)
    claim = _parse_claim_raw(raw)
    if (
        raw is None
        or claim is None
        or claim.get("status") != STATUS_SENDING
        or not owner.startswith(PREPARED_OWNER)
        or not _owner_matches(claim, owner)
    ):
        return False
    local = at.astimezone(DIGEST_TIMEZONE)
    settled = {
        **claim,
        "status": status,
        "crossed_midnight": claim.get("crossed_midnight") is True
        or local.date() != day,
        "at": local.isoformat(),
        "reason": "settled_from_archive",
    }
    return kv_compare_and_set(key, raw, settled, CLAIM_TTL_SECONDS)


def mark_pre_delivery_failed(reason: str, owner: SendingClaim) -> bool:
    """Record that this exact attempt ended before any request was made."""
    ok, _ = _transition_owned_claim(
        STATUS_PRE_DELIVERY_FAILED,
        allowed_from=frozenset({STATUS_SENDING}),
        owner=owner,
        extra={"reason": reason[:300]},
    )
    return ok


def release_pre_delivery_claim(
    reason: str = "", owner: SendingClaim | str | None = None
) -> bool:
    """Release today's claim ONLY when non-delivery is positively established.

    Atomically transitions the owned claim from ``sending``/``claimed`` to
    ``pre_delivery_failed``, then atomically CAS-deletes ONLY that exact
    ``pre_delivery_failed`` payload. Never releases ``delivered``,
    ``ambiguous_delivery``, unowned, malformed, or unreadable claims.
    """
    if not kv_configured():
        return False

    handle = owner if isinstance(owner, SendingClaim) else None
    claim_owner = handle.owner if handle else (owner or "").strip()
    today = handle.day if handle else now_local().date().isoformat()
    key = handle.key if handle else claim_key(today)

    ok, new_raw = _transition_owned_claim(
        STATUS_PRE_DELIVERY_FAILED,
        allowed_from=frozenset(
            {STATUS_CLAIMED, STATUS_SENDING, STATUS_PRE_DELIVERY_FAILED}
        ),
        owner=owner,
        extra={"reason": (reason or "")[:300]},
    )
    if not ok or new_raw is None:
        return False

    try:
        deleted = kv_compare_and_delete(key, new_raw)
    except Exception as exc:
        logger.warning(
            "Could not delete pre_delivery_failed claim for %s (%s) — leaving failed marker",
            today,
            type(exc).__name__,
        )
        return False

    if deleted:
        logger.info("Released pre-delivery claim for %s (owner=%s)", today, claim_owner)
    return deleted


def release_today(owner: SendingClaim | str | None = None) -> bool:
    """Release today's claim ONLY if its persisted status is positively ``pre_delivery_failed``
    and ownership matches.

    Preserves claims whose status is ``sending``, ``claimed``, ``delivered``,
    ``ambiguous_delivery``, missing, malformed, unowned, or unreadable.
    """
    if not kv_configured():
        return False

    handle = owner if isinstance(owner, SendingClaim) else None
    claim_owner = handle.owner if handle else (owner or "").strip()
    today = handle.day if handle else now_local().date().isoformat()
    key = handle.key if handle else claim_key(today)

    try:
        existing_raw = kv_get_raw(key)
    except Exception as exc:
        logger.warning(
            "Could not inspect claim status for %s (%s) — keeping claim locked",
            today,
            type(exc).__name__,
        )
        return False

    parsed = _parse_claim_raw(existing_raw)
    if parsed is None:
        logger.warning(
            "Claim for %s is missing or malformed — refusing to release", today
        )
        return False

    status = parsed.get("status")
    if status != STATUS_PRE_DELIVERY_FAILED:
        logger.warning(
            "Refusing to release claim for %s (status=%r; only %r may be released)",
            today,
            status,
            STATUS_PRE_DELIVERY_FAILED,
        )
        return False

    if not _owner_matches(parsed, claim_owner):
        logger.warning("Refusing to release claim for %s: ownership mismatch", today)
        return False

    try:
        deleted = kv_compare_and_delete(key, existing_raw)
    except Exception as exc:
        logger.warning(
            "CAS delete failed for %s (%s) — keeping claim locked",
            today,
            type(exc).__name__,
        )
        return False

    if deleted:
        logger.info("Released pre_delivery_failed claim for %s", today)
    return deleted


def _log_to_stderr() -> None:
    """Send this process's logging to stderr so stdout carries only CLI output."""
    app = logging.getLogger("ai_research_digest")
    for handler in list(app.handlers):
        app.removeHandler(handler)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)-8s | %(name)s | %(message)s"))
    app.addHandler(handler)


def main() -> int:
    """CLI: `check`, `claim [--owner ID]`, `release [--owner ID]`."""
    _log_to_stderr()

    args = list(sys.argv[1:])
    owner: str | None = None
    filtered: list[str] = []
    i = 0
    while i < len(args):
        if args[i] == "--owner" and i + 1 < len(args):
            owner = args[i + 1]
            i += 2
        elif args[i] == "--force":
            logger.warning(
                "--force is ignored by digest_claim: daily delivery lock cannot be bypassed"
            )
            i += 1
        else:
            filtered.append(args[i])
            i += 1

    if len(filtered) != 1 or filtered[0] not in ("check", "claim", "release"):
        print(
            "usage: python -m src.digest_claim {check|claim [--owner ID]|release [--owner ID]}",
            file=sys.stderr,
        )
        return 2

    cmd = filtered[0]
    if cmd == "check":
        try:
            available = can_send_today()
        except Exception as exc:
            logger.error("Redis preflight failed (%s)", type(exc).__name__)
            return 1
        print("true" if available else "false")
        return 0
    if cmd == "release":
        release_today(owner=owner)
        return 0

    print("true" if claim_today(owner=owner) else "false")
    return 0


if __name__ == "__main__":
    sys.exit(main())
