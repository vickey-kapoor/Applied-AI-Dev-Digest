"""Exercise the real shadow entry points with no external services."""

import hashlib
import importlib.util
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sys

import pytest

from src import (
    collection_runner,
    collect_digest,
    source_collection,
    kv_client,
    preparation_state,
)
from src.shadow_rehearsal import _MemoryRedis
from src.shadow_delivery_cli import _ShadowReader
from src.shadow_redis_readiness import SHADOW_IDENTITY_KEY

START = date(2026, 3, 6)
WRITER = "SHADOW_KV_REST_API_TOKEN"
READER = "SHADOW_KV_REST_READ_ONLY_TOKEN"
TEXT = "The runtime stores tool identifiers before replay and skips completed calls."
URL = "https://example.org/replay"
DRAFT = {
    "what_changed": "The runtime now supports resuming tool calls.",
    "how_it_works": "It stores tool identifiers and skips completed calls during replay.",
    "architecture_mechanism": "The runtime reads the saved tool identifiers on restart.",
    "why_it_matters": "Resuming can avoid repeated work.",
    "limitations": "Not stated.",
    "practical_experiment": "Compare duplicate calls after a restart with and without saved identifiers.",
}
ROW = dict(
    index=0,
    domain="agent-harnesses",
    exclusion=None,
    support=TEXT,
    primary_evidence=True,
    substantive=True,
    experiment=2,
    evidence=2,
    project_fit=True,
)


def api():
    assert importlib.util.find_spec("src.phase4")
    from src import phase4

    return phase4


def reviewed(name, data):
    raw = json.dumps(data)
    os.environ[name] = raw
    os.environ[name + "_SHA256"] = hashlib.sha256(raw.encode()).hexdigest()


def setup_run(monkeypatch):
    app = api()
    from src import phase4_prepare

    env = dict(
        GITHUB_REF="refs/heads/main",
        GITHUB_EVENT_NAME="workflow_dispatch",
        DELIVERY_DRY_RUN="true",
        PHASE4_SHADOW_ENABLED="true",
        PHASE4_START_DATE=str(START),
        SHADOW_KV_REST_API_URL="https://test.upstash.io",
        SHADOW_REDIS_EXPECTED_IDENTITY="marker",
    )
    monkeypatch.setattr(os, "environ", env)
    monkeypatch.setattr(app, "ENV", env)
    db = _MemoryRedis()
    db.values[SHADOW_IDENTITY_KEY] = "marker"
    monkeypatch.setattr(kv_client, "_kv_request", db.request)
    monkeypatch.setattr(_ShadowReader, "_raw", lambda self, key: db.values.get(key))
    monkeypatch.setattr(
        source_collection,
        "fetch_article_with_provenance",
        lambda *a, **kw: (TEXT, "direct"),
    )

    def adapters():
        return {
            "blog": lambda *_: source_collection.SourcePage(
                (source_collection.SourceItem(URL, collection_runner._now(), "event"),),
                "cursor",
            )
        }

    for module in (phase4_prepare, collect_digest):
        monkeypatch.setattr(module, "curated_blog_adapters", adapters)

    def run(stage, at="04:30", day=START):
        now = (
            datetime.fromisoformat(f"{day}T{at}")
            .replace(tzinfo=app.CT)
            .astimezone(timezone.utc)
        )
        monkeypatch.setattr(collection_runner, "_now", lambda: now)
        env.pop(READER if stage != "deliver" else WRITER, None)
        env[WRITER if stage != "deliver" else READER] = "secret"
        return app._run(stage, now, lambda: now)

    return run, db.values


def inputs(day, ids, delivery="pending", history=()):
    reviewed(
        "PHASE4_HISTORY",
        dict(
            namespace=api().NS,
            day=str(day),
            delivery=delivery,
            delivered_identities=history,
        ),
    )
    reviewed("PHASE4_RESPONSES", {r: dict(assessment=ROW, draft=DRAFT) for r in ids})


def test_five_days_across_dst(monkeypatch):
    run, db = setup_run(monkeypatch)
    ids = []
    for i in range(5):
        day = START + timedelta(days=i)
        result = run("collect", day=day)
        assert result["status"] == "confirmed"
        ids += result["revisions"]
        assert run("collect", day=day) == result
        inputs(day, ids, history=["event"] if i == 3 else [])
        if i != 2:
            first = run("process", "05:00", day)
            assert first["status"] == ("skipped" if i == 3 else "eligible")
            assert run("process", "05:45", day)["snapshot_id"] == first["snapshot_id"]
        recovery = run("recover", "06:30", day)
        assert recovery["preparation"] == ("completed" if i == 2 else "existing")
        before = db.copy()
        for stage, at in [
            ("recover", "07:05"),
            ("deliver", "07:30"),
            ("deliver", "07:45"),
        ]:
            report = run(stage, at, day)
            assert report["status"] == ("skipped" if i == 3 else "eligible")
            assert report.get("payload_sha256") == recovery.get("payload_sha256")
            assert db == before
    assert run("collect", day=START + timedelta(days=5)) == {"status": "inactive"}


