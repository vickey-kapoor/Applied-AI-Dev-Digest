"""Bounded shadow orchestration. No sending, claims, or archive updates."""

import hashlib
import json
import logging
import os
import re
import sys
from datetime import date, datetime, time, timezone

from src import phase4_profile
from src.phase4_schedule import CT, instant, resolve
from src.shadow_collection import SHADOW_NAMESPACE as NS
from src.shadow_delivery_cli import _ShadowReader
from src.shadow_redis_readiness import SHADOW_IDENTITY_KEY

ENV = os.environ

_SAFE_ERROR_CODES = {
    "Unreviewed input": "reviewed_input_hash_mismatch",
    "Invalid shadow environment": "shadow_environment_invalid",
    "Unknown shadow store": "shadow_store_identity_mismatch",
    "Unsafe dispatch": "unsafe_dispatch",
    "Retry no longer belongs to this slot": "stale_retry_slot",
    "Unknown shadow operator": "unknown_operator",
    "Unauthorized cloud window": "unauthorized_window",
    "Missing manifest": "collection_manifest_missing",
    "Invalid revision": "invalid_revision",
    "Missing frozen snapshot": "snapshot_missing",
    "Wrong snapshot policy or cutoff": "snapshot_mismatch",
    "Invalid quiet day": "quiet_day_invalid",
    "Missing selected revision": "selected_revision_missing",
    "Invalid editorial record": "editorial_record_invalid",
    "Prepared payload mismatch": "prepared_payload_mismatch",
    "Shadow history scope mismatch": "reviewed_history_scope_mismatch",
}


def _safe_error_code(error: Exception) -> str:
    """Return a fixed diagnostic code without exposing exception text or inputs."""
    if type(error) is json.JSONDecodeError:
        return "malformed_json"
    if type(error) is KeyError:
        return "missing_required_field"
    if type(error) is ValueError:
        if len(error.args) == 1 and type(error.args[0]) is str:
            return _SAFE_ERROR_CODES.get(error.args[0], "validation_failed")
        return "validation_failed"
    return "unexpected_error"


def _reviewed(name):
    raw = ENV[name].encode()
    if hashlib.sha256(raw).hexdigest() != ENV[name + "_SHA256"]:
        raise ValueError("Unreviewed input")
    return raw


def _reader(stage):
    endpoint = ENV["SHADOW_KV_REST_API_URL"]
    readonly = "SHADOW_KV_REST_READ_ONLY_TOKEN"
    writer = "SHADOW_KV_REST_API_TOKEN"
    token, other = (readonly, writer) if stage == "deliver" else (writer, readonly)
    if any(
        k in ENV
        for k in (
            other,
            "KV_REST_API_URL",
            "KV_REST_API_TOKEN",
            "OPENAI_API_KEY",
            "TELEGRAM_BOT_TOKEN",
        )
    ) or not re.fullmatch(r"https://[a-z0-9-]+[.]upstash[.]io", endpoint):
        raise ValueError("Invalid shadow environment")
    reader = _ShadowReader(endpoint, ENV[token].strip())
    marker = ENV["SHADOW_REDIS_EXPECTED_IDENTITY"].strip()
    if not marker or reader._raw(SHADOW_IDENTITY_KEY) != marker:
        raise ValueError("Unknown shadow store")
    return reader


def _run(stage, created, clock):
    event = ENV["GITHUB_EVENT_NAME"]
    if (
        ENV["GITHUB_REF"] != "refs/heads/main"
        or ENV["DELIVERY_DRY_RUN"] != "true"
        or event not in ("schedule", "workflow_dispatch")
        or ENV["PHASE4_SHADOW_ENABLED"] != "true"
    ):
        raise ValueError("Unsafe dispatch")
    slot = resolve(
        stage,
        created,
        clock(),
        date.fromisoformat(ENV["PHASE4_START_DATE"]),
        ENV["SHADOW_SCHEDULE"] if event == "schedule" else None,
    )
    if slot is None:
        return {"status": "inactive"}
    expected = ENV.get("PHASE4_RETRY_SLOT")
    if expected and (
        event != "workflow_dispatch"
        or slot.isoformat() != expected
        or ENV.get("PHASE4_OPERATOR") != "cloud"
    ):
        raise ValueError("Retry no longer belongs to this slot")
    mode = ENV.get("PHASE4_OPERATOR", "") or "local"
    if mode not in ("local", "verify", "cloud"):
        raise ValueError("Unknown shadow operator")
    if mode != "local":
        from src.cloud_inputs import START

        if ENV["PHASE4_START_DATE"] != str(START):
            raise ValueError("Unauthorized cloud window")
    expanded = phase4_profile.expanded()
    reader = _reader(stage)
    day = slot.astimezone(CT).date()
    cutoff = instant(day, time(5))
    meta = {
        "day": day.isoformat(),
        "slot": slot.isoformat(),
        "observed_at": clock().isoformat(),
    }
    if stage == "collect":
        from src.shadow_preparation import _shadow_redis
        from src.collect_digest import collect_digest, collection_run_id
        from src.collection_runner import read_run

        with _shadow_redis():
            summary = collect_digest(
                NS, slot, adapters=phase4_profile.adapters() if expanded else None
            )
            manifest = read_run(NS, collection_run_id(slot))
            if manifest is None:
                raise ValueError("Missing manifest")
            revisions = sorted(
                {
                    r
                    for row in manifest["observations"].values()
                    for r in row["revision_ids"]
                }
            )
            if any(not re.fullmatch("[0-9a-f]{64}", r) for r in revisions):
                raise ValueError("Invalid revision")
            return {**meta, **summary, "revisions": revisions}

    from src.phase4_observe import observe
    from src.shadow_recovery_dispatch import parse_history, Delivery

    if mode == "cloud":
        from src.cloud_inputs import load

        history, rows, checksum = load(reader._raw, day)
        meta["cloud_review"] = checksum
        delivery = Delivery.PENDING
    else:
        delivery, history = parse_history(_reviewed("PHASE4_HISTORY"), day)
    if delivery != Delivery.PENDING:
        return {**meta, "status": "held"}
    if stage == "deliver":
        return {
            **meta,
            **observe(
                reader._raw, cutoff, history, reviewed=rows if expanded else None
            ),
        }

    from src.openai_call import unique_fields
    from src.phase4_prepare import prepare
    from src.shadow_preparation import _shadow_redis

    if mode != "cloud":
        rows = json.loads(
            _reviewed("PHASE4_RESPONSES"), object_pairs_hook=unique_fields
        )
    if not isinstance(rows, dict):
        raise ValueError("Invalid replies")
    with _shadow_redis():
        result = prepare(
            stage,
            cutoff,
            rows,
            history,
            clock,
            adapters=phase4_profile.adapters() if expanded else None,
        )
    if result["status"] in ("existing", "completed", "ready", "skipped"):
        check = observe(
            reader._raw, cutoff, history, reviewed=rows if expanded else None
        )
        return {**meta, "preparation": result["status"], **check}
    return {**meta, **result}


def main() -> int:
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        stage, created = sys.argv[1:]
        report = _run(
            stage, datetime.fromisoformat(created), lambda: datetime.now(timezone.utc)
        )
    except Exception as error:  # noqa: BLE001
        code = _safe_error_code(error)
        report = {"status": "unavailable"}
        if code not in {"validation_failed", "unexpected_error"}:
            report["error"] = code
    finally:
        logging.disable(previous)
    print(json.dumps(report, sort_keys=True))
    return (
        0 if report["status"] in ("inactive", "confirmed", "eligible", "skipped") else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
