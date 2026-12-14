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

import json
import logging
import os
import sys
import uuid

from src.kv_client import (
    kv_compare_and_delete,
    kv_compare_and_set,
    kv_configured,
    kv_get_raw,
    kv_set_if_absent,
)
from src.logger import get_logger
from src.schedule_guard import now_local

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
LOCKED_CLAIM_STATUSES = frozenset({STATUS_DELIVERED, STATUS_AMBIGUOUS, STATUS_SENDING, STATUS_CLAIMED})

# Process-local fallback owner when neither DIGEST_CLAIM_OWNER nor GITHUB_RUN_ID is set.
_PROCESS_OWNER = f"local-{uuid.uuid4().hex[:12]}"


class ClaimAcquisitionError(RuntimeError):
    """Raised when durable delivery claim acquisition fails (must fail closed)."""


def claim_key(date_iso: str) -> str:
    return f"digest:claim:{date_iso}"


def default_owner() -> str:
    """Return the stable ownership token for the current execution."""
    return (
        os.getenv("DIGEST_CLAIM_OWNER", "").strip()
        or os.getenv("GITHUB_RUN_ID", "").strip()
        or _PROCESS_OWNER
    )


def is_claim_required() -> bool:
    """Durable Redis claims are REQUIRED for every real production send (including direct runs).

    Only explicit test/local opt-out ``ALLOW_UNCLAIMED_LOCAL_SEND=true`` (when KV is
    not configured and not running in GitHub Actions) permits bypassing durable claims.
    """
    if kv_configured():
        return True
    if os.getenv("GITHUB_ACTIONS", "").strip().lower() == "true":
        return True
    if os.getenv("REQUIRE_DURABLE_CLAIM", "").strip().lower() in ("1", "true", "yes"):
        return True
    if os.getenv("ALLOW_UNCLAIMED_LOCAL_SEND", "").strip().lower() in ("1", "true", "yes"):
        return False
    return True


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


def can_send_today() -> bool:
    """Read-only pre-flight check: True ONLY when today has no existing claim.

    Fails closed (returns False) if any claim exists (regardless of status or
    malformation), if KV is required but unconfigured, or if KV is unreachable.
    """
    if not kv_configured():
        if is_claim_required():
            logger.error("KV is required for durable delivery claims but not configured")
            return False
        return True

    today = now_local().date().isoformat()
    key = claim_key(today)
    try:
        raw = kv_get_raw(key)
    except Exception as exc:
        logger.error("Could not inspect claim %s (%s) — failing closed", key, type(exc).__name__)
        return False

    if raw is None:
        return True

    parsed = _parse_claim_raw(raw)
    status = parsed.get("status") if isinstance(parsed, dict) else "malformed"
    logger.info("Existing claim for %s blocks delivery (status=%s)", today, status)
    return False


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
        if is_claim_required():
            logger.error("KV is required for durable delivery claim on %s but not configured", today)
            return False
        logger.warning("KV is not configured — local run proceeding without durable claim")
        return True

    payload = {
        "owner": claim_owner,
        "status": STATUS_CLAIMED,
        "at": now_local().isoformat(),
    }
    try:
        acquired = kv_set_if_absent(claim_key(today), payload, CLAIM_TTL_SECONDS)
    except Exception as exc:
        logger.error("Failed to acquire KV claim for %s (%s) — failing closed", today, type(exc).__name__)
        return False

    if acquired:
        logger.info("Claimed the digest for %s (owner=%s)", today, claim_owner)
    else:
        logger.info("Another run already claimed %s — not sending", today)
    return acquired


def acquire_sending_claim(owner: str | None = None) -> tuple[bool, str]:
    """Atomically acquire or transition today's claim into ``sending`` right before Telegram send.

    Returns ``(True, owner)`` ONLY when this caller holds an active durable
    ``sending`` claim (or KV is not required in local non-production runs).
    Returns ``(False, owner)`` when another run already holds today's claim or
    today was already delivered/ambiguous.
    Raises ``ClaimAcquisitionError`` when KV is required and unavailable/unconfigured.
    """
    claim_owner = (owner or "").strip() or default_owner()
    today = now_local().date().isoformat()
    key = claim_key(today)

    if not kv_configured():
        if is_claim_required():
            raise ClaimAcquisitionError(
                f"Durable Redis claim required for {today}, but KV credentials are not configured"
            )
        logger.warning("KV is not configured — local run proceeding without durable claim")
        return True, claim_owner

    sending_payload = {
        "owner": claim_owner,
        "status": STATUS_SENDING,
        "at": now_local().isoformat(),
    }
    try:
        acquired = kv_set_if_absent(key, sending_payload, CLAIM_TTL_SECONDS)
    except Exception as exc:
        raise ClaimAcquisitionError(
            f"Could not acquire durable sending claim for {today}: {type(exc).__name__}: {exc}"
        ) from exc

    if acquired:
        logger.info("Acquired sending claim for %s (owner=%s)", today, claim_owner)
        return True, claim_owner

    # Key already exists: allow transition ONLY if this exact owner holds STATUS_CLAIMED.
    try:
        existing_raw = kv_get_raw(key)
    except Exception as exc:
        raise ClaimAcquisitionError(
            f"Could not inspect existing claim for {today}: {type(exc).__name__}: {exc}"
        ) from exc

    parsed = _parse_claim_raw(existing_raw)
    if (
        parsed is not None
        and parsed.get("status") == STATUS_CLAIMED
        and _owner_matches(parsed, claim_owner)
    ):
        try:
            updated = kv_compare_and_set(key, existing_raw, sending_payload, CLAIM_TTL_SECONDS)
        except Exception as exc:
            raise ClaimAcquisitionError(
                f"Could not transition claim to sending for {today}: {type(exc).__name__}: {exc}"
            ) from exc
        if updated:
            logger.info("Transitioned claim to sending for %s (owner=%s)", today, claim_owner)
            return True, claim_owner

    existing_status = parsed.get("status") if isinstance(parsed, dict) else "malformed_or_missing"
    logger.warning(
        "Refusing delivery for %s: claim already held (status=%s)",
        today,
        existing_status,
    )
    return False, claim_owner


