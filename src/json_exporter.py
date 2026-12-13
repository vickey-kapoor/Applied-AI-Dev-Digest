"""JSON export utilities for dashboard data."""

import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from src.constants import PAPERS_CAP, DIGEST_CAP_DAYS
from src.logger import get_logger
from src.relevance_filter import canonicalize_url

logger = get_logger(__name__)

# Data directory path
DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")

# Allowed filenames for JSON data files
_SAFE_FILENAME = re.compile(r"^[a-zA-Z0-9_\-]+\.json$")


def _validate_filename(filename: str) -> str:
    """Validate and resolve a safe filepath within DATA_DIR."""
    if not _SAFE_FILENAME.match(filename):
        raise ValueError(f"Invalid filename: {filename}")
    filepath = os.path.join(DATA_DIR, filename)
    # Prevent path traversal
    if not os.path.abspath(filepath).startswith(os.path.abspath(DATA_DIR)):
        raise ValueError(f"Path traversal detected: {filename}")
    return filepath


def ensure_data_dir():
    """Ensure the data directory exists."""
    os.makedirs(DATA_DIR, exist_ok=True)


def load_json(filename: str) -> dict:
    """Load JSON file from data directory."""
    filepath = _validate_filename(filename)
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError:
        logger.warning("Invalid JSON in %s, returning empty dict", filename)
        return {}


def save_json(filename: str, data: dict):
    """Save JSON file to data directory."""
    ensure_data_dir()
    filepath = _validate_filename(filename)
    fd, temp_path = tempfile.mkstemp(
        prefix=f".{filename}.",
        suffix=".tmp",
        dir=DATA_DIR,
        text=True,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, filepath)
    except Exception:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
        raise
    logger.info("Saved %s", filepath)


def _normalize_title(title: str) -> str:
    """Normalize titles for identity and deduplication checks."""
    return " ".join((title or "").strip().lower().split())


def _paper_identity(item: dict) -> str:
    """Build a stable identity key for a paper using canonicalized URL when available."""
    raw_url = (item.get("canonical_url") or item.get("url") or "").strip()
    canon_url = canonicalize_url(raw_url)
    if canon_url:
        return f"url:{canon_url}"

    source = (item.get("source") or "unknown").strip().lower()
    title = _normalize_title(item.get("title", ""))
    return f"title:{source}:{title}"


def _legacy_paper_identity(item: dict) -> str:
    """Legacy raw-URL identity key so historical IDs in digests.json remain recognized."""
    url = (item.get("url") or "").strip().lower()
    if url:
        return f"url:{url}"
    source = (item.get("source") or "unknown").strip().lower()
    title = _normalize_title(item.get("title", ""))
    return f"title:{source}:{title}"


def _paper_id_for_item(item: dict) -> str:
    """Generate a deterministic ID for new papers."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, _paper_identity(item)))


def _legacy_paper_id_for_item(item: dict) -> str:
    """Generate the legacy deterministic ID for backward-compat sent-history checks."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, _legacy_paper_identity(item)))


def get_sent_top_paper_ids() -> set[str]:
    """Return all top_paper_ids that have been sent in past digests."""
    data = load_json("digests.json")
    return {
        d["top_paper_id"]
        for d in data.get("digests", [])
        if d.get("top_paper_id") and d.get("telegram_sent", False)
    }


def get_sent_canonical_urls() -> set[str]:
    """Return canonicalized URLs of all items already sent in past digests."""
    digests_data = load_json("digests.json")
    sent_ids = get_sent_top_paper_ids()
    sent_urls: set[str] = set()

    for d in digests_data.get("digests", []):
        if d.get("telegram_sent") and d.get("canonical_url"):
            canon = canonicalize_url(d["canonical_url"])
            if canon:
                sent_urls.add(canon)

    if sent_ids:
        papers_data = load_json("papers.json")
        for paper in papers_data.get("papers", []):
            if paper.get("id") in sent_ids:
                canon = canonicalize_url(paper.get("canonical_url") or paper.get("url") or "")
                if canon:
                    sent_urls.add(canon)

    return sent_urls