def test_retry_cap_and_terminal(monkeypatch):
    run, db = setup_run(monkeypatch)
    ids = run("collect")["revisions"]
    inputs(START, [])
    assert run("process", "05:00")["status"] == "failed"
    assert run("recover", "06:30")["status"] == "retry_failed"
    inputs(START, ids)
    assert run("recover", "07:05")["status"] == "not_acquired"
    before = db.copy()
    for delivery in ("ambiguous_delivery", "delivered", "skipped", "missed"):
        inputs(START, ids, delivery)
        for stage, at in [
            ("process", "05:45"),
            ("recover", "07:05"),
            ("deliver", "07:30"),
        ]:
            assert run(stage, at)["status"] == "held"
            assert before == db


def test_corruption(monkeypatch):
    run, db = setup_run(monkeypatch)
    inputs(START, run("collect")["revisions"])
    assert run("process", "05:00")["status"] == "eligible"
    key = preparation_state._key(api().NS, START)
    good = db[key]
    for edit in (
        lambda a: a["brief"].pop("limitations"),
        lambda a: a["grounding_report"].update(deterministic_checks_passed=1),
        lambda a: a["decisions"].update(other="selected"),
        lambda a: a["brief"].update(limitations="Unclear."),
        lambda a: a.update(policy_version="old"),
    ):
        record = json.loads(good)
        edit(record["editorial"])
        db[key] = json.dumps(record)
        for stage, at in (("deliver", "07:30"), ("recover", "06:30")):
            with pytest.raises(ValueError):
                run(stage, at)
            assert db[key] == json.dumps(record)
    db[key] = good
    from src import delivery_intent

    db[delivery_intent._key(api().NS, START)] = "unknown"
    assert run("deliver", "07:30")["status"] == "held"


def test_workflow_slots():
    api()
    from src.phase4_schedule import TIMES, instant, resolve, cron

    for stage, times in TIMES.items():
        path = Path(".github/workflows") / (stage + ".yml")
        assert path.is_file()
        text = path.read_text()
        assert "DELIVERY_DRY_RUN: 'true'" in text and "refs/heads/main" in text
        assert (READER in text) == (stage == "deliver") and (WRITER in text) == (
            stage != "deliver"
        )
        assert not any(k in text for k in ("OPENAI", "TELEGRAM", "contents: write"))
        for day in (START, date(2026, 3, 8), date(2026, 11, 1)):
            for t in times:
                slot = instant(day, t)
                expression = cron(stage, slot)
                assert f"cron: '{expression}'" in text
                assert resolve(stage, slot, slot, day, expression) == slot
                assert resolve(stage, slot, slot, day, "other") is None
                with pytest.raises(ValueError):
                    resolve(stage, slot, slot + timedelta(hours=3), day, expression)
    for created in (slot.replace(tzinfo=None), instant(day, TIMES["collect"][0])):
        with pytest.raises(ValueError):
            resolve("deliver", created, slot, day, None)


def test_guards(monkeypatch, capsys):
    run, db = setup_run(monkeypatch)
    inputs(START, [])
    for key, value in [
        ("GITHUB_REF", "refs/heads/dev"),
        ("DELIVERY_DRY_RUN", "false"),
        ("SHADOW_REDIS_EXPECTED_IDENTITY", "wrong"),
        ("KV_REST_API_URL", "other"),
        ("PHASE4_HISTORY_SHA256", "tamper"),
        ("SHADOW_KV_REST_API_URL", "http://bad"),
    ]:
        with monkeypatch.context() as m:
            m.setenv(key, value)
            with pytest.raises(ValueError):
                run("process", "05:00")
    reviewed("PHASE4_RESPONSES", [])
    with pytest.raises(ValueError):
        run("process", "05:00")
    assert len(db) == 1
    monkeypatch.setattr(sys, "argv", ["app", "collect", "secret"])
    assert api().main() == 1
    assert json.loads(capsys.readouterr().out) == {
        "status": "unavailable",
        "error": "validation_failed",
    }


