"""Seal the cloud review before cutoff. Readers never consult mutable inputs."""

import hashlib
import json
import re
from datetime import date, time, timedelta
from pathlib import Path

from src import phase4_profile
from src.collection_store import _decode_revision, _revision_key
from src.constants import ANTHROPIC_RELEASE_NOTES_URL, OPENAI_CHANGELOG_URL
from src.digest_archive import bootstrap, ledger, sent_ids
from src.json_exporter import _entry_local_date, _paper_id_for_item
from src.kv_client import kv_set_if_absent
from src.openai_call import unique_fields
from src.phase4_schedule import CT, instant
from src.shadow_collection import SHADOW_NAMESPACE as NS

from src.phase4_schedule import CLOUD_START, CLOUD_LAST

# Historical window retained for existing offline rehearsal clients.
START, LAST = CLOUD_START, CLOUD_LAST

LEDGER = Path("data/digests.json")


def key(day: date, kind: str) -> str:
    return f"{NS}:cloud:{day}:{kind}"


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _read(get, day, kind):
    raw = get(key(day, kind))
    if not raw or len(raw.encode()) > 512000:
        raise ValueError("Missing or oversized cloud packet")
    return json.loads(raw, object_pairs_hook=unique_fields)


def _history(raw, day):
    rows = ledger(raw)
    days = [date.fromisoformat(_entry_local_date(row)) for row in rows]
    if max(days) != day - timedelta(days=1) or any(
        row.get("delivery_status") == "ambiguous_delivery" for row in rows
    ):
        raise ValueError("Stale, future or ambiguous ledger")
    ids = set(sent_ids(bootstrap(raw)))
    ids.update(
        row["canonical_event_id"]
        for row in rows
        if row["telegram_sent"] and "canonical_event_id" in row
    )
    if not ids or not all(
        isinstance(i, str) and i.strip() and i.strip() == i for i in ids
    ):
        raise ValueError("Invalid sent history")
    return ids


def _legacy_ids(canonical: str, source_url: str) -> set[str]:
    """Recover legacy item IDs without rewriting primary-source evidence."""
    prefix = {
        OPENAI_CHANGELOG_URL: "openai-changelog:",
        ANTHROPIC_RELEASE_NOTES_URL: "anthropic-release-notes:",
    }.get(source_url)
    if prefix and canonical.startswith(prefix):
        # A release-notes page is shared by many unrelated entries.
        return {_paper_id_for_item({"identity": canonical})}

    urls = {canonical, source_url}
    paper = re.fullmatch(
        r"https://arxiv[.]org/abs/([0-9]{4}[.][0-9]{4,5}(?:v[1-9][0-9]*)?)", source_url
    )
    if paper and canonical == source_url:
        urls.add("https://huggingface.co/papers/" + paper[1])
    return {_paper_id_for_item({"url": url}) for url in urls}


def _validated(get, day, packet):
    if (
        packet.keys() != {"namespace", "day", "delivery", "responses"}
        or packet["namespace"] != NS
        or packet["day"] != str(day)
        or packet["delivery"] != "pending"
        or not isinstance(packet["responses"], dict)
    ):
        raise ValueError("Invalid review scope")
    raw = LEDGER.read_bytes()
    ids = _history(raw, day)
    rows = packet["responses"]
    for revision, row in rows.items():
        if not re.fullmatch("[0-9a-f]{64}", revision) or row.keys() != {
            "assessment",
            "draft",
        }:
            raise ValueError("Invalid reply")
        source = _decode_revision(get(_revision_key(NS, revision)), revision)
        canonical = source["canonical_id"]
        if not isinstance(canonical, str) or not canonical.strip():
            raise ValueError("Invalid event")
        source_url = source["source_url"]
        if not isinstance(source_url, str) or not source_url.strip():
            raise ValueError("Invalid source URL")
        if _legacy_ids(canonical, source_url) & ids:
            ids.add(canonical)
    return _digest(raw), frozenset(ids), rows


def _checksum(packet):
    return _digest(json.dumps(packet, sort_keys=True, allow_nan=False).encode())


def load(get, day):
    bundle = _read(get, day, "sealed")
    if bundle.get("sources") != (
        sorted(phase4_profile.adapters()) if phase4_profile.expanded() else None
    ):
        raise ValueError("Sealed source roster changed")
    packet = bundle["review"]
    digest, history, rows = _validated(get, day, packet)
    if digest != bundle["ledger"] or _checksum(packet) != bundle["checksum"]:
        raise ValueError("Changed inputs")
    return history, rows, bundle["checksum"]


def seal(get, clock):
    from src.phase4_prepare import _client
    from src.prepare_snapshot import _load_evidence
    from src.editorial_model import assess_editorial_pool
    from src.brief_model import draft_candidate

    now = clock()
    day = now.astimezone(CT).date()
    start, last = phase4_profile.window()
    if not start <= day <= last or not instant(day, time(4, 30)) <= now < instant(
        day, time(5)
    ):
        raise ValueError("Outside review window")
    packet = _read(get, day, "inbox")
    digest, _, rows = _validated(get, day, packet)
    expanded = phase4_profile.expanded()
    if expanded:
        if now < instant(day, time(4, 50)):
            raise ValueError("Review submission still open")
        phase4_profile.require_review(get, day, now, rows)
    for revision, row in rows.items():
        evidence = _load_evidence(NS, revision)
        assessment = dict(row["assessment"], index=0)
        result = assess_editorial_pool(
            _client({"assessments": [assessment]}), (evidence,), v2=True
        )[0]
        if not result.rejection_reason:
            draft_candidate(_client(row["draft"]), evidence, v2=True)
        elif expanded and row["draft"] != {}:
            raise ValueError("Unexpected rejected draft")
    checksum = _checksum(packet)
    if clock() >= instant(day, time(5)):
        raise ValueError("Review too late")
    bundle = dict(review=packet, ledger=digest, checksum=checksum)
    if expanded:
        bundle["sources"] = sorted(phase4_profile.adapters())
    if len(json.dumps(bundle).encode()) > 512000:
        raise ValueError("Oversized sealed review")
    kv_set_if_absent(key(day, "sealed"), bundle, 8 * 86400)
    if load(get, day)[2] != checksum:
        raise ValueError("Conflicting review")
    return {
        "status": "sealed",
        "day": str(day),
        "revisions": len(rows),
        "checksum": checksum,
    }