def was_digest_sent_today(today_utc: str | None = None) -> bool:
    """Return True if today's digest was already sent or recorded as ambiguous_timeout."""
    target_date = today_utc or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    data = load_json("digests.json")
    for digest in data.get("digests", []):
        if digest.get("date") == target_date and (
            digest.get("telegram_sent", False)
            or digest.get("delivery_status") in ("sent", "ambiguous_timeout")
        ):
            return True
    return False


def export_papers(research_items: list[dict], ranked_paper: dict = None) -> str:
    """
    Export fetched papers to papers.json.

    Args:
        research_items: List of research items from fetch_ai_research
        ranked_paper: The top-ranked paper (optional, to update ranking score)

    Returns:
        ID of the top paper if ranked_paper provided
    """
    data = load_json("papers.json")
    if "papers" not in data:
        data["papers"] = []

    existing_by_identity = {
        _paper_identity(paper): paper
        for paper in data["papers"]
    }
    existing_by_title = {
        _normalize_title(paper.get("title", "")): paper
        for paper in data["papers"]
    }
    top_paper_id = None
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    for item in research_items:
        identity = _paper_identity(item)
        normalized_title = _normalize_title(item.get("title", ""))
        existing_paper = existing_by_identity.get(identity) or existing_by_title.get(normalized_title)

        is_top = bool(ranked_paper) and identity == _paper_identity(ranked_paper)
        source_record = ranked_paper if is_top else item

        if existing_paper:
            if is_top:
                top_paper_id = existing_paper.get("id")
                # Enrich existing record additively with ranking & verified summary metadata
                if ranked_paper.get("ranking_score"):
                    existing_paper["ranking_score"] = ranked_paper["ranking_score"]
                if ranked_paper.get("ranking_reason"):
                    existing_paper["ranking_reason"] = ranked_paper["ranking_reason"]
                for field in ("why_it_matters", "what_it_is", "how_to_use_it", "dev_take", "effort"):
                    if ranked_paper.get(field):
                        existing_paper[field] = ranked_paper[field]
                if ranked_paper.get("raw_summary") and "raw_summary" not in existing_paper:
                    existing_paper["raw_summary"] = ranked_paper["raw_summary"][:1200]
                if ranked_paper.get("summary") and ranked_paper.get("why_it_matters"):
                    existing_paper["summary"] = ranked_paper["summary"][:1000]
                if ranked_paper.get("provenance"):
                    existing_paper["provenance"] = ranked_paper["provenance"]
                if "grounding_status" in ranked_paper:
                    existing_paper["grounding_status"] = ranked_paper["grounding_status"]
            continue

        paper_id = _paper_id_for_item(item)
        if is_top:
            top_paper_id = paper_id

        raw_summary = (
            source_record.get("raw_summary")
            if source_record.get("raw_summary") is not None
            else item.get("summary", "")
        ) or ""
        paper = {
            "id": paper_id,
            "title": source_record.get("title", "Untitled"),
            "summary": (source_record.get("summary", "") or "")[:1000],
            "raw_summary": raw_summary[:1200],
            "source": source_record.get("source", "Unknown"),
            "url": source_record.get("url", ""),
            "canonical_url": source_record.get("canonical_url") or canonicalize_url(source_record.get("url", "")),
            "published_at": source_record.get("published", source_record.get("published_at", now.split("T")[0])),
            "fetched_at": now,
            "type": source_record.get("type", "announcement"),
            "topics": extract_topics(source_record),
            "ranking_score": ranked_paper.get("ranking_score", 0) if is_top else 0,
            "status": "unread",
        }
        if is_top:
            for field in ("why_it_matters", "what_it_is", "how_to_use_it", "dev_take", "effort", "ranking_reason", "grounding_status"):
                if ranked_paper.get(field):
                    paper[field] = ranked_paper[field]
        if source_record.get("provenance"):
            paper["provenance"] = source_record["provenance"]

        data["papers"].append(paper)
        existing_by_identity[identity] = paper
        existing_by_title[normalized_title] = paper

    # Sort by fetched_at descending
    data["papers"].sort(key=lambda x: x.get("fetched_at", ""), reverse=True)

    # Keep only last N papers to prevent unbounded growth
    data["papers"] = data["papers"][:PAPERS_CAP]

    save_json("papers.json", data)
    logger.info("Exported %d papers to papers.json", len(research_items))

    return top_paper_id


