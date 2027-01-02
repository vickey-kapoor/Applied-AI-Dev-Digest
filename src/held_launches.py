"""Hold good model launches that were passed over, so they can be sent later.

The digest sends one story a day. A launch the ranker wanted but ranked below
the day's pick used to vanish once it left the sources' 72-hour window, or as
soon as two newer posts from the same lab took that source's places. Each day's
record now lists the launches still waiting, and the next run ranks them again.

Losing a held launch is better than sending one story twice, so any sign that a
launch was already sent ends its hold.
"""

import re
from datetime import date

from src.json_exporter import _paper_id_for_item, load_json
from src.logger import get_logger

logger = get_logger(__name__)

# Days after the one on which a launch was first passed over. Five always
# reaches a weekend, when new stories are fewest.
HOLD_DAYS = 5
# The most launches that wait at once, which bounds what a run adds to ranking.
HELD_LIMIT = 3

# The longest stored value of each field. A launch is rebuilt from these.
_FIELDS = {
    "title": 300,
    "url": 1000,
    "source": 100,
    "published": 40,
    "type": 40,
    "topic_id": 80,
    "identity": 300,
    "summary": 400,
    "launch": 80,
    "held_since": 10,
}
_REQUIRED = ("title", "url", "source", "launch", "held_since")
# A changelog entry shares its page with others, so its text cannot be reread.
_ENTRY_CHARS = 4000


def _names(text: object) -> str:
    """Reduce text to spaced words and whole versions.

    "Qwen2.5" equals "Qwen 2.5" and stays apart from "Qwen2".
    """
    words = re.findall(r"\d+(?:\.\d+)*[^\W\d_]*|[^\W\d_]+", str(text or "").casefold())
    return f" {' '.join(words)} " if words else ""


def _was_sent(launch: str, sent: list[dict]) -> bool:
    """Whether a sent story was about this model, under any title or address."""
    name = _names(launch)
    for row in sent:
        other = _names(row.get("top_launch"))
        if name in _names(row.get("top_title")) or name in other:
            return True
        # A longer name for the same model, such as "GPT-6.3" and "GPT-6.3 Astra".
        if other and other in name:
            return True
    return False


def _sent_rows(rows: list[dict]) -> list[dict]:
    return [
        row
        for row in rows
        if row.get("telegram_sent")
        or row.get("delivery_status") == "ambiguous_delivery"
    ]


def _usable(item: object, today: date) -> bool:
    if not isinstance(item, dict) or not all(
        isinstance(value, str) for value in item.values()
    ):
        return False
    if not all(item.get(key, "").strip() for key in _REQUIRED):
        return False
    try:
        waited = (today - date.fromisoformat(item["held_since"])).days
    except ValueError:
        return False
    return 0 <= waited <= HOLD_DAYS and bool(_names(item["launch"]))


def read_held(today: str) -> list[dict]:
    """Return the launches still waiting, from the newest record that lists any.

    A day that never ranked writes no list, so an older one still counts. A
    record that cannot be read holds nothing: it must not stop the digest.
    """
    try:
        rows = load_json("digests.json").get("digests", [])
        listed: list = next(
            (row["held_launches"] for row in rows if "held_launches" in row), []
        )
        day, sent = date.fromisoformat(today), _sent_rows(rows)
        sent_ids = {row.get("top_paper_id") for row in sent}
        return [
            dict(item)
            for item in listed
            if _usable(item, day)
            and _paper_id_for_item(item) not in sent_ids
            and not _was_sent(item["launch"], sent)
        ][:HELD_LIMIT]
    except Exception as error:
        logger.warning("Could not read the held launches (%s)", type(error).__name__)
        return []


def add_held(items: list[dict], held: list[dict]) -> list[dict]:
    """Add held launches to today's items, marking those that were fetched again."""
    waiting = {_paper_id_for_item(item): item for item in held}
    pool = []
    for item in items:
        known = waiting.pop(_paper_id_for_item(item), None)
        pool.append({**item, "held_since": known["held_since"]} if known else item)
    return pool + list(waiting.values())


def _record(item: dict, since: str) -> dict:
    kept = {**item, "held_since": since}
    record = {
        key: " ".join(kept[key].split())[:size]
        for key, size in _FIELDS.items()
        if isinstance(kept.get(key), str) and kept[key].strip()
    }
    if record.get("identity") and isinstance(item.get("article_text"), str):
        record["article_text"] = item["article_text"][:_ENTRY_CHARS]
    return record


def still_held(
    ranked: list[dict],
    held: list[dict],
    sent_item: dict | None,
    failed_ids: set[str],
    today: str,
) -> list[dict]:
    """Return the launches to hold after today, in the order they were ranked.

    Only launches the ranker kept today stay. One whose brief failed the fact
    check does not, because it would take one of the day's two attempts again.
    ``sent_item`` is the story that reached the reader, or may have.
    """
    day = date.fromisoformat(today)
    sent = _sent_rows(load_json("digests.json").get("digests", []))
    if sent_item:
        sent.append(
            {"top_title": sent_item.get("title"), "top_launch": sent_item.get("launch")}
        )
        failed_ids = failed_ids | {_paper_id_for_item(sent_item)}
    since = {_names(item["launch"]): item["held_since"] for item in held}
    waiting: dict[str, dict] = {}
    for item in ranked:
        name = _names(item.get("launch"))
        if not name or name in waiting or _paper_id_for_item(item) in failed_ids:
            continue
        # Another page about a held launch does not restart its days.
        first = item.get("held_since") or since.get(name) or today
        record = _record(item, first)
        if _usable(record, day) and not _was_sent(item["launch"], sent):
            waiting[name] = record
    return list(waiting.values())[:HELD_LIMIT]
