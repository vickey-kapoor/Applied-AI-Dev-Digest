"""Prove a stored ready brief again from its structured fields and evidence."""

from src.digest_claim import payload_hash
from src.editorial_scope import BRIEF_NAMES, VERSION
from src.editorial_selection import Domain
from src.failure_notes import note
from src.prepared_brief import prepare_brief


def is_complete(prepared: dict, evidence: dict[str, str | bool]) -> bool:
    """Return True only for the exact message that verification would produce now.

    A stored hash proves nothing by itself, because whoever changed the message
    could change the hash too. The grounding check runs again on the frozen source.
    """
    try:
        editorial, revision = prepared["editorial"], prepared["evidence_revision"]
        stored = editorial["brief"]
        if (
            editorial["policy_version"] != VERSION
            or editorial["grounding_report"]["deterministic_checks_passed"] is not True
            or editorial["decisions"][revision] != "selected"
            or set(stored) != set(BRIEF_NAMES.values())
        ):
            return False
        Domain(editorial["focus_area"])
        brief = prepare_brief(
            {short: stored[name] for short, name in BRIEF_NAMES.items()},
            verified_primary_source=str(evidence["source_url"]),
            evidence_revision=revision,
            evidence_text=str(evidence["evidence"]),
        )
        return (
            brief.payload == prepared["payload"]
            and payload_hash(brief.payload) == prepared["payload_sha256"]
        )
    except Exception as error:
        note(error)
        return False