def extract_topics(item: dict) -> list[str]:
    """Extract topic tags from a product update item."""
    topics = []

    # Add keyword-based topics for developer product features
    text = f"{item.get('title', '')} {item.get('summary', '')}".lower()

    topic_keywords = {
        "Model Release": ["model", "gpt", "claude", "gemini", "llama", "mistral", "command"],
        "API Update": ["api", "endpoint", "rest"],
        "SDK/Library": ["sdk", "library", "package", "client"],
        "Fine-tuning": ["fine-tun", "custom model", "training"],
        "Embeddings": ["embedding"],
        "Multimodal": ["vision", "image", "audio", "video", "multimodal"],
        "Developer Tools": ["playground", "cli", "console", "dashboard"],
        "Pricing": ["pricing", "cost", "token", "rate limit"],
        "Function Calling": ["function calling", "tool use", "tool calling"],
    }

    for topic, keywords in topic_keywords.items():
        if any(kw in text for kw in keywords):
            if topic not in topics:
                topics.append(topic)

    return topics[:5]  # Limit to 5 topics


def export_digest(
    top_paper_id: str,
    papers_fetched: int,
    pdf_path: str = None,
    telegram_sent: bool = False,
    workflow_run_id: str = None,
    abstained: bool = False,
    canonical_url: str = "",
    delivery_status: str = "",
):
    """
    Export digest entry to digests.json.

    Preserves an already-sent or ambiguous_timeout daily entry if a subsequent
    partial/abstained run occurs.
    """
    data = load_json("digests.json")
    if "digests" not in data:
        data["digests"] = []

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # Check if digest for today already exists
    for digest in data["digests"]:
        if digest.get("date") == today:
            # Never overwrite an already-sent or ambiguous-timeout digest with a non-sent run
            if (
                digest.get("telegram_sent", False)
                or digest.get("delivery_status") in ("sent", "ambiguous_timeout")
            ) and not telegram_sent:
                logger.info("Preserving existing terminal delivery record for %s", today)
                return
            digest["top_paper_id"] = top_paper_id or ""
            digest["papers_fetched"] = papers_fetched
            if pdf_path:
                digest["pdf_path"] = pdf_path
            digest["telegram_sent"] = telegram_sent
            if workflow_run_id:
                digest["workflow_run_id"] = workflow_run_id
            if abstained:
                digest["abstained"] = True
            if canonical_url:
                digest["canonical_url"] = canonical_url
            if delivery_status:
                digest["delivery_status"] = delivery_status
            save_json("digests.json", data)
            logger.info("Updated digest for %s", today)
            return

    # Create new entry
    digest = {
        "date": today,
        "top_paper_id": top_paper_id or "",
        "papers_fetched": papers_fetched,
        "pdf_path": pdf_path or "",
        "telegram_sent": telegram_sent,
        "workflow_run_id": workflow_run_id or "",
    }
    if abstained:
        digest["abstained"] = True
    if canonical_url:
        digest["canonical_url"] = canonical_url
    if delivery_status:
        digest["delivery_status"] = delivery_status

    # Add to beginning of list
    data["digests"].insert(0, digest)

    # Keep only last N days
    data["digests"] = data["digests"][:DIGEST_CAP_DAYS]

    save_json("digests.json", data)
    logger.info("Exported digest for %s", today)
