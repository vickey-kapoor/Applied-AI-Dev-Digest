"""Thread-safe per-source fetch health tracking for operational outage detection."""

from __future__ import annotations

import threading
from typing import Any

_LOCK = threading.Lock()
_HEALTH: dict[str, dict[str, Any]] = {}


def reset_source_health() -> None:
    """Clear per-source health counters before a fetch_all() run."""
    with _LOCK:
        _HEALTH.clear()


def record_source_health(
    source_name: str,
    *,
    attempted: int,
    succeeded: int,
    failed: int,
    error: str = "",
    details: dict[str, Any] | None = None,
) -> None:
    """Record attempted/succeeded/failed request counts and optional sub-stage details."""
    entry: dict[str, Any] = {
        "attempted": max(0, int(attempted)),
        "succeeded": max(0, int(succeeded)),
        "failed": max(0, int(failed)),
        "error": (error or "")[:200],
    }
    if details:
        entry["details"] = dict(details)
    with _LOCK:
        _HEALTH[source_name] = entry


def snapshot_source_health() -> dict[str, dict[str, Any]]:
    """Return a shallow copy of current per-source health metrics."""
    with _LOCK:
        return {k: dict(v) for k, v in _HEALTH.items()}
