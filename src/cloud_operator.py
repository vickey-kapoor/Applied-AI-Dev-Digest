"""Bounded GitHub Actions supervisor for the January shadow window."""

import json
import os
import logging
import subprocess
import sys
from datetime import datetime, time, timedelta, timezone
from src import phase4_profile
from src.phase4_schedule import CT, TIMES, instant, cron

REPO = "vickey-kapoor/Applied-AI-Dev-Digest"


def gh(*args):
    if not phase4_profile.expanded():
        raise ValueError("Offline replay cannot access GitHub")
    return (
        subprocess.check_output(["gh", *args], stderr=subprocess.PIPE, timeout=30)
        .decode()
        .strip()
    )


def _runs(stage, slot):
    pages = json.loads(
        gh(
            "api",
            "--paginate",
            "--slurp",
            f"repos/{REPO}/actions/workflows/{stage}.yml/runs?branch=main&created={slot.date()}&per_page=100",
        )
    )
    if (
        not pages
        or sum(len(page["workflow_runs"]) for page in pages) != pages[0]["total_count"]
    ):
        raise ValueError("Incomplete run history")
    return [r for page in pages for r in page["workflow_runs"]]


def retry(stage, slot, now):
    stamp = slot.isoformat()
    for run in _runs(stage, slot):
        created = datetime.fromisoformat(run["created_at"])
        if not slot <= created <= now + timedelta(minutes=2):
            continue
        if run["event"] == "workflow_dispatch":
            # A manual run also consumes the backup opportunity.
            return "manual"
        if (
            run["event"] == "schedule"
            and run["display_title"] == f"{stage} {cron(stage, slot)}"
        ):
            if run["status"] != "completed" or run["conclusion"] == "success":
                return "covered"
    gh(
        "workflow",
        "run",
        stage + ".yml",
        "--repo",
        REPO,
        "--ref",
        "main",
        "-f",
        "retry_slot=" + stamp,
    )
    return "dispatched"


def audit(day):
    from src.phase4 import _reader
    from src.collection_store import _revision_key, _decode_revision
    from src.prepare_snapshot import decode_evidence, prepare_evidence
    from src.phase4_prepare import recorded_adapters
    from src.cloud_inputs import load
    from src.daily_snapshot import _decode_snapshot, _key
    from src.phase4_observe import observe
    from src.shadow_collection import SHADOW_NAMESPACE as NS

    get = _reader("deliver")._raw
    history, rows, digest = load(get, day)
    snapshot = _decode_snapshot(get(_key(NS, day)), day)
    if not snapshot or not set(snapshot["inputs"]["revisions"]) <= rows.keys():
        raise ValueError("Incomplete review")
    report = observe(
        get,
        instant(day, time(5)),
        history,
        reviewed=rows if phase4_profile.expanded() else None,
    )
    if report["status"] not in {"skipped", "eligible"}:
        raise ValueError("Unresolved day")
    evidence = {
        r: decode_evidence(r, _decode_revision(get(_revision_key(NS, r)), r))
        for r in snapshot["inputs"]["revisions"]
    }
    assess, draft = recorded_adapters(rows)
    complete = set(snapshot["inputs"]["coverage"].values()) == {"confirmed"}
    replay = prepare_evidence(
        NS,
        snapshot["id"],
        evidence,
        collection_complete=complete,
        assess=assess,
        draft=draft,
        v2=True,
        read_delivered_identities=lambda _: history,
    )
    cloud_hash = replay.brief.payload_sha256 if replay.brief else None
    same = (replay.status == "skipped" and report["status"] == "skipped") or (
        replay.status == "ready" and cloud_hash == report.get("payload_sha256")
    )
    return {
        **report,
        "cloud_status": replay.status,
        "cloud_reason": replay.reason,
        "cloud_payload_sha256": cloud_hash,
        "complete_coverage": complete,
        "same_outcome": same,
        "cloud_review": digest,
        "coverage": snapshot["inputs"]["coverage"],
    }


