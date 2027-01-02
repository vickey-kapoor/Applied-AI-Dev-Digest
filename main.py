"""Main entry point for Applied AI Dev Digest."""

import os
import sys

from dotenv import load_dotenv

from src.active_sender import SenderNotActiveError, require_legacy_sender
from src.constants import DIGEST_MAX_RESULTS
from src.digest_claim import (
    ClaimAcquisitionError,
    acquire_sending_claim,
    default_owner,
    mark_ambiguous_today,
    mark_delivered_today,
    release_pre_delivery_claim,
)
from src.logger import get_logger
from src.schedule_guard import now_local
from src.topic_config import get_active_keywords
from src.fetcher import AllSourcesFailedError, fetch_all, get_last_fetch_health
from src.held_launches import add_held, read_held, still_held
from src.news_ranker import (
    get_last_ranking_outcome,
    rank_news_ranked,
    reset_last_ranking_outcome,
)
from src.article_fetcher import attach_article_text, fetch_article_with_provenance
from src.news_summarizer import correct_release, summarize_release
from src.telegram_sender import (
    PreDeliveryError,
    format_digest_message,
    send_telegram_message,
)
from src.json_exporter import (
    _paper_id_for_item,
    export_digest,
    get_sent_top_paper_ids,
    has_delivered_or_ambiguous_on_date,
)

logger = get_logger(__name__)

# Maximum ranked candidates attempted for grounded summarization before abstaining
MAX_GROUNDING_ATTEMPTS = 2


def _emit_failure_diagnostics(
    *,
    delivery_status: str,
    failure_reason: str,
    fetch_health: dict | None = None,
    claim_status: str = "",
) -> None:
    """Emit structured, secret-free failure diagnostics to logs and GITHUB_STEP_SUMMARY."""
    failed_sources = (fetch_health or {}).get("failed_sources") or {}
    summary_line = (
        f"delivery_status={delivery_status} "
        f"failure_reason={failure_reason} "
        f"claim_status={claim_status or 'n/a'} "
        f"failed_sources={','.join(sorted(failed_sources)) or 'none'}"
    )
    logger.error("PIPELINE_DIAGNOSTIC | %s", summary_line)
    if os.getenv("GITHUB_ACTIONS", "").lower() == "true":
        print(f"::error::{summary_line}", flush=True)

    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as fh:
                fh.write("\n### Applied AI Dev Digest Failure Diagnostics\n")
                fh.write(f"- **Delivery status:** `{delivery_status}`\n")
                fh.write(f"- **Failure reason:** `{failure_reason}`\n")
                if claim_status:
                    fh.write(f"- **Claim state:** `{claim_status}`\n")
                if failed_sources:
                    fh.write(f"- **Failed sources:** `{', '.join(sorted(failed_sources))}`\n")
        except OSError as exc:
            logger.warning("Could not write GITHUB_STEP_SUMMARY: %s", exc)


