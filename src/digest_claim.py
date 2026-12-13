"""One send per day, decided outside the git checkout.

src/schedule_guard.py keeps its "has today already run" state in
data/schedule_state.json, which the workflow commits after each send. That
works for ticks that arrive in sequence, and fails for two runs that overlap,
because a run reads the state from the commit it was *created* at. On
20-Oct-2026 an hourly tick honoured at 09:49 local held for noon and sent at
12:01:19; the external scheduler's dispatch was created at 12:01:02, pinned to
the previous day's commit, and queued behind the holding run by the workflow's
concurrency group. It then checked out a state file that still said 19-Oct,
read the day as unsent, and sent the digest a second time. (Its push was
rejected as non-fast-forward, which is how the duplicate showed up as a failed
run rather than a second commit.) The same race decided the other way on
07-Oct, when the send happened to commit 6 seconds before the dispatch was
created — so it has always been a coin flip, not a new bug.

The fix is a claim that does not live in the repository: a Redis SET NX on a
date-keyed KV key, which exactly one of any number of concurrent runs can win.
It is checked after the guard, so a tick with nothing due still costs nothing,
and it gates the send itself rather than only the commit.

A claim is released when the send fails, so the day can be retried; a claim
held by a run that sent and then failed to push is deliberately kept, since
the digest did go out. The key carries a TTL as a backstop against a run
vanishing mid-send (a cancelled job, a runner lost), which would otherwise
leave the day claimed forever. It is longer than a day because the date in the
key, not the TTL, is what separates one day from the next.
"""

import logging
import sys

from src.kv_client import kv_configured, kv_delete, kv_get, kv_set, kv_set_if_absent
from src.logger import get_logger
from src.schedule_guard import now_local

logger = get_logger(__name__)

# Two days: long enough that an abandoned claim cannot be mistaken for today's
# while today is still running, short enough that the keys do not accumulate.
CLAIM_TTL_SECONDS = 172800

# Claim statuses that MUST NEVER be automatically released by failure handlers.
LOCKED_CLAIM_STATUSES = frozenset({"delivered", "ambiguous_delivery"})


def claim_key(date_iso: str) -> str:
    return f"digest:claim:{date_iso}"


def claim_today(force: bool = False) -> bool:
    """Try to become the run that sends today's digest.

    Returns True when this run may send: it won the claim, `force` was asked
    for, or KV is not configured at all (a local run, where there is no second
    runner to race with and refusing to send would be the worse failure).
    """
    today = now_local().date().isoformat()

    if not kv_configured():
        logger.warning("KV is not configured — sending without a claim")
        return True

    if force:
        # An explicit instruction to send, so the claim is recorded rather than
        # consulted: whoever else held it today does not get a veto.
        kv_delete(claim_key(today))
        kv_set_if_absent(
            claim_key(today),
            {"forced": True, "status": "sending", "at": now_local().isoformat()},
            CLAIM_TTL_SECONDS,
        )
        logger.info("Forced send for %s", today)
        return True

    acquired = kv_set_if_absent(
        claim_key(today),
        {"at": now_local().isoformat(), "status": "sending"},
        CLAIM_TTL_SECONDS,
    )
    if acquired:
        logger.info("Claimed the digest for %s", today)
    else:
        logger.info("Another run already claimed %s — not sending", today)
    return acquired


def mark_delivered_today(top_paper_id: str = "") -> None:
    """Record that today's digest was confirmed delivered to Telegram.

    Locks the claim so neither post-send persistence errors nor workflow failure
    handlers can release it and trigger a duplicate send.
    """
    if not kv_configured():
        return
    today = now_local().date().isoformat()
    kv_set(
        claim_key(today),
        {
            "status": "delivered",
            "top_paper_id": top_paper_id or "",
            "at": now_local().isoformat(),
        },
        CLAIM_TTL_SECONDS,
    )
    logger.info("Marked claim as delivered for %s", today)


def mark_ambiguous_today(reason: str = "") -> None:
    """Lock today's claim after an ambiguous Telegram transport outcome.

    Prevents automatic retries or workflow failure handlers from releasing the
    claim and risking a duplicate delivery.
    """
    if not kv_configured():
        return
    today = now_local().date().isoformat()
    kv_set(
        claim_key(today),
        {
            "status": "ambiguous_delivery",
            "reason": (reason or "")[:300],
            "at": now_local().isoformat(),
        },
        CLAIM_TTL_SECONDS,
    )
    logger.warning("Locked claim as ambiguous_delivery for %s — manual inspection required", today)


def release_today() -> bool:
    """Give up today's claim ONLY when delivery definitively did not occur.

    Refuses to release a claim marked ``delivered`` or ``ambiguous_delivery``,
    and fails closed (keeps claim locked) if the current status cannot be read.
    Returns True if the claim was deleted, False if kept locked or unconfigured.
    """
    if not kv_configured():
        return False
    today = now_local().date().isoformat()
    key = claim_key(today)
    try:
        existing = kv_get(key)
    except Exception as exc:
        logger.warning(
            "Could not inspect claim status for %s (%s) — keeping claim locked",
            today,
            type(exc).__name__,
        )
        return False

    if isinstance(existing, dict) and existing.get("status") in LOCKED_CLAIM_STATUSES:
        logger.warning(
            "Refusing to release %s claim for %s (status=%s)",
            key,
            today,
            existing.get("status"),
        )
        return False

    kv_delete(key)
    logger.info("Released the claim for %s", today)
    return True


def _log_to_stderr() -> None:
    """Send this process's logging to stderr.

    kv_client logs through the app logger, which writes to stdout, and the
    workflow captures this command's stdout into $GITHUB_OUTPUT. Anything but
    the decision on stdout would corrupt that value. A fresh handler replaces
    the configured ones rather than re-pointing them, so nothing outside this
    process's logging is left holding a stream it did not open.
    """
    app = logging.getLogger("ai_research_digest")
    for handler in list(app.handlers):
        app.removeHandler(handler)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)-8s | %(name)s | %(message)s"))
    app.addHandler(handler)


def main() -> int:
    """CLI: `claim [--force]` prints true/false, `release` gives the day back.

    `claim` exits 0 either way and reports on stdout, like schedule_guard's
    `check`, so the workflow branches on the value rather than on an exit code
    that would read as a step failure. Diagnostics go to stderr, because the
    workflow captures stdout straight into $GITHUB_OUTPUT.
    """
    _log_to_stderr()

    args = sys.argv[1:]
    force = "--force" in args
    args = [a for a in args if a != "--force"]

    if len(args) != 1 or args[0] not in ("claim", "release"):
        print(
            "usage: python -m src.digest_claim {claim [--force]|release}",
            file=sys.stderr,
        )
        return 2

    if args[0] == "release":
        release_today()
        return 0

    print("true" if claim_today(force=force) else "false")
    return 0


if __name__ == "__main__":
    sys.exit(main())