def operate(action, clock):
    env = os.environ
    mode = env.get("PHASE4_OPERATOR")
    start, last = phase4_profile.window()
    if (
        env["GITHUB_REPOSITORY"] != REPO
        or env["GITHUB_REF"] != "refs/heads/main"
        or env["GITHUB_EVENT_NAME"] not in ("schedule", "workflow_dispatch")
        or env["PHASE4_SHADOW_ENABLED"] != "true"
        or env["DELIVERY_DRY_RUN"] != "true"
        or env["PHASE4_START_DATE"] != str(start)
        or mode not in {"cloud", "verify"}
    ):
        raise ValueError("Disabled")
    now = clock()
    here = now.astimezone(CT)
    day = here.date()
    if action == "stop":
        if mode != "cloud" or not instant(last, time(21)) <= now < instant(
            last + timedelta(days=1), time(0)
        ):
            return {"status": "inactive"}

        def variable(name):
            return gh("variable", "get", name, "--repo", REPO)

        if phase4_profile.expanded() and (
            variable("PHASE4_SOURCE_PROFILE") != phase4_profile.PROFILE
            or variable("PHASE4_WARMUP_DATE") != str(phase4_profile.WARMUP)
        ):
            raise ValueError("Window changed")
        if (
            variable("PHASE4_START_DATE") != str(start)
            or variable("PHASE4_OPERATOR") != "cloud"
        ):
            raise ValueError("Window changed")
        if not now <= clock() < instant(last + timedelta(days=1), time(0)):
            return {"status": "inactive"}
        gh(
            "variable",
            "set",
            "PHASE4_SHADOW_ENABLED",
            "--repo",
            REPO,
            "--body",
            "false",
        )
        if variable("PHASE4_SHADOW_ENABLED") != "false":
            raise RuntimeError("Shutdown not confirmed")
        return {"status": "disabled"}
    if not start <= day <= last:
        return {"status": "inactive"}
    if action == "audit":
        if here.time() < time(8):
            return {"status": "inactive"}
        return audit(day)
    if action == "seal":
        from src.phase4 import _reader
        from src.cloud_inputs import seal
        from src.shadow_preparation import _shadow_redis

        get = _reader("process")._raw
        with _shadow_redis():
            return seal(get, clock)
    if action != "retry" or mode != "cloud":
        return {"status": "inactive"}
    # Pin the original occurrence even if a job was queued or re-run later.
    created = datetime.fromisoformat(env["OPERATOR_CREATED_AT"])
    if (
        created.utcoffset() is None
        or created > now
        or created.astimezone(CT).date() != day
    ):
        return {"status": "inactive"}
    for stage, times in TIMES.items():
        for at in times:
            slot = instant(day, at)
            trigger = slot + timedelta(minutes=8)
            offset = trigger.date() - day
            first_trigger, last_trigger = start + offset, last + offset
            dates = f"{first_trigger.day}-{last_trigger.day}"
            expected = (
                f"{trigger.minute} {trigger.hour} {dates} {first_trigger.month} *"
            )
            if (
                env["GITHUB_EVENT_NAME"] == "schedule"
                and env["SHADOW_SCHEDULE"] != expected
            ):
                continue
            if trigger <= created <= now < slot + timedelta(minutes=15):
                return {
                    "status": retry(stage, slot, now),
                    "stage": stage,
                    "slot": slot.isoformat(),
                }
    return {"status": "inactive"}


def main():
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        report = operate(sys.argv[1], lambda: datetime.now(timezone.utc))
    except Exception:
        report = {"status": "unavailable"}
    finally:
        logging.disable(previous)
    print(json.dumps(report, sort_keys=True))
    return int(
        report["status"] == "unavailable"
        or report.get("cloud_status") == "failed"
        or report.get("complete_coverage") is False
        or (
            os.environ.get("PHASE4_OPERATOR") == "cloud"
            and report.get("same_outcome") is False
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