def _transition_owned_claim(
    target_status: str,
    *,
    allowed_from: frozenset[str],
    owner: str | None = None,
    extra: dict | None = None,
) -> tuple[bool, str | None]:
    """Atomically CAS-transition today's claim if owned by `owner` and in `allowed_from`.

    Returns ``(success, new_raw_json_or_None)``.
    """
    if not kv_configured():
        return False, None

    claim_owner = (owner or "").strip() or default_owner()
    today = now_local().date().isoformat()
    key = claim_key(today)

    try:
        existing_raw = kv_get_raw(key)
    except Exception as exc:
        logger.error("Could not read claim %s for transition to %s (%s)", key, target_status, type(exc).__name__)
        return False, None

    parsed = _parse_claim_raw(existing_raw)
    if parsed is None:
        logger.warning("Refusing transition to %s for %s: claim missing or malformed", target_status, today)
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

    new_payload = {
        "owner": claim_owner,
        "status": target_status,
        "at": now_local().isoformat(),
    }
    if extra:
        new_payload.update(extra)

    try:
        updated = kv_compare_and_set(key, existing_raw, new_payload, CLAIM_TTL_SECONDS)
    except Exception as exc:
        logger.error("CAS transition to %s failed for %s (%s)", target_status, today, type(exc).__name__)
        return False, None

    if not updated:
        logger.warning("CAS conflict transitioning claim for %s to %s", today, target_status)
        return False, None

    return True, json.dumps(new_payload)


def mark_delivered_today(top_paper_id: str = "", owner: str | None = None) -> bool:
    """Atomically mark today's owned sending claim as delivered."""
    ok, _ = _transition_owned_claim(
        STATUS_DELIVERED,
        allowed_from=frozenset({STATUS_SENDING, STATUS_DELIVERED}),
        owner=owner,
        extra={"top_paper_id": top_paper_id or ""},
    )
    if ok:
        logger.info("Marked claim as delivered for %s", now_local().date().isoformat())
    return ok


def mark_ambiguous_today(reason: str = "", owner: str | None = None) -> bool:
    """Atomically mark today's owned sending claim as ambiguous_delivery."""
    ok, _ = _transition_owned_claim(
        STATUS_AMBIGUOUS,
        allowed_from=frozenset({STATUS_SENDING, STATUS_AMBIGUOUS}),
        owner=owner,
        extra={"reason": (reason or "")[:300]},
    )
    if ok:
        logger.warning(
            "Marked claim as ambiguous_delivery for %s — manual inspection required",
            now_local().date().isoformat(),
        )
    return ok


def release_pre_delivery_claim(reason: str = "", owner: str | None = None) -> bool:
    """Release today's claim ONLY when non-delivery is positively established.

    Atomically transitions the owned claim from ``sending``/``claimed`` to
    ``pre_delivery_failed``, then atomically CAS-deletes ONLY that exact
    ``pre_delivery_failed`` payload. Never releases ``delivered``,
    ``ambiguous_delivery``, unowned, malformed, or unreadable claims.
    """
    if not kv_configured():
        return False

    claim_owner = (owner or "").strip() or default_owner()
    today = now_local().date().isoformat()
    key = claim_key(today)

    ok, new_raw = _transition_owned_claim(
        STATUS_PRE_DELIVERY_FAILED,
        allowed_from=frozenset({STATUS_CLAIMED, STATUS_SENDING, STATUS_PRE_DELIVERY_FAILED}),
        owner=claim_owner,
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


def release_today(owner: str | None = None) -> bool:
    """Release today's claim ONLY if its persisted status is positively ``pre_delivery_failed``
    and ownership matches.

    Preserves claims whose status is ``sending``, ``claimed``, ``delivered``,
    ``ambiguous_delivery``, missing, malformed, unowned, or unreadable.
    """
    if not kv_configured():
        return False

    claim_owner = (owner or "").strip() or default_owner()
    today = now_local().date().isoformat()
    key = claim_key(today)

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
        logger.warning("Claim for %s is missing or malformed — refusing to release", today)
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
            logger.warning("--force is ignored by digest_claim: daily delivery lock cannot be bypassed")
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
        print("true" if can_send_today() else "false")
        return 0
    if cmd == "release":
        release_today(owner=owner)
        return 0

    print("true" if claim_today(owner=owner) else "false")
    return 0


if __name__ == "__main__":
    sys.exit(main())
