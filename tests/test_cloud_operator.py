"""Exercise cloud handoff without live Redis, Actions or a model account."""

import importlib.util
import json
import os
import re
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

import pytest

from tests.test_phase4 import setup_run, inputs, DRAFT, ROW, URL
from src.json_exporter import _paper_id_for_item


def api():
    assert importlib.util.find_spec("src.cloud_operator")
    from src import cloud_inputs, cloud_operator

    return cloud_operator, cloud_inputs


def configure(monkeypatch, tmp_path):
    op, c = api()
    run, db = setup_run(monkeypatch)
    os.environ.update(
        PHASE4_OPERATOR="cloud",
        GITHUB_REPOSITORY=op.REPO,
        PHASE4_START_DATE=str(c.START),
    )
    monkeypatch.setattr(c, "LEDGER", tmp_path / "ledger")
    c.LEDGER.write_text(
        json.dumps(
            {
                "digests": [
                    dict(date="2026-12-18", telegram_sent=True, top_paper_id="one")
                ]
            }
        )
    )
    ids = run("collect", day=c.START)["revisions"]
    packet = dict(
        namespace=c.NS,
        day=str(c.START),
        delivery="pending",
        responses={ids[0]: dict(assessment=ROW.copy(), draft=DRAFT.copy())},
    )
    db[c.key(c.START, "inbox")] = json.dumps(packet)
    return run, db, packet


def at(hour, minute=0, last=False):
    op, c = api()
    return lambda: op.instant(c.LAST if last else c.START, time(hour, minute))


@pytest.mark.parametrize("duplicate", [False, True])
def test_operate_cloud(monkeypatch, tmp_path, duplicate):
    op, c = api()
    run, db, packet = configure(monkeypatch, tmp_path)
    if duplicate:
        c.LEDGER.write_text(
            c.LEDGER.read_text().replace("one", _paper_id_for_item({"url": URL}))
        )
    result = op.operate("seal", at(4, 50))
    assert result == op.operate("seal", at(4, 56))
    assert result["revisions"] == 1
    del db[c.key(c.START, "inbox")]
    expected = "skipped" if duplicate else "eligible"
    for stage, t in (
        ("process", "05:00"),
        ("recover", "06:30"),
        ("deliver", "07:30"),
        ("deliver", "07:45"),
    ):
        report = run(stage, t, c.START)
        assert report["status"] == expected
        assert report["cloud_review"] == result["checksum"]
    before = db.copy()
    assert op.operate("audit", at(8, 18))["status"] == expected
    assert db == before
    key = c.key(c.START, "sealed")
    db[key] = db[key].replace("pending", "ambiguous_delivery")
    with pytest.raises(ValueError):
        run("deliver", "07:45", c.START)
    db[key] = before[key]
    c.LEDGER.write_text(c.LEDGER.read_text() + " ")
    with pytest.raises(ValueError, match="Changed"):
        run("deliver", "07:45", c.START)


def test_verify_keeps_local_authority(monkeypatch, tmp_path):
    op, c = api()
    run, db, packet = configure(monkeypatch, tmp_path)
    os.environ["PHASE4_OPERATOR"] = "verify"
    inputs(c.START, packet["responses"])
    assert op.operate("retry", at(5, 8))["status"] == "inactive"
    assert run("process", "05:00", c.START)["status"] == "eligible"
    assert "cloud_review" not in run("deliver", "07:30", c.START)
    with pytest.raises(ValueError):
        op.operate("audit", at(8))
    os.environ["PHASE4_OPERATOR"] = "cloud"
    with pytest.raises(ValueError):
        run("deliver", "07:30", c.START)


def test_seal_fences(monkeypatch, tmp_path):
    op, c = api()
    run, db, packet = configure(monkeypatch, tmp_path)

    def seal():
        return op.operate("seal", at(4, 50))

    for t in (at(4, 29), at(5)):
        with pytest.raises(ValueError):
            op.operate("seal", t)
    ticks = iter([at(4, 50)(), at(4, 50)(), at(5)()])
    with pytest.raises(ValueError, match="late"):
        op.operate("seal", lambda: next(ticks))
    inbox = c.key(c.START, "inbox")
    for bad in (
        dict(packet, day="wrong"),
        dict(packet, namespace="prod"),
        dict(packet, responses={"bad": {}}),
        dict(packet, delivery="delivered"),
    ):
        db[inbox] = json.dumps(bad)
        with pytest.raises(ValueError):
            seal()
    db[inbox] = json.dumps(packet)
    original = c.LEDGER.read_text()
    for bad in [
        original.replace("18", "17"),
        original.replace("18", "19"),
        original.replace("true", "false"),
    ]:
        c.LEDGER.write_text(bad)
        with pytest.raises(ValueError):
            seal()
    c.LEDGER.write_text(original)
    assert seal()["status"] == "sealed"
    db[inbox] = json.dumps(dict(packet, responses={}))
    with pytest.raises(ValueError, match="Conflicting"):
        seal()
    os.environ["SHADOW_KV_REST_READ_ONLY_TOKEN"] = os.environ.pop(
        "SHADOW_KV_REST_API_TOKEN"
    )
    with pytest.raises(ValueError, match="Incomplete"):
        op.audit(c.START)