def main():
    """Fetch AI lab developments, select at most one verified topic, and send to Telegram."""
    load_dotenv()

    # Exit nonzero: a zero exit would let the workflow mark the day as run.
    try:
        require_legacy_sender()
    except SenderNotActiveError as e:
        logger.error("Refusing to run: %s", e)
        sys.exit(1)

    openai_key = os.getenv("OPENAI_API_KEY")
    telegram_token = os.getenv("TELEGRAM_BOT_TOKEN")
    telegram_chat_id = os.getenv("TELEGRAM_CHAT_ID")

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

    workflow_run_id = os.getenv("GITHUB_RUN_ID", "")
    claim_owner = default_owner()
    today_local = now_local().date().isoformat()

    # Enforce max one topic per day even on direct/manual execution without workflow guard
    if has_delivered_or_ambiguous_on_date(today_local):
        logger.info(
            "Digest already delivered or quarantined as ambiguous on %s — refusing duplicate run",
            today_local,
        )
        sys.exit(0)

    active_keywords = get_active_keywords()
    logger.info("Active topic keywords: %d", len(active_keywords))

    logger.info("Fetching AI lab development items...")
    items = []
    fetch_error: str | None = None
    fetch_health: dict | None = None
    try:
        items = fetch_all(max_results=DIGEST_MAX_RESULTS, filter_keywords=active_keywords)
        fetch_health = get_last_fetch_health()
        logger.info("Found %d items from all sources", len(items))
    except AllSourcesFailedError as e:
        fetch_health = e.health
        fetch_error = f"fetch_failed:AllSourcesFailedError"
        logger.error("Operational outage — all sources failed: %s", e)
    except Exception as e:
        fetch_health = get_last_fetch_health()
        fetch_error = f"fetch_failed:{type(e).__name__}"
        logger.error("Operational error fetching items (%s): %s", type(e).__name__, e)

    # Launches passed over on an earlier day, still waiting for a turn.
    held = read_held(today_local)

    # Distinguish operational fetch failure (total OR partial outage yielding 0 items)
    # from a genuine empty-source quiet day (all sources healthy, 0 items).
    if not items:
        partial_failed_sources = (fetch_health or {}).get("failed_sources") or {}
        if fetch_error or partial_failed_sources:
            reason = fetch_error or f"partial_source_outage:{','.join(sorted(partial_failed_sources))}"
            _emit_failure_diagnostics(
                delivery_status="failed",
                failure_reason=reason,
                fetch_health=fetch_health,
                claim_status="not_acquired",
            )
            try:
                export_digest(
                    top_paper_id=None,
                    papers_fetched=0,
                    telegram_sent=False,
                    workflow_run_id=workflow_run_id,
                    delivery_status="failed",
                    failure_reason=reason,
                )
            except Exception as e:
                logger.warning("Could not record fetch failure in data/digests.json: %s", e)
            sys.exit(1)

    if not items and not held:
        logger.info("No items found today — abstaining silently")
        try:
            export_digest(
                top_paper_id=None,
                papers_fetched=0,
                telegram_sent=False,
                workflow_run_id=workflow_run_id,
                delivery_status="skipped",
                abstention_reason="no source had anything today",
            )
            logger.info("Recorded empty digest in data/digests.json")
        except Exception as e:
            logger.error("Empty digest export failed (%s)", type(e).__name__)
            sys.exit(1)
        sys.exit(0)

    # Filter out papers already sent as top pick
    sent_ids = get_sent_top_paper_ids()
    skip_reason = ""
    operational_failure: str | None = None
    new_items = [item for item in items if _paper_id_for_item(item) not in sent_ids]
    if new_items:
        logger.info("Filtered out %d already-sent items", len(items) - len(new_items))
    elif held:
        logger.info("Nothing new today")
    else:
        logger.info("All %d items were previously sent — abstaining silently", len(items))
        skip_reason = "everything today had already been sent"

    if held:
        logger.info("Ranking %d held launch(es) again", len(held))
        new_items = add_held(new_items, held)

    top_paper_id = None
    top_item = None
    ranked_candidates: list[dict] = []
    failed_checks: set[str] = set()

    if new_items:
        logger.info("Screening and ranking %d candidates...", len(new_items))
        try:
            new_items = attach_article_text(new_items)
        except Exception as e:
            logger.warning("Could not attach article text to candidates: %s", e)

        reset_last_ranking_outcome()
        try:
            ranked_candidates = rank_news_ranked(new_items, openai_key)
            outcome_status, outcome_detail = get_last_ranking_outcome()
            if not ranked_candidates:
                if outcome_status == "operational_error":
                    operational_failure = f"ranking_{outcome_detail}"
                    logger.error(
                        "Ranker operational failure (%s) — failing closed and failing run for retry",
                        outcome_detail,
                    )
                else:
                    logger.info("Ranker intentionally abstained on %d candidates — abstaining silently", len(new_items))
                    skip_reason = "nothing today met the engineering bar"
        except Exception as e:
            operational_failure = f"ranking_failed:{type(e).__name__}"
            logger.error("Error ranking items (%s) — failing closed and failing run for retry", type(e).__name__)
            ranked_candidates = []

    # Attempt grounded summarization on up to MAX_GROUNDING_ATTEMPTS ranked candidates
    if ranked_candidates:
        logger.info("Generating grounded summary (max %d attempt(s))...", MAX_GROUNDING_ATTEMPTS)
        attempted = 0
        operational_summary_errors = 0
        last_summary_error = ""
        for idx, candidate in enumerate(ranked_candidates[:MAX_GROUNDING_ATTEMPTS], start=1):
            attempted += 1
            work_item = candidate
            try:
                if not (work_item.get("article_text") or "").strip():
                    article, method = fetch_article_with_provenance(work_item.get("url", ""))
                    if article:
                        work_item = {
                            **work_item, "article_text": article,
                            "article_fetch_method": method, "used_reader_proxy": method == "reader_proxy",
                        }
                summarized = summarize_release(work_item, openai_key)
                # One paid correction at most, and only after a failed fact check.
                summarized = correct_release(summarized, openai_key)
            except Exception as e:
                operational_summary_errors += 1
                last_summary_error = f"summary_exception:{type(e).__name__}"
                logger.warning("Candidate #%d summarization raised %s", idx, type(e).__name__)
                continue

            if summarized.get("grounding_passed") is True:
                top_item = summarized
                top_paper_id = _paper_id_for_item(top_item)
                logger.info("Selected & verified topic: %s", top_item.get("title", ""))
                break

            g_status = str(summarized.get("grounding_status") or "missing_grounding_passed")
            if g_status.startswith("summary_generation_failed:") or g_status == "invalid_summary_payload":
                operational_summary_errors += 1
                last_summary_error = g_status
            elif g_status == "failed_grounding":
                failed_checks.add(_paper_id_for_item(candidate))
            logger.warning(
                "Candidate #%d '%s' failed grounding gate (%s)",
                idx,
                candidate.get("title", ""),
                g_status,
            )

        if top_item is None:
            # Preserve retry eligibility whenever ANY candidate remained unassessed due to
            # an operational failure (even if another candidate failed deterministic grounding).
            if operational_summary_errors > 0:
                operational_failure = last_summary_error or "summary_generation_failed"
                logger.error(
                    "%d of %d summarization attempt(s) failed operationally (%s) with no qualifying candidate — failing run for retry",
                    operational_summary_errors,
                    attempted,
                    operational_failure,
                )
            else:
                skip_reason = "grounding_verification_failed"
                logger.info("All attempted candidates failed grounding — abstaining silently")

    # If no candidate qualified AND some sources failed operationally (partial source outage),
    # preserve retry eligibility rather than prematurely marking the day skipped.
    if top_item is None and operational_failure is None:
        partial_failed_sources = (fetch_health or {}).get("failed_sources") or {}
        if partial_failed_sources:
            operational_failure = f"partial_source_outage:{','.join(sorted(partial_failed_sources))}"
            skip_reason = ""
            logger.error(
                "No candidate qualified during partial source outage (%s) — preserving retry eligibility",
                ", ".join(sorted(partial_failed_sources)),
            )

    # Send single-topic Telegram message ONLY when grounding_passed is True AND durable claim acquired
    telegram_sent = False
    delivery_status = "failed" if operational_failure else "skipped"
    send_error: Exception | None = None
    claim_status_diag = "not_acquired"

    if top_item is not None:
        if top_item.get("grounding_passed") is not True:
            logger.error("Refusing to deliver item without grounding_passed=True")
            top_item = None
            top_paper_id = None
            skip_reason = "grounding_not_verified"
        else:
            # Acquire durable atomic `sending` claim RIGHT BEFORE Telegram transmission.
            # Never permit delivery if acquiring the claim fails or another run owns today's lock.
            try:
                message = format_digest_message(top_item)
                require_legacy_sender()
                claimed, claim = acquire_sending_claim(
                    owner=claim_owner, message=message, expected_day=today_local,
                )
            except SenderNotActiveError as e:
                operational_failure = "sender_not_active"
                delivery_status = "failed"
                logger.error("Refusing delivery: %s", e)
                claimed = False
            except ClaimAcquisitionError as e:
                operational_failure = f"claim_acquisition_failed:{type(e).__name__}"
                delivery_status = "failed"
                claim_status_diag = "acquisition_failed"
                logger.error("Refusing delivery — durable claim acquisition failed: %s", e)
                claimed = False
            else:
                if not claimed:
                    logger.warning("Today's delivery claim is already held — refusing duplicate send")
                    # A losing attempt owns no outcome and must not write a skip.
                    return

            if claimed and top_item is not None:
                claim_status_diag = "sending"
                logger.info("Sending single-topic Telegram message...")
                try:
                    send_telegram_message(telegram_token, telegram_chat_id, message, claim=claim)
                    telegram_sent = True
                    delivery_status = "delivered"
                    try:
                        persisted = mark_delivered_today(top_paper_id or "", owner=claim)
                    except Exception:
                        persisted = False
                    if persisted is not True:
                        operational_failure = "delivered_status_unconfirmed"
                        claim_status_diag = "locked_unconfirmed"
                    else:
                        claim_status_diag = "delivered"
                except PreDeliveryError as e:
                    send_error = e
                    delivery_status = "failed"
                    logger.error("Definitive pre-delivery Telegram failure (non-delivery proven): %s", e)
                    released = False
                    try:
                        released = release_pre_delivery_claim(type(e).__name__, owner=claim)
                    except Exception as exc:
                        logger.error("Could not release pre-delivery claim: %s", exc)
                    claim_status_diag = "released_pre_delivery" if released else "locked_release_failed"
                except Exception as e:
                    # This includes uncertain Telegram outcomes and unexpected
                    # transport failures. Never release an uncertain claim.
                    send_error = e
                    delivery_status = "ambiguous_delivery"
                    claim_status_diag = "ambiguous_delivery_locked"
                    try:
                        persisted = mark_ambiguous_today(type(e).__name__, owner=claim)
                    except Exception:
                        persisted = False
                    if persisted is not True:
                        operational_failure = "ambiguous_status_unconfirmed"
                        claim_status_diag = "locked_unconfirmed"

    logger.info("Exporting digest record to JSON...")
    waiting = None
    if get_last_ranking_outcome()[0] in ("selected", "abstained"):
        try:
            # A pick that provably never went out can still wait for another day.
            sent = top_item if delivery_status in ("delivered", "ambiguous_delivery") else None
            waiting = still_held(ranked_candidates, held, sent, failed_checks, today_local)
            logger.info("Holding %d launch(es): %s", len(waiting), "; ".join(w["launch"] for w in waiting) or "none")
        except Exception as e:
            logger.warning("Could not update the held launches (%s)", type(e).__name__)
    try:
        archived = export_digest(
            top_paper_id=top_paper_id,
            papers_fetched=len(items),
            telegram_sent=telegram_sent,
            workflow_run_id=workflow_run_id,
            delivery_status=delivery_status,
            abstention_reason=skip_reason or None,
            failure_reason=operational_failure or (type(send_error).__name__ if send_error else None),
            top_item=top_item,
            held_launches=waiting,
        )
        if archived is False:
            raise OSError("Archive write not acknowledged")
        logger.info("Digest exported to data/digests.json")
    except Exception as e:
        operational_failure = operational_failure or "archive_write_failed"
        logger.error("Digest export failed (%s)", type(e).__name__)

    if operational_failure is not None:
        _emit_failure_diagnostics(
            delivery_status=delivery_status,
            failure_reason=operational_failure,
            fetch_health=fetch_health,
            claim_status=claim_status_diag,
        )
        sys.exit(1)

    if top_item is not None and not telegram_sent:
        _emit_failure_diagnostics(
            delivery_status=delivery_status,
            failure_reason=type(send_error).__name__ if send_error else "telegram_send_failed",
            fetch_health=fetch_health,
            claim_status=claim_status_diag,
        )
        sys.exit(1)

    if top_item is None:
        logger.info(
            "Quiet/abstained day recorded internally (%s); zero Telegram message sent",
            skip_reason or "no topic",
        )


if __name__ == "__main__":
    main()
