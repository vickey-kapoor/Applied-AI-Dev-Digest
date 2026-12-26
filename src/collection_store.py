"""Persist collection evidence independently of preparation and delivery."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone

from src.kv_client import kv_compare_and_set, kv_get_raw, kv_set_if_absent

# Leave a day of margin when a seven-day snapshot pins a revision.
_REVISION_TTL = 8 * 24 * 60 * 60
_CHECKPOINT_TTL = 30 * 24 * 60 * 60
_EVIDENCE_LIMIT = 12 * 1024


def _utc(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("Collection timestamps must include a timezone")
    return value.astimezone(timezone.utc).isoformat()


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Candidate:
    canonical_id: str
    source_url: str
    published_at: datetime
    extraction_method: str
    evidence: str
    discovered_via: str | None = None

    def record(self) -> dict[str, str | bool]:
        raw = self.evidence.encode("utf-8")
        bounded = raw[:_EVIDENCE_LIMIT].decode("utf-8", errors="ignore")
        record: dict[str, str | bool] = {
            "canonical_id": self.canonical_id,
            "source_url": self.source_url,
            "published_at": _utc(self.published_at),
            "extraction_method": self.extraction_method,
            "evidence": bounded,
            "evidence_sha256": _hash(bounded),
            "truncated": bounded != self.evidence,
        }
        # Written only when set, so every other revision keeps its ID.
        if self.discovered_via:
            record["discovered_via"] = self.discovered_via
        return record


def _checkpoint_key(namespace: str, source: str) -> str:
    return f"collection:{_hash(namespace)}:checkpoint:{_hash(source)}"


def _revision_key(namespace: str, revision: str) -> str:
    return f"collection:{_hash(namespace)}:revision:{revision}"


def _decode_revision(raw: str | None, revision: str) -> dict[str, str | bool]:
    if raw is None:
        raise ValueError("Collection revision missing")
    record = json.loads(raw)
    if (
        not isinstance(record, dict)
        or _hash(json.dumps(record, sort_keys=True)) != revision
    ):
        raise ValueError("Collection revision inconsistent")
    return record


def read_revision(
    namespace: str, revision: str, *, retain: bool = False
) -> dict[str, str | bool]:
    """Load an immutable evidence record by ID. Missing evidence must fail replay."""
    key = _revision_key(namespace, revision)
    raw = kv_get_raw(key)
    record = _decode_revision(raw, revision)
    assert raw is not None  # A missing value was refused by the decoder.
    if retain and not kv_compare_and_set(key, raw, record, _REVISION_TTL):
        raise RuntimeError("Collection revision expired while being retained")
    return record


def read_checkpoint(namespace: str, source: str) -> str | None:
    """Return the exact stored value to pass back after fetching this source."""
    return kv_get_raw(_checkpoint_key(namespace, source))


def save_collection(
    namespace: str,
    source: str,
    expected_checkpoint: str | None,
    fetched_at: datetime,
    cursor: str | None,
    candidates: list[Candidate],
) -> list[str] | None:
    """Commit a successful source fetch. None means another collector won.

    Each stored revision can be reused across retries. A failed or contested
    write leaves the previously confirmed source checkpoint in place.
    """
    checkpoint = {"cursor": cursor, "fetched_at": _utc(fetched_at)}
    revisions = save_revisions(namespace, candidates)

    key = _checkpoint_key(namespace, source)
    if expected_checkpoint is None:
        committed = kv_set_if_absent(key, checkpoint, _CHECKPOINT_TTL)
    else:
        committed = kv_compare_and_set(
            key, expected_checkpoint, checkpoint, _CHECKPOINT_TTL
        )
    return revisions if committed else None


def save_revisions(namespace: str, candidates: list[Candidate]) -> list[str]:
    """Store immutable evidence without claiming that its source is complete."""
    revisions = {}
    for candidate in candidates:
        record = candidate.record()
        revision = _hash(json.dumps(record, sort_keys=True))
        revisions[revision] = record

    for revision, record in revisions.items():
        key = _revision_key(namespace, revision)
        if not kv_set_if_absent(key, record, _REVISION_TTL):
            existing = kv_get_raw(key)
            if existing is None or json.loads(existing) != record:
                raise ValueError("Collection revision missing or inconsistent")
            if not kv_compare_and_set(key, existing, record, _REVISION_TTL):
                raise RuntimeError("Collection revision changed during replay")
    return list(revisions)