def test_retry_slot_cannot_drift(monkeypatch, tmp_path):
    op, c = api()
    run, db, packet = configure(monkeypatch, tmp_path)
    os.environ["PHASE4_RETRY_SLOT"] = at(4)().isoformat()
    with pytest.raises(ValueError):
        run("collect", "04:39", c.START)
    assert run("collect", "04:09", c.START)["status"] == "confirmed"
    os.environ.pop("PHASE4_RETRY_SLOT")
    os.environ["PHASE4_START_DATE"] = "2026-12-18"
    with pytest.raises(ValueError):
        run("collect", "04:09", c.START)
    os.environ["PHASE4_OPERATOR"] = "typo"
    with pytest.raises(ValueError):
        run("collect", "04:09", c.START)


def watchdog_calendar(env, stages):
    """Check all configured UTC triggers independently of operator date arithmetic."""
    from src import phase4_schedule as calendar

    start, last = calendar.CLOUD_START, calendar.CLOUD_LAST
    if hasattr(calendar, "EXPANDED_START"):
        start, last = calendar.EXPANDED_START, calendar.EXPANDED_LAST
        env.setenv("PHASE4_SOURCE_PROFILE", "expanded-19")
        env.setenv("PHASE4_WARMUP_DATE", str(start - timedelta(days=3)))
    env.setenv("PHASE4_START_DATE", str(start))
    env.setenv("GITHUB_ACTIONS", "true")
    assert last == start + timedelta(days=4)

    def utc(day, at):
        return datetime.combine(day, at, ZoneInfo("America/Chicago")).astimezone(
            timezone.utc
        )

    def daily(at, delay=0):
        instants = [
            utc(start + timedelta(days=i), at) + timedelta(minutes=delay)
            for i in range(5)
        ]
        first, end = instants[0], instants[-1]
        assert all(
            t.month == first.month and t.time() == first.time() for t in instants
        )
        return f"{first.minute} {first.hour} {first.day}-{end.day} {first.month} *"

    retries = [
        (stage, at, daily(at, delay=8))
        for stage, times in stages.items()
        for at in times
    ]
    assert len(retries) == 13
    expected = {
        "retry": [cron for _, _, cron in retries],
        "seal": [daily(time(4, 50)), daily(time(4, 56))],
        "audit": [daily(time(8, 18))],
        "stop": [
            f"{t.minute} {t.hour} {t.day} {t.month} *"
            for t in (utc(last, time(hour, 15)) for hour in (21, 22, 23))
        ],
    }
    workflow = Path(".github/workflows/cloud-operator.yml").read_text(encoding="utf-8")
    schedule_block = workflow.split("  schedule:\n", 1)[1].split("\n\n", 1)[0]
    declared = []
    for line in schedule_block.splitlines():
        match = re.fullmatch(r"    - cron: '([^']+)'", line)
        assert match, line
        declared.append(match[1])
    assert sorted(declared) == sorted(c for group in expected.values() for c in group)
    for job, crons in expected.items():
        condition = re.search(rf"^  {job}:\n    if: (.+)$", workflow, re.MULTILINE)
        assert condition
        routes = re.findall(r"github\.event\.schedule == '([^']+)'", condition[1])
        assert sorted(routes) == sorted(crons)
    for i in range(5):
        for stage, at, cron in retries:
            yield stage, utc(start + timedelta(days=i), at), cron


