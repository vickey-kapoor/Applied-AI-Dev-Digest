"""Read-only validation shared by recovery and both delivery observations."""

from datetime import datetime
from src import (
    delivery_intent,
    pending_archive,
    preparation_state,
    daily_snapshot,
    collection_store,
)
from src.delivery_preflight import _evaluate, PreparedDelivery
from src.editorial_scope import VERSION, VERIFIER_VERSION, BRIEF_NAMES
from src.editorial_selection import Domain
from src.phase4_schedule import CT
from src.prepared_brief import prepare_brief
from src.shadow_collection import SHADOW_NAMESPACE as NS


def observe(
    get, cutoff: datetime, history: frozenset[str], *, reviewed: dict | None = None
) -> dict:
    day = cutoff.astimezone(CT).date()
    if any(
        get(module._key(NS, day)) is not None
        for module in (delivery_intent, pending_archive)
    ):
        return {"status": "held"}
    record = preparation_state._load(get(preparation_state._key(NS, day)), day)
    snapshot = daily_snapshot._decode_snapshot(get(daily_snapshot._key(NS, day)), day)
    if not snapshot or snapshot["id"] != record["snapshot_id"]:
        raise ValueError("Missing frozen snapshot")
    inputs = snapshot["inputs"]
    if reviewed is not None:
        from src.phase4_profile import adapters

        if inputs["coverage"] != dict.fromkeys(adapters(), "confirmed") or sorted(
            reviewed
        ) != sorted(inputs["revisions"]):
            raise ValueError("Incomplete shadow snapshot")
    audit = record["editorial"]
    if (
        datetime.fromisoformat(inputs["cutoff"]) != cutoff
        or inputs["policy_version"] != VERSION
        or audit["policy_version"] != VERSION
    ):
        raise ValueError("Wrong snapshot policy or cutoff")
    # Every revision must remain replayable, including on a quiet day.
    evidence = None
    for revision in inputs["revisions"]:
        item = collection_store._decode_revision(
            get(collection_store._revision_key(NS, revision)), revision
        )
        if revision == record.get("evidence_revision"):
            evidence = item
    selected = [k for k, v in audit["decisions"].items() if v == "selected"]
    if record["status"] == "skipped":
        if (
            selected
            or "payload" in record
            or record["reason"]
            not in ("previously_delivered", "empty_collection", "no_verified_candidate")
            or set(inputs["coverage"].values()) != {"confirmed"}
        ):
            raise ValueError("Invalid quiet day")
        return {"status": "skipped", "snapshot_id": snapshot["id"]}
    key = record["evidence_revision"]
    if evidence is None:
        raise ValueError("Missing selected revision")
    result = _evaluate(
        day,
        VERIFIER_VERSION,
        load_preparation=lambda _: record,
        load_snapshot=lambda _: snapshot,
        load_revision=lambda _: evidence,
    )
    fields = audit["brief"]
    report = audit["grounding_report"]
    Domain(audit["focus_area"])
    if (
        not isinstance(result, PreparedDelivery)
        or selected != [key]
        or audit["candidate_id"] != key
        or audit["canonical_event_id"] != evidence["canonical_id"]
        or evidence["canonical_id"] in history
        or report["deterministic_checks_passed"] is not True
        or report["violations"] != []
        or report["verification_scope"] != "deterministic_artifacts_only"
        or set(fields) != set(BRIEF_NAMES.values())
    ):
        raise ValueError("Invalid editorial record")
    reproduced = prepare_brief(
        {k: fields[v] for k, v in BRIEF_NAMES.items()},
        verified_primary_source=result.primary_source,
        evidence_revision=key,
        evidence_text=str(evidence["evidence"]),
    )
    if reproduced.payload != result.payload:
        raise ValueError("Prepared payload mismatch")
    return {
        "status": "eligible",
        "snapshot_id": snapshot["id"],
        "payload_sha256": result.payload_sha256,
        "revision": key,
    }
