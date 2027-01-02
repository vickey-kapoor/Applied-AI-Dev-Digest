"""The digest's own record of what it has sent.

`digests.json` is one entry per day, and `get_sent_top_paper_ids` reads it back
so a story cannot be the top pick twice. It is the only JSON the pipeline keeps:
`papers.json`, a 500-item rolling archive, was written for the Vercel dashboard
and read by nothing else.
"""

import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

# Keep a reference to the real datetime class for fromisoformat() when tests freeze `datetime.now`.
_REAL_DATETIME = datetime

from src.constants import DIGEST_CAP_DAYS
from src.logger import get_logger
from src.schedule_guard import DIGEST_TIMEZONE

logger = get_logger(__name__)

# Data directory path
DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")

# Fields that describe the pick, and the most of each worth keeping.
_PICK_FIELDS = ("top_title", "top_url", "top_launch", "pick_reason")
_MAX_PICK_CHARS = 1000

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


def _identity_title(title: str) -> str:
    """Normalize a title for identity keys: case and whitespace only.

    Deliberately conservative. Punctuation is significant here — it is part of
    what separates one release from another — so this must not be swapped for
    fetcher._fuzzy_title, which strips it.
    """
    return " ".join((title or "").strip().lower().split())


def _paper_identity(item: dict) -> str:
    """Build a stable identity key for a paper.

    An explicit identity wins, for sources where one URL covers many items.
    OpenAI's changelog is a single page with no per-entry permalinks, so keying
    on the URL would give all 174 entries the same id — and once one had been
    sent, get_sent_top_paper_ids would suppress the source for good.
    src.fetcher._identity_of reads the same field, so deduplication and
    already-sent both agree on what one item is.
    """
    identity = (item.get("identity") or "").strip().lower()
    if identity:
        return f"id:{identity}"

    url = (item.get("url") or "").strip().lower()
    if url:
        return f"url:{url}"

    source = (item.get("source") or "unknown").strip().lower()
    title = _identity_title(item.get("title", ""))
    return f"title:{source}:{title}"


def _paper_id_for_item(item: dict) -> str:
    """Generate a deterministic ID for new papers."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, _paper_identity(item)))


def get_sent_top_paper_ids() -> set[str]:
    """Return all top_paper_ids that were sent, or may have been.

    An uncertain send may have reached the reader. Offering the story again on
    a later day would be a resend, so it counts as used.
    """
    data = load_json("digests.json")
    return {
        d["top_paper_id"]
        for d in data.get("digests", [])
        if d.get("top_paper_id")
        and (
            d.get("telegram_sent", False)
            or d.get("delivery_status") == "ambiguous_delivery"
        )
    }


def _local_date_for_dt(dt: datetime) -> str:
    """Convert a datetime (aware, or naive treated as UTC) to America/Chicago ISO date."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(DIGEST_TIMEZONE).date().isoformat()


def _entry_local_date(entry: dict) -> str:
    """Resolve the America/Chicago local delivery date of a digest record.

    Preserves compatibility with legacy UTC-dated records by deriving the local
    date from ``run_at`` when ``local_date`` is absent.
    """
    local_date = entry.get("local_date")
    if isinstance(local_date, str) and local_date.strip():
        return local_date.strip()

    run_at = entry.get("run_at")
    if isinstance(run_at, str) and run_at.strip():
        try:
            parsed = _REAL_DATETIME.fromisoformat(run_at.strip().replace("Z", "+00:00"))
            return _local_date_for_dt(parsed)
        except (ValueError, TypeError):
            pass

    return (entry.get("date") or "").strip()


def has_delivered_or_ambiguous_on_date(date_iso: str) -> bool:
    """Return True if `date_iso` (America/Chicago local date) already recorded a
    delivered or ambiguous Telegram attempt, correctly interpreting legacy UTC records."""
    data = load_json("digests.json")
    for entry in data.get("digests", []):
        if _entry_local_date(entry) == date_iso:
            if entry.get("telegram_sent") is True:
                return True
            if entry.get("delivery_status") in ("delivered", "ambiguous_delivery"):
                return True
    return False


