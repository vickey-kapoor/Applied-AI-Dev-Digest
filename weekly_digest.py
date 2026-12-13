"""Weekly 'Best of the Week' Telegram digest — runs every Sunday.

Delivery idempotency:
  Uses an atomic per-ISO-week KV claim (`digest:weekly:delivery:{YYYY}-W{WW}`) before
  sending so retries or a failed `kv_delete("digest:weekly")` never re-send the same
  weekly digest. Ambiguous Telegram timeouts mark `ambiguous_timeout` and suppress blind
  resends; definitive pre-delivery failures release the claim for safe recovery.
"""

from datetime import datetime, timezone
import os
import sys

from dotenv import load_dotenv

from src.kv_client import is_kv_configured, kv_delete, kv_get, kv_get_list, kv_set, kv_set_nx
from src.logger import get_logger
from src.relevance_filter import canonicalize_url
from src.telegram_sender import (
    AmbiguousDeliveryError,
    _escape_markdown,
    _truncate_message,
    send_telegram_message,
)

logger = get_logger(__name__)

WEEKLY_KEY = "digest:weekly"
WEEKLY_DELIVERY_TTL_SECONDS = 14 * 24 * 3600  # 14 days
MIN_PAPERS = 3
MAX_PAPERS = 5


def _weekly_delivery_key(now_utc: datetime | None = None) -> str:
    dt = now_utc or datetime.now(timezone.utc)
    iso = dt.isocalendar()
    return f"digest:weekly:delivery:{iso.year}-W{iso.week:02d}"


def _deduplicate(papers):
    """Deduplicate papers by canonical URL and normalized title, keeping the first occurrence."""
    seen_titles = set()
    seen_urls = set()
    unique = []
    for p in papers:
        title_key = " ".join((p.get("title", "") or "").strip().lower().split())
        url_key = canonicalize_url(p.get("url", "") or "")
        if title_key and title_key in seen_titles:
            continue
        if url_key and url_key in seen_urls:
            continue
        if title_key:
            seen_titles.add(title_key)
        if url_key:
            seen_urls.add(url_key)
        unique.append(p)
    return unique


def _format_weekly_message(papers):
    """Format the weekly digest Telegram message (Markdown)."""
    count = len(papers)
    lines = [f"\U0001f5d3 *Week in Applied AI*\n"]
    lines.append(
        f"Here are the {count} most important updates from this week\\.\n"
    )

    for i, p in enumerate(papers, 1):
        title = _escape_markdown(p.get("title", "Untitled"))
        source = _escape_markdown(p.get("source", "Unknown"))
        item_type = p.get("type", "")
        if item_type:
            item_type = f" \u00b7 {_escape_markdown(item_type)}"
        topic = p.get("topic_id") or ""
        if topic:
            topic = f"#{_escape_markdown(topic)}"
        why = _escape_markdown(p.get("why_it_matters", ""))
        url = p.get("url", "")

        entry = f"{i}\\. *{title}*\n"
        entry += f"_{source}{item_type}_\n"
        parts = []
        if topic:
            parts.append(topic)
        if why:
            parts.append(why)
        if parts:
            entry += " \u00b7 ".join(parts) + "\n"
        if url:
            entry += f"{url}\n"
        lines.append(entry)

    lines.append("Full summaries were sent daily\\. See you next week\\.")
    return _truncate_message("\n".join(lines))


def main():
    """Build and send the weekly digest with durable per-week idempotency, then clear KV."""
    load_dotenv()

    telegram_token = os.getenv("TELEGRAM_BOT_TOKEN")
    telegram_chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not telegram_token or not telegram_chat_id:
        logger.error("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
        sys.exit(1)

    delivery_key = _weekly_delivery_key()

    # Check durable weekly delivery state before fetching/sending (protects against failed kv_delete or retry)
    if is_kv_configured():
        try:
            existing = kv_get(delivery_key)
            status = existing.get("status") if isinstance(existing, dict) else existing
            if status in ("sent", "sending", "ambiguous_timeout"):
                logger.warning(
                    "Weekly digest for %s already in state '%s' — skipping to avoid duplicate delivery",
                    delivery_key,
                    status,
                )
                return
        except Exception as exc:
            logger.warning("Could not read weekly delivery state from KV: %s", exc)

    # Fetch the week's papers from KV
    logger.info("Fetching weekly papers from KV...")
    papers = kv_get_list(WEEKLY_KEY)

    if len(papers) < MIN_PAPERS:
        logger.info(
            "Only %d papers stored (need %d). Skipping weekly digest.",
            len(papers),
            MIN_PAPERS,
        )
        return

    # Deduplicate and take top N
    papers = _deduplicate(papers)[:MAX_PAPERS]

    # Atomically claim this week's delivery before sending
    if is_kv_configured():
        try:
            claimed = kv_set_nx(
                delivery_key,
                {
                    "status": "sending",
                    "count": len(papers),
                    "claimed_at": datetime.now(timezone.utc).isoformat(),
                },
                ex_seconds=WEEKLY_DELIVERY_TTL_SECONDS,
            )
        except Exception as exc:
            logger.error("Could not acquire weekly delivery claim in KV (failing closed): %s", exc)
            sys.exit(1)
        if not claimed:
            logger.warning("Weekly digest %s already claimed by another runner — skipping", delivery_key)
            return

    logger.info("Sending weekly digest with %d papers", len(papers))

    # Format and send
    message = _format_weekly_message(papers)
    try:
        send_telegram_message(telegram_token, telegram_chat_id, message)
        logger.info("Weekly digest sent successfully")
    except AmbiguousDeliveryError as e:
        logger.error("Ambiguous weekly Telegram timeout — NOT retrying automatically: %s", e)
        if is_kv_configured():
            try:
                kv_set(
                    delivery_key,
                    {
                        "status": "ambiguous_timeout",
                        "error": str(e)[:300],
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    },
                    ex_seconds=WEEKLY_DELIVERY_TTL_SECONDS,
                )
            except Exception as kv_exc:
                logger.critical("Could not update weekly KV to ambiguous_timeout: %s", kv_exc)
        sys.exit(1)
    except Exception as e:
        logger.error("Failed to send weekly digest (pre-delivery error): %s", e)
        if is_kv_configured():
            try:
                kv_delete(delivery_key)
            except Exception as kv_exc:
                logger.warning("Could not release weekly KV claim: %s", kv_exc)
        sys.exit(1)

    # Mark durable 'sent' state BEFORE clearing digest:weekly (so failed kv_delete never causes duplicates)
    if is_kv_configured():
        try:
            kv_set(
                delivery_key,
                {
                    "status": "sent",
                    "count": len(papers),
                    "sent_at": datetime.now(timezone.utc).isoformat(),
                },
                ex_seconds=WEEKLY_DELIVERY_TTL_SECONDS,
            )
        except Exception as exc:
            logger.critical(
                "Weekly digest sent, but failed to update KV delivery state to 'sent' "
                "(pre-send 'sending' claim remains active to prevent duplicate resend): %s",
                exc,
            )

    # Clear the list for next week
    try:
        kv_delete(WEEKLY_KEY)
        logger.info("Cleared weekly KV list")
    except Exception as e:
        logger.warning("Could not clear weekly KV list (durable sent marker prevents duplicates): %s", e)


if __name__ == "__main__":
    main()
