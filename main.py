"""Main entry point for Applied AI Dev Digest."""

from contextlib import contextmanager
from datetime import datetime, timezone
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
from src.kv_client import kv_append, kv_set
from src.logger import get_logger
from src.news_ranker import rank_research
from src.news_summarizer import summarize_research_bundle
from src.pdf_generator import generate_research_pdf
from src.relevance_filter import canonicalize_url
from src.telegram_sender import format_research_message, send_telegram_message
from src.topic_config import get_active_keywords, increment_topic_stat, is_paused

logger = get_logger(__name__)

_LOCK_STALE_SECONDS = 900  # 15 minutes (matches GitHub Actions job timeout)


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
    """Execute the daily digest pipeline under the exclusive run lock."""
    # Exactly-once daily delivery guard
    if was_digest_sent_today():
        logger.info("Daily digest already sent today (UTC) — skipping duplicate run")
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

    # Filter out papers already sent as top pick (by canonical ID, legacy ID, or canonical URL)
    sent_ids = get_sent_top_paper_ids()
    sent_urls = get_sent_canonical_urls()
    new_items = [item for item in research_items if not _is_already_sent(item, sent_ids, sent_urls)]
    if new_items:
        logger.info("Filtered out %d already-sent items", len(research_items) - len(new_items))
    else:
        logger.info("All %d items were previously sent, skipping digest", len(research_items))

    top_paper_id = None
    top_research = None
    abstained = False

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

            # Generate & verify grounded summaries BEFORE exporting or updating weekly KV
            logger.info("Generating grounded summaries...")
            try:
                top_research = summarize_research_bundle(top_research, openai_key)
                if top_research.get("grounding_passed") is False:
                    logger.error(
                        "Failing closed: summary failed grounding verification (%s)",
                        top_research.get("grounding_status", "unknown"),
                    )
                    top_research = None
                    abstained = True
                else:
                    if "why_it_matters" in top_research:
                        logger.info("Generated verified structured summary")
                    if "detailed_summary" in top_research:
                        logger.info("Generated detailed summary for PDF")
            except Exception as e:
                logger.error("Summarization failed unexpectedly (failing closed): %s", e)
                top_research = None
                abstained = True

    # Export items to papers.json (now WITH verified summary & ranking metadata when selected)
    try:
        top_paper_id = export_papers(research_items, top_research) if top_research else export_papers(research_items)
        logger.info("Items exported to data/papers.json")
    except Exception as e:
        logger.warning("Could not export items to JSON: %s", e)

    # Generate PDF report (only if we have a grounded selected item)
    pdf_path = None
    if top_research:
        logger.info("Generating PDF report...")
        try:
            pdf_path = generate_research_pdf(top_research)
            logger.info("PDF saved: %s", pdf_path)
        except Exception as e:
            logger.warning("Could not generate PDF: %s", e)

    # Send Telegram message (only if we have a verified, grounded new item)
    telegram_sent = False
    if top_research:
        logger.info("Sending Telegram message...")
        try:
            message = format_research_message(top_research)
            send_telegram_message(telegram_token, telegram_chat_id, message)
            telegram_sent = True
        except Exception as e:
            logger.error("Error sending Telegram message: %s", e)

    # Update KV state (weekly history, last payload, topic stats) ONLY after Telegram send succeeds
    if telegram_sent and top_research:
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")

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
        workflow_run_id = os.getenv("GITHUB_RUN_ID", "")
        canon_url = (
            top_research.get("canonical_url") or canonicalize_url(top_research.get("url", ""))
            if top_research
            else ""
        )
        export_digest(
            top_paper_id=top_paper_id,
            papers_fetched=len(research_items),
            pdf_path=pdf_path,
            telegram_sent=telegram_sent,
            workflow_run_id=workflow_run_id,
            abstained=abstained,
            canonical_url=canon_url,
        )
        logger.info("Digest exported to data/digests.json")
    except Exception as e:
        logger.warning("Could not export digest to JSON: %s", e)


if __name__ == "__main__":
    main()
