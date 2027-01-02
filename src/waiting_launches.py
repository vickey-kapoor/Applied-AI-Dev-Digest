"""Hold passed-over launches for the morning digest, from its own daily records.

Each finished preparation lists the launches it found eligible. A later morning
adds those still unsent to its frozen evidence, so they are assessed again after
they leave the 72-hour window. The rules match the noon digest's, in
src/held_launches.py, and delivery history still removes what was sent.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import TYPE_CHECKING

from src.collection_store import read_revision
from src.event_match import _headline
from src.failure_notes import note
from src.held_launches import HELD_LIMIT, HOLD_DAYS, _names, _was_sent
from src.json_exporter import load_json
from src.preparation_state import read_preparation

if TYPE_CHECKING:
    from src.editorial_selection import EditorialAssessment
    from src.prepare_snapshot import PreparationEvidence


@dataclass(frozen=True)
class Waiting:
    """Launches from earlier mornings, and the stories those mornings chose."""

    # Revision to the model's name and the day it was first passed over.
    held: Mapping[str, dict[str, str]] = field(default_factory=dict)
    chosen: tuple[dict, ...] = ()

    def since(self, revision: str, launch: str) -> str | None:
        """Another page about a held launch keeps the day of the first one."""
        if revision in self.held:
            return self.held[revision]["since"]
        days = [
            row["since"]
            for row in self.held.values()
            if _names(row["launch"]) == _names(launch)
        ]
        return min(days, default=None)


def _repeats(revision: str, launch: str, chosen: Collection[dict]) -> bool:
    """Whether another revision about this model was already chosen."""
    return _was_sent(launch, [row for row in chosen if row["revision"] != revision])


def _read(namespace: str, day: date) -> Waiting:
    chosen: list[dict] = []
    listed: dict[str, dict] | None = None
    for back in range(1, HOLD_DAYS + 1):
        record = read_preparation(namespace, day - timedelta(days=back)) or {}
        launches = record.get("editorial", {}).get("launches")
        if launches is None:
            continue  # That morning failed, so an older list still counts.
        if launches["chosen"]:
            chosen.append(launches["chosen"])
        if listed is None:
            listed = launches["waiting"]
    # The noon digest's record names what it sent before the switch.
    chosen += [
        {**row, "revision": ""}
        for row in load_json("digests.json").get("digests", [])
        if row.get("telegram_sent")
        or row.get("delivery_status") == "ambiguous_delivery"
    ]
    held = {}
    for revision, row in (listed or {}).items():
        waited = (day - date.fromisoformat(row["since"])).days
        if not 0 < waited <= HOLD_DAYS or _repeats(revision, row["launch"], chosen):
            continue
        try:
            read_revision(namespace, revision)
        except Exception as error:
            note(error)  # Its stored text expired.
            continue
        held[revision] = row
    return Waiting(held, tuple(chosen))


def read_waiting(namespace: str, day: date) -> Waiting:
    """Read earlier mornings. Unreadable records hold nothing and stop nothing."""
    try:
        return _read(namespace, day)
    except Exception as error:
        note(error)
        return Waiting()


def list_launches(
    day: date,
    evidence: Mapping[str, "PreparationEvidence"],
    assessments: Collection["EditorialAssessment"],
    reasons: Mapping[str, str],
    selected: str | None,
    waiting: Waiting,
) -> dict:
    """Describe the morning's choice and the eligible launches it leaves waiting.

    The chosen launch is listed too. Delivery history drops it once it was sent,
    and a brief that never went out can still be used.
    """
    names = {row.candidate_id: row.launch for row in assessments}
    chosen = None
    if selected is not None:
        chosen = {
            "revision": selected,
            "top_title": _headline(evidence[selected].text)[0][:300],
            "top_launch": names[selected],
        }
    used = [*waiting.chosen, *([chosen] if chosen else [])]
    found: dict[str, tuple[str, dict[str, str]]] = {}
    for row in assessments:
        revision, launch = row.candidate_id, row.launch
        if (
            not launch
            or row.rejection_reason
            or reasons.get(revision) == "grounding-rejected"
            or _repeats(revision, launch, used)
        ):
            continue
        since = waiting.since(revision, launch) or day.isoformat()
        entry = (revision, {"launch": launch, "since": since})
        if revision == selected:
            found[_names(launch)] = entry
        else:
            found.setdefault(_names(launch), entry)
    # The chosen one does not use up a place.
    rows = [entry for entry in found.values() if entry[0] != selected][:HELD_LIMIT]
    rows += [entry for entry in found.values() if entry[0] == selected]
    return {"chosen": chosen, "waiting": dict(rows)}