def test_watchdog(monkeypatch, tmp_path):
    op, c = api()
    configure(monkeypatch, tmp_path)
    commands = []
    runs = []

    def gh(*args):
        commands.append(args)
        return json.dumps([dict(total_count=len(runs), workflow_runs=runs)])

    monkeypatch.setattr(op, "gh", gh)
    monkeypatch.setattr(op.subprocess, "check_output", lambda *a, **kw: b"ignored")
    with monkeypatch.context() as env:
        for stage, slot, schedule in watchdog_calendar(env, op.TIMES):
            now = slot + timedelta(minutes=8)
            env.setenv("GITHUB_EVENT_NAME", "schedule")
            env.setenv("SHADOW_SCHEDULE", schedule)
            env.setenv("OPERATOR_CREATED_AT", now.isoformat())
            result = op.operate("retry", lambda: now)
            assert result["status"] == "dispatched"
            assert result["slot"] == slot.isoformat()
            assert commands[-1][2] == stage + ".yml"
    os.environ.update(
        GITHUB_EVENT_NAME="workflow_dispatch",
        OPERATOR_CREATED_AT=at(5, 8)().isoformat(),
    )
    runs.extend(
        [
            dict(event="schedule", created_at=at(4)().isoformat()),
            dict(
                event="schedule",
                created_at=at(5)().isoformat(),
                display_title="process 0 11 * * *",
                status="completed",
                conclusion="success",
            ),
        ]
    )
    assert op.operate("retry", at(5, 8))["status"] == "covered"
    runs[-1].update(conclusion="failure")
    assert op.operate("retry", at(5, 8))["status"] == "dispatched"
    runs[-1].update(event="workflow_dispatch")
    assert op.operate("retry", at(5, 8))["status"] == "manual"
    for action, t in [
        ("retry", at(5, 15)),
        ("audit", at(7)),
        ("stop", at(21)),
        ("retry", lambda: at(4)() - timedelta(days=1)),
    ]:
        assert op.operate(action, t)["status"] == "inactive"
    monkeypatch.setattr(op, "gh", lambda *_: "[]")
    with pytest.raises(ValueError):
        op.operate("retry", at(5, 8))


def test_shutdown_and_redaction(monkeypatch, tmp_path, capsys):
    op, c = api()
    configure(monkeypatch, tmp_path)
    calls = []

    def mock(cmd, verb, name, *args, **kw):
        calls.append((cmd, verb, name))
        if verb == "set":
            assert name == "PHASE4_SHADOW_ENABLED" and args[-1] == "false"
        return os.environ[name]

    monkeypatch.setattr(op, "gh", mock)
    with pytest.raises(RuntimeError):
        op.operate("stop", at(21, last=True))
    monkeypatch.setattr(
        op,
        "gh",
        lambda *args: "false" if args[2] == "PHASE4_SHADOW_ENABLED" else mock(*args),
    )
    assert op.operate("stop", at(21, last=True))["status"] == "disabled"
    monkeypatch.setattr(op, "gh", lambda *_: "different")
    with pytest.raises(ValueError):
        op.operate("stop", at(21, last=True))
    os.environ["GITHUB_REF"] = "secret"
    monkeypatch.setattr(sys, "argv", ["cloud", "seal"])
    assert op.main() == 1
    assert json.loads(capsys.readouterr().out) == {"status": "unavailable"}


def test_no_production_or_model_secrets():
    api()
    root = Path(".github/workflows")
    text = (root / "cloud-operator.yml").read_text()
    assert "contents: write" not in text and "refs/heads/main" in text
    assert "DELIVERY_DRY_RUN: 'true'" in text
    assert "OPENAI" not in text and "TELEGRAM" not in text
    assert text.count("actions: write") == text.count("PHASE4_SHUTDOWN_TOKEN") == 1
    for stage in ("collect", "process", "recover", "deliver"):
        source = (root / (stage + ".yml")).read_text()
        assert "PHASE4_OPERATOR" in source and "inputs.retry_slot" in source


def test_audit_replays_cloud_choices_separately(monkeypatch, tmp_path):
    op, c = api()
    run, db, packet = configure(monkeypatch, tmp_path)
    os.environ["PHASE4_OPERATOR"] = "verify"
    inputs(c.START, packet["responses"])
    row = next(iter(packet["responses"].values()))
    row["assessment"]["experiment"] = 0
    db[c.key(c.START, "inbox")] = json.dumps(packet)
    op.operate("seal", at(4, 50))
    assert run("process", "05:00", c.START)["status"] == "eligible"
    run("deliver", "07:30", c.START)
    before = db.copy()
    audit = op.audit(c.START)
    assert audit.get("cloud_status") == "skipped"
    assert audit["status"] == "eligible" and not audit["same_outcome"]
    assert before == db


def test_late_supervisor_never_retargets(monkeypatch, tmp_path):
    op, c = api()
    configure(monkeypatch, tmp_path)
    sent = []

    def retry(stage, slot, now):
        sent.append(slot)
        return "dispatched"

    monkeypatch.setattr(op, "retry", retry)
    os.environ.update(
        GITHUB_EVENT_NAME="schedule",
        SHADOW_SCHEDULE="8 10 19-23 12 *",
        OPERATOR_CREATED_AT=at(4, 8)().isoformat(),
    )
    assert op.operate("retry", at(4, 9))["status"] == "dispatched"
    assert sent == [at(4)()]
    assert op.operate("retry", at(4, 38))["status"] == "inactive"
    os.environ["OPERATOR_CREATED_AT"] = at(4, 38)().isoformat()
    assert op.operate("retry", at(4, 38))["status"] == "inactive"
    os.environ["SHADOW_SCHEDULE"] = "38 10 19-23 12 *"
    assert op.operate("retry", at(4, 38))["status"] == "dispatched"
    assert sent == [at(4)(), at(4, 30)()]
