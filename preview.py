"""Generate a digest preview without sending to Telegram. Outputs JSON to stdout.

Runs the same fetch, article-text, fail-closed ranking, and grounded summarization
path as main.py without touching Telegram or acquiring delivery claims.
"""

import json
import os
import sys

from dotenv import load_dotenv

from src.constants import DIGEST_MAX_RESULTS
from src.topic_config import get_active_keywords
from src.fetcher import fetch_all
from src.article_fetcher import attach_article_text
from src.news_ranker import get_last_ranking_outcome, rank_news_ranked, reset_last_ranking_outcome
from src.news_summarizer import summarize_release
from src.logger import get_logger

logger = get_logger(__name__)


def main():
    load_dotenv()

    openai_key = os.getenv("OPENAI_API_KEY")
    if not openai_key:
        json.dump({"error": "OPENAI_API_KEY not set"}, sys.stdout)
        sys.exit(1)

    active_keywords = get_active_keywords()

    try:
        items = fetch_all(max_results=DIGEST_MAX_RESULTS, filter_keywords=active_keywords)
    except Exception as e:
        json.dump({"error": f"Fetch failed: {e}"}, sys.stdout)
        sys.exit(1)

    if not items:
        json.dump({"abstained": True, "reason": "No items found"}, sys.stdout)
        sys.exit(0)

    try:
        items = attach_article_text(items)
    except Exception:
        pass

    reset_last_ranking_outcome()
    try:
        ranked = rank_news_ranked(items, openai_key)
    except Exception as e:
        json.dump({"error": f"Ranking failed: {e}"}, sys.stdout)
        sys.exit(1)

    if not ranked:
        outcome_status, outcome_detail = get_last_ranking_outcome()
        if outcome_status == "operational_error":
            json.dump({"error": f"Ranking operational failure: {outcome_detail}"}, sys.stdout)
            sys.exit(1)
        json.dump({"abstained": True, "reason": "Ranker rejected all candidates"}, sys.stdout)
        sys.exit(0)

    top = ranked[0]
    try:
        top = summarize_release(top, openai_key)
    except Exception as e:
        logger.warning("Preview summarization failed: %s", e)

    result = {
        "title": top.get("title", ""),
        "source": top.get("source", ""),
        "url": top.get("url", ""),
        "type": top.get("type", ""),
        "summary": top.get("summary", ""),
        "what_shipped": top.get("what_shipped", ""),
        "capabilities": top.get("capabilities", ""),
        "availability": top.get("availability", ""),
        "why_it_matters": top.get("why_it_matters", ""),
        "caveats": top.get("caveats", ""),
        "release_type": top.get("release_type", ""),
        "detailed_summary": top.get("detailed_summary", ""),
        "topic_id": top.get("topic_id", ""),
        "grounding_passed": top.get("grounding_passed", False),
        "grounding_status": top.get("grounding_status", ""),
        "grounding_violations": top.get("grounding_violations", []),
        "verification_scope": top.get("verification_scope", "deterministic_artifacts_only"),
    }
    json.dump(result, sys.stdout)


if __name__ == "__main__":
    main()
