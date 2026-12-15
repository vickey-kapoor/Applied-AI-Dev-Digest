"""Repair the durable delivery audit from pending Redis events."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from src.delivery_audit import DeliveryAuditEvent, reconcile_delivery_audit
from src.pending_archive import (
    _commit_sha,
    confirm_archived_event,
    pending_archive_events,
)

_MAX_WRITES = 3


@dataclass(frozen=True)
class AuditRevision:
    commit: str
    content: str


def replay_delivery_audit(
    namespace: str,
    day: date,
    read_history: Callable[[], AuditRevision],
    write_history: Callable[[str, str], bool],
) -> str | None:
    """Append pending events to a durable history and acknowledge their commit.

    The reader must read the current durable history and its commit SHA together.
    The writer must update it only if the given commit is still current. False
    denotes a write conflict, while other failures should raise. A successful
    write still needs a durable read that contains all the exact events.
    """
    pending = pending_archive_events(namespace, day)
    if not pending:
        return None
    pending_write = None
    for attempt in range(_MAX_WRITES + 1):
        current = read_history()
        if (
            not isinstance(current, AuditRevision)
            or not _commit_sha(current.commit)
            or not isinstance(current.content, str)
        ):
            raise ValueError("Invalid durable audit revision")
        updated = reconcile_delivery_audit(current.content, pending)
        if pending_write is not None and (
            current.commit == pending_write.commit
            or not current.content.startswith(pending_write.content)
            or updated != current.content
        ):
            raise RuntimeError("Git read did not confirm the acknowledged audit write")
        if updated == current.content:
            return _confirm(namespace, current.commit, pending)
        if attempt == _MAX_WRITES:
            break
        written = write_history(current.commit, updated)
        if written is True:
            pending_write = AuditRevision(current.commit, updated)
        elif written is not False:
            raise ValueError("Invalid audit write acknowledgement")
    raise RuntimeError("Audit write conflicts exhausted the retry limit")


def _confirm(namespace: str, commit: str, pending: list[DeliveryAuditEvent]) -> str:
    for event in pending:
        if not confirm_archived_event(namespace, event, commit):
            raise RuntimeError("Pending archive event disappeared before confirmation")
    return commit
