"""Main entry point for Applied AI Dev Digest.

Delivery Guarantees & Limitations:
  - Telegram's Bot API does not support client-supplied idempotency keys, so true
    end-to-end transactional exactly-once delivery cannot be guaranteed across an
    arbitrary network partition.
  - Instead, this pipeline implements **at-most-once duplicate suppression** across
    separate GitHub Actions runners when Vercel KV is configured:
      1. Before sending, an atomic Redis `SET NX` claim (`digest:delivery:{YYYY-MM-DD}`)
         with `status="sending"` is acquired across runners.
      2. Ambiguous HTTP timeouts (`AmbiguousDeliveryError`) are NOT retried automatically
         and transition the durable state to `status="ambiguous_timeout"`, blocking blind
         duplicate resends on subsequent runs.
      3. Definitive pre-delivery failures release the claim so safe retries can recover.
      4. Successful sends immediately write `status="sent"` and `digest:sent_url:{sha256}`
         to KV before local JSON export or git push, preventing duplicates even if
         `export_digest` or `git push` subsequently fails.
  - When Vercel KV is unconfigured (local dev/tests), delivery protection falls back
    to the local exclusive lockfile plus `data/digests.json`.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import os
import sys
import time

from dotenv import load_dotenv

from src.constants import DIGEST_MAX_RESULTS
from src.fetcher import fetch_all
from src.json_exporter import (
    DATA_DIR,
    _legacy_paper_id_for_item,
    _paper_id_for_item,
    export_digest,
    export_papers,
    get_sent_canonical_urls,
    get_sent_top_paper_ids,
    was_digest_sent_today,
)
from src.kv_client import is_kv_configured, kv_append, kv_delete, kv_get, kv_set, kv_set_nx
from src.logger import get_logger
from src.news_ranker import rank_research
from src.news_summarizer import summarize_research_bundle
from src.pdf_generator import generate_research_pdf
from src.relevance_filter import canonicalize_url
from src.telegram_sender import (
    AmbiguousDeliveryError,
    PreDeliveryError,
    format_research_message,
    send_telegram_message,
)
from src.topic_config import get_active_keywords, increment_topic_stat, is_paused

logger = get_logger(__name__)

_LOCK_STALE_SECONDS = 900  # 15 minutes (matches GitHub Actions job timeout)
_DELIVERY_STATE_TTL_SECONDS = 7 * 24 * 3600  # 7 days
_SENT_URL_TTL_SECONDS = 90 * 24 * 3600  # 90 days


def _delivery_key(today_utc: str) -> str:
    return f"digest:delivery:{today_utc}"


def _sent_url_key(canonical_url: str) -> str:
    digest = hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:24]
    return f"digest:sent_url:{digest}"


def _check_durable_delivery_state(today_utc: str) -> str | None:
    """Return existing durable KV delivery status for today if KV is configured, else None."""
    if not is_kv_configured():
        return None
    try:
        record = kv_get(_delivery_key(today_utc))
        if isinstance(record, dict):
            return str(record.get("status", "") or "") or None
        if isinstance(record, str) and record:
            return record
    except Exception as exc:
        logger.warning("Could not read durable delivery state from KV: %s", exc)
    return None


def _is_url_sent_in_kv(canonical_url: str) -> bool:
    """Check durable KV sent-URL marker across runners (survives failed git push)."""
    if not canonical_url or not is_kv_configured():
        return False
    try:
        return kv_get(_sent_url_key(canonical_url)) is not None
    except Exception as exc:
        logger.warning("Could not check durable sent URL in KV: %s", exc)
        return False


@contextmanager
def _run_lock(lock_path: str | None = None):
    """Acquire an exclusive lockfile to prevent concurrent pipeline executions."""
    path = lock_path or os.path.join(DATA_DIR, ".digest.lock")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    acquired = False

    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(f"pid={os.getpid()} started={datetime.now(timezone.utc).isoformat()}\n")
            acquired = True
            break
        except FileExistsError:
            try:
                age = time.time() - os.path.getmtime(path)
                if age > _LOCK_STALE_SECONDS:
                    logger.warning("Removing stale run lock %s (age=%.0fs)", path, age)
                    os.unlink(path)
                    continue
            except OSError:
                pass
            raise RuntimeError(f"Another digest run is already in progress ({path})")

    try:
        yield
    finally:
        if acquired:
            try:
                os.unlink(path)
            except OSError:
                pass


def _is_already_sent(item: dict, sent_ids: set[str], sent_urls: set[str]) -> bool:
    """Return True if item matches any previously sent ID (canonical or legacy) or canonical URL."""
    if _paper_id_for_item(item) in sent_ids or _legacy_paper_id_for_item(item) in sent_ids:
        return True
    canon = item.get("canonical_url") or canonicalize_url(item.get("url", ""))
    return bool(canon and canon in sent_urls)


def main():
    """Fetch AI/dev news, select the highest-signal grounded update, and send to Telegram."""
    # Load environment variables
    load_dotenv()

    # Check if digest is paused
    if is_paused():
        logger.info("Digest is paused — exiting")
        sys.exit(0)

    # Get required environment variables
    openai_key = os.getenv("OPENAI_API_KEY")
    telegram_token = os.getenv("TELEGRAM_BOT_TOKEN")
    telegram_chat_id = os.getenv("TELEGRAM_CHAT_ID")

    # Validate required variables
    missing = []
    if not openai_key:
        missing.append("OPENAI_API_KEY")
    if not telegram_token:
        missing.append("TELEGRAM_BOT_TOKEN")
    if not telegram_chat_id:
        missing.append("TELEGRAM_CHAT_ID")

    if missing:
        logger.error("Missing required environment variables: %s", ", ".join(missing))
        sys.exit(1)

    try:
        with _run_lock():
            _run_pipeline(openai_key, telegram_token, telegram_chat_id)
    except RuntimeError as exc:
        logger.warning("Skipping concurrent digest execution: %s", exc)
        sys.exit(0)


def _run_pipeline(openai_key: str, telegram_token: str, telegram_chat_id: str) -> None:
    """Execute the daily digest pipeline under the exclusive run lock and durable KV guard."""
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # Cross-runner & local duplicate-delivery guard
    if was_digest_sent_today(today_utc):
        logger.info("Daily digest already recorded as sent/ambiguous today (UTC) — skipping")
        return

    kv_status = _check_durable_delivery_state(today_utc)
    if kv_status in ("sent", "sending", "ambiguous_timeout"):
        logger.warning(
            "Durable KV delivery state for %s is '%s' — skipping to avoid duplicate delivery",
            today_utc,
            kv_status,
        )
        return

    # Load active topic keywords
    active_keywords = get_active_keywords()
    logger.info("Active topic keywords: %d", len(active_keywords))

    # Fetch items from all sources (blogs, GitHub releases, Hacker News, HF Papers)
    logger.info("Fetching Applied AI dev digest items...")
    research_items = []
    try:
        research_items = fetch_all(max_results=DIGEST_MAX_RESULTS, filter_keywords=active_keywords)
        logger.info("Found %d items from all sources", len(research_items))
    except Exception as e:
        logger.error("Error fetching items: %s", e)

    # Check if we have any content
    if not research_items:
        logger.info("No items found today")
        sys.exit(0)

    # Filter out papers already sent as top pick (by local ID/URL or durable KV URL marker)
    sent_ids = get_sent_top_paper_ids()
    sent_urls = get_sent_canonical_urls()
    new_items = []
    for item in research_items:
        if _is_already_sent(item, sent_ids, sent_urls):
            continue
        canon = item.get("canonical_url") or canonicalize_url(item.get("url", ""))
        if _is_url_sent_in_kv(canon):
            continue
        new_items.append(item)

    if new_items:
        logger.info("Filtered out %d already-sent items", len(research_items) - len(new_items))
    else:
        logger.info("All %d items were previously sent, skipping digest", len(research_items))

    top_paper_id = None
    top_research = None
    abstained = False
    delivery_status = "abstained"

    if new_items:
        # Rank and select top item from unsent items only (fails closed when none qualify)
        logger.info("Selecting most important grounded item...")
        try:
            top_research = rank_research(new_items, openai_key)
        except Exception as e:
            logger.error("Error ranking items (failing closed — no arbitrary fallback): %s", e)
            top_research = None

        if top_research is None:
            abstained = True
            logger.info("No item cleared relevance/grounding quality gates today — abstaining")
        else:
            logger.info("Selected: %s", top_research.get("title", ""))

            # Generate & verify grounded summaries BEFORE exporting or sending
            logger.info("Generating grounded summaries...")
            try:
                top_research = summarize_research_bundle(top_research, openai_key)
                # Explicit grounding_passed is True required (fail closed on False OR missing/None!)
                if top_research.get("grounding_passed") is not True:
                    logger.error(
                        "Failing closed: summary did not pass explicit grounding_passed=True (%s)",
                        top_research.get("grounding_status", "missing_grounding_flag"),
                    )
                    top_research = None
                    abstained = True
                    delivery_status = "grounding_failed"
                else:
                    if "why_it_matters" in top_research:
                        logger.info("Generated deterministic-checked structured summary")
                    if "detailed_summary" in top_research:
                        logger.info("Generated detailed summary for PDF")
            except Exception as e:
                logger.error("Summarization failed unexpectedly (failing closed): %s", e)
                top_research = None
                abstained = True
                delivery_status = "summarization_failed"

    # Export items to papers.json (now WITH verified summary & ranking metadata when selected)
    try:
        top_paper_id = export_papers(research_items, top_research) if top_research else export_papers(research_items)
        logger.info("Items exported to data/papers.json")
    except Exception as e:
        logger.warning("Could not export items to JSON: %s", e)

    # Generate PDF report (only if we have an explicitly grounded selected item)
    pdf_path = None
    if top_research:
        logger.info("Generating PDF report...")
        try:
            pdf_path = generate_research_pdf(top_research)
            logger.info("PDF saved: %s", pdf_path)
        except Exception as e:
            logger.warning("Could not generate PDF: %s", e)

    # Send Telegram message with durable cross-runner write-ahead claim
    telegram_sent = False
    workflow_run_id = os.getenv("GITHUB_RUN_ID", "")
    canon_url = (
        top_research.get("canonical_url") or canonicalize_url(top_research.get("url", ""))
        if top_research
        else ""
    )

    if top_research:
        kv_claimed = False
        if is_kv_configured():
            claim_payload = {
                "status": "sending",
                "date": today_utc,
                "canonical_url": canon_url,
                "title": top_research.get("title", ""),
                "workflow_run_id": workflow_run_id,
                "claimed_at": datetime.now(timezone.utc).isoformat(),
            }
            try:
                kv_claimed = kv_set_nx(_delivery_key(today_utc), claim_payload, ex_seconds=_DELIVERY_STATE_TTL_SECONDS)
            except Exception as exc:
                logger.error(
                    "Could not acquire durable KV delivery claim for %s (failing closed to prevent duplicates): %s",
                    today_utc,
                    exc,
                )
                delivery_status = "kv_claim_error"
                top_research = None
            else:
                if not kv_claimed:
                    logger.warning(
                        "Another runner already claimed delivery for %s — aborting send",
                        today_utc,
                    )
                    delivery_status = "already_claimed"
                    top_research = None

    if top_research:
        logger.info("Sending Telegram message...")
        try:
            message = format_research_message(top_research)
            send_telegram_message(telegram_token, telegram_chat_id, message)
            telegram_sent = True
            delivery_status = "sent"
        except PreDeliveryError as e:
            logger.error("Definitive pre-delivery Telegram error (safe to release claim): %s", e)
            delivery_status = "send_failed"
            # ONLY release pre-send claim on proven pre-delivery failure
            if is_kv_configured():
                try:
                    kv_delete(_delivery_key(today_utc))
                except Exception as kv_exc:
                    logger.warning("Could not release KV delivery claim after pre-delivery error: %s", kv_exc)
        except Exception as e:
            # AmbiguousDeliveryError OR any unexpected exception: NEVER release the durable claim!
            logger.error("Ambiguous Telegram delivery outcome — keeping durable claim locked: %s", e)
            delivery_status = "ambiguous_timeout"
            if is_kv_configured():
                try:
                    kv_set(
                        _delivery_key(today_utc),
                        {
                            "status": "ambiguous_timeout",
                            "date": today_utc,
                            "canonical_url": canon_url,
                            "title": top_research.get("title", ""),
                            "workflow_run_id": workflow_run_id,
                            "error": str(e)[:300],
                            "updated_at": datetime.now(timezone.utc).isoformat(),
                        },
                        ex_seconds=_DELIVERY_STATE_TTL_SECONDS,
                    )
                except Exception as kv_exc:
                    logger.critical("Could not record ambiguous outcome in KV (sending claim remains active): %s", kv_exc)

    # Immediately persist durable 'sent' state to KV before secondary KV updates or local JSON export
    if telegram_sent and top_research:
        if is_kv_configured():
            try:
                kv_set(
                    _delivery_key(today_utc),
                    {
                        "status": "sent",
                        "date": today_utc,
                        "top_paper_id": top_paper_id or "",
                        "canonical_url": canon_url,
                        "title": top_research.get("title", ""),
                        "workflow_run_id": workflow_run_id,
                        "sent_at": datetime.now(timezone.utc).isoformat(),
                    },
                    ex_seconds=_DELIVERY_STATE_TTL_SECONDS,
                )
            except Exception as kv_exc:
                logger.critical(
                    "Telegram sent successfully, but failed to update KV delivery state to 'sent' "
                    "(pre-send 'sending' claim remains active to prevent duplicate resend): %s",
                    kv_exc,
                )
            if canon_url:
                try:
                    kv_set(
                        _sent_url_key(canon_url),
                        {"date": today_utc, "canonical_url": canon_url, "title": top_research.get("title", "")},
                        ex_seconds=_SENT_URL_TTL_SECONDS,
                    )
                except Exception as kv_exc:
                    logger.warning("Could not persist durable sent URL marker in KV: %s", kv_exc)

        try:
            topic_id = top_research.get("topic_id")
            if topic_id:
                increment_topic_stat(topic_id)
        except Exception as e:
            logger.warning("Could not update topic stats: %s", e)

        try:
            kv_append("digest:weekly", {
                "title": top_research.get("title", ""),
                "source": top_research.get("source", ""),
                "topic_id": top_research.get("topic_id"),
                "url": top_research.get("url", ""),
                "type": top_research.get("type", ""),
                "why_it_matters": top_research.get("why_it_matters", ""),
                "date": today_utc,
            })
            logger.info("Appended verified top item to weekly KV list")
        except Exception as e:
            logger.warning("Could not append to weekly KV: %s", e)

        try:
            kv_set("digest:last", {
                "title": top_research.get("title", ""),
                "source": top_research.get("source", ""),
                "url": top_research.get("url", ""),
                "type": top_research.get("type", ""),
                "summary": top_research.get("summary", ""),
                "why_it_matters": top_research.get("why_it_matters", ""),
                "date": today_utc,
            })
            logger.info("Stored last digest payload in KV")
        except Exception as e:
            logger.warning("Could not store digest:last in KV: %s", e)

    # Export digest entry to JSON for dashboard
    logger.info("Exporting digest to JSON...")
    try:
        export_digest(
            top_paper_id=top_paper_id,
            papers_fetched=len(research_items),
            pdf_path=pdf_path,
            telegram_sent=telegram_sent,
            workflow_run_id=workflow_run_id,
            abstained=abstained,
            canonical_url=canon_url,
            delivery_status=delivery_status,
        )
        logger.info("Digest exported to data/digests.json")
    except Exception as e:
        logger.warning("Could not export digest to JSON: %s", e)


if __name__ == "__main__":
    main()