def test_main_reports_redacted_failure_category_and_success_control(monkeypatch, capsys):
    app = api()
    monkeypatch.setattr(sys, "argv", ["app", "process", "2026-03-06T10:00:00+00:00"])

    def missing_snapshot(*_):
        raise ValueError("Missing frozen snapshot")

    monkeypatch.setattr(app, "_run", missing_snapshot)

    assert app.main() == 1
    failed = json.loads(capsys.readouterr().out)
    assert failed == {"status": "unavailable", "error": "snapshot_missing"}
    assert "Missing frozen snapshot" not in json.dumps(failed)

    class UnprintableError(RuntimeError):
        def __str__(self):
            raise AssertionError("__str__ must not be called")

    def unexpected_error(*_):
        raise UnprintableError("secret-value-must-not-appear")

    monkeypatch.setattr(app, "_run", unexpected_error)
    assert app.main() == 1
    unexpected = capsys.readouterr().out
    assert json.loads(unexpected) == {
        "status": "unavailable",
        "error": "unexpected_error",
    }
    assert "secret-value-must-not-appear" not in unexpected

    def unrelated_os_error(*_):
        raise OSError("sensitive filesystem detail")

    monkeypatch.setattr(app, "_run", unrelated_os_error)
    assert app.main() == 1
    os_failure = capsys.readouterr().out
    assert json.loads(os_failure) == {
        "status": "unavailable",
        "error": "unexpected_error",
    }
    assert "sensitive filesystem detail" not in os_failure

    monkeypatch.setattr(app, "_run", lambda *_: {"status": "inactive"})
    assert app.main() == 0
    assert json.loads(capsys.readouterr().out) == {"status": "inactive"}


def test_main_redacts_reviewed_history_scope_failure(monkeypatch, capsys):
    app = api()
    run, _ = setup_run(monkeypatch)
    run("collect", "04:30", START)
    inputs(START - timedelta(days=1), [])
    created = datetime(2026, 3, 6, 11, tzinfo=timezone.utc)
    real_run = app._run

    def run_with_fixed_clock(stage, created_at, _clock):
        return real_run(stage, created_at, lambda: created)

    monkeypatch.setattr(app, "_run", run_with_fixed_clock)
    monkeypatch.setattr(sys, "argv", ["app", "process", created.isoformat()])
    assert app.main() == 1
    report = json.loads(capsys.readouterr().out)
    assert report == {
        "status": "unavailable",
        "error": "reviewed_history_scope_mismatch",
    }
    assert "Shadow history scope mismatch" not in json.dumps(report)


@pytest.mark.parametrize("quiet", [False, True])
@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_observe_requires_replayable_pool(monkeypatch, quiet, damage):
    run, db = setup_run(monkeypatch)
    from src import collection_store, phase4_prepare

    def adapters():
        return {
            "blog": lambda *_: source_collection.SourcePage(
                tuple(
                    source_collection.SourceItem(
                        URL + str(i), collection_runner._now(), str(i)
                    )
                    for i in range(2)
                ),
                "cursor",
            )
        }

    for module in (collect_digest, phase4_prepare):
        monkeypatch.setattr(module, "curated_blog_adapters", adapters)
    ids = run("collect")["revisions"]
    inputs(START, ids, history=["0", "1"] if quiet else [])
    result = run("process", "05:00")
    assert result["status"] == ("skipped" if quiet else "eligible")
    assert run("deliver", "07:30")["status"] == result["status"]
    other = next(r for r in ids if r != result.get("revision"))
    key = collection_store._revision_key(api().NS, other)
    if damage == "missing":
        del db[key]
    else:
        db[key] = "{}"
    before = db.copy()
    with pytest.raises(ValueError, match="Collection revision"):
        run("deliver", "07:45")
    assert db == before


@pytest.mark.parametrize(
    "moment", ["2026-03-08T10:00:00+00:00", "2026-11-01T09:00:00+00:00"]
)
def test_inactive_collection_after_offset_change(moment):
    api()
    from src.phase4_schedule import cron, resolve

    created = datetime.fromisoformat(moment)
    day = created.date()

    def scheduled(slot, now):
        return resolve("collect", slot, now, day, cron("collect", slot))

    previous = created - timedelta(hours=4)
    assert scheduled(previous, previous) == previous
    with pytest.raises(ValueError, match="Stale"):
        scheduled(previous, created)
    try:
        result = scheduled(created, created)
    except ValueError as exc:
        pytest.fail(f"Inactive cron reported an error: {exc}")
    assert result is None