def _pick_details(item: dict | None) -> dict[str, str]:
    """What a person needs to review a pick later: its title, link and reason.

    The ranker explains only its first choice. A later candidate is recorded
    with the line the ranker wrote about that candidate instead.
    """
    if not item:
        return {}
    details = {
        "top_title": item.get("title"),
        "top_url": item.get("url"),
        # The model's name when the pick is a launch, so it is not sent again.
        "top_launch": item.get("launch"),
        "pick_reason": item.get("pick_reason") or item.get("headline_note"),
    }
    return {
        key: " ".join(value.split())[:_MAX_PICK_CHARS]
        for key, value in details.items()
        if isinstance(value, str) and value.strip()
    }


def export_digest(
    top_paper_id: str,
    papers_fetched: int,
    telegram_sent: bool = False,
    workflow_run_id: str = None,
    delivery_status: str | None = None,
    abstention_reason: str | None = None,
    failure_reason: str | None = None,
    top_item: dict | None = None,
    held_launches: list[dict] | None = None,
):
    """
    Export digest entry to digests.json keyed by consistent America/Chicago local date.

    Preserves UTC ``run_at`` for exact audit chronology while using ``DIGEST_TIMEZONE``
    for ``date`` and ``local_date`` so scheduler, Redis claims, ledger, and same-day
    duplicate checks agree across UTC midnight crossings and DST transitions.

    ``top_item`` adds the pick's title, link and reason, for later review.
    ``held_launches`` are the launches later days may still send. Leave it out when
    nothing was ranked, so that the previous list stays in use.
    """
    data = load_json("digests.json")
    if "digests" not in data:
        data["digests"] = []

    now = datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    local_today = _local_date_for_dt(now)
    run_at = now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    # Even a late loser with an outdated preflight must preserve terminal evidence.
    if any(_entry_local_date(entry) == local_today and (
        entry.get("telegram_sent") is True
        or entry.get("delivery_status") in ("delivered", "ambiguous_delivery")
    ) for entry in data["digests"]):
        logger.info("Preserving terminal delivery history for %s", local_today)
        return

    # Match existing entry for the same local delivery day (including legacy UTC records)
    for digest in data["digests"]:
        if _entry_local_date(digest) == local_today:
            previous_run_at = digest.get("run_at")
            digest["date"] = local_today
            digest["local_date"] = local_today
            digest["top_paper_id"] = top_paper_id
            digest["papers_fetched"] = papers_fetched
            digest["telegram_sent"] = telegram_sent
            digest["run_at"] = run_at
            # A second run may choose differently. Never describe the old pick.
            for field in _PICK_FIELDS:
                digest.pop(field, None)
            digest.update(_pick_details(top_item))
            if delivery_status is not None:
                digest["delivery_status"] = delivery_status
            if abstention_reason is not None:
                digest["abstention_reason"] = abstention_reason
            if failure_reason is not None:
                digest["failure_reason"] = failure_reason
            if held_launches is not None:
                digest["held_launches"] = held_launches
            if previous_run_at:
                digest["previous_run_at"] = previous_run_at
                logger.warning(
                    "Second run for local date %s (previous at %s)",
                    local_today,
                    previous_run_at,
                )
            if workflow_run_id:
                digest["workflow_run_id"] = workflow_run_id
            save_json("digests.json", data)
            logger.info("Updated digest for %s", local_today)
            return

    # Create new entry
    digest = {
        "date": local_today,
        "local_date": local_today,
        "run_at": run_at,
        "top_paper_id": top_paper_id or "",
        "papers_fetched": papers_fetched,
        "telegram_sent": telegram_sent,
        "workflow_run_id": workflow_run_id or "",
        **_pick_details(top_item),
    }
    if delivery_status is not None:
        digest["delivery_status"] = delivery_status
    if abstention_reason is not None:
        digest["abstention_reason"] = abstention_reason
    if failure_reason is not None:
        digest["failure_reason"] = failure_reason
    if held_launches is not None:
        digest["held_launches"] = held_launches

    # Add to beginning of list
    data["digests"].insert(0, digest)

    # Keep only last N days
    data["digests"] = data["digests"][:DIGEST_CAP_DAYS]

    save_json("digests.json", data)
    logger.info("Exported digest for %s", local_today)
