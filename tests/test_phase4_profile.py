"""January rehearsal with real stage entry points and synthetic evidence."""

import json
import os
from datetime import date, time, timedelta
from pathlib import Path

import pytest

from src import cloud_inputs as cloud, cloud_operator as operator
from src import collect_digest, collection_runner, shadow_live_review
from src.phase4_schedule import CT, TIMES, instant
from src.source_collection import SourcePage
from tests.test_phase4 import DRAFT, ROW, setup_run


START = date(2027, 1, 1)
LAST = date(2027, 1, 5)


def configure(monkeypatch, tmp_path):
    from src.fetchers import expanded_registry

    run, db = setup_run(monkeypatch)
    os.environ.update(
        GITHUB_ACTIONS="true",
        GITHUB_REPOSITORY=operator.REPO,
        PHASE4_OPERATOR="cloud",
        PHASE4_SOURCE_PROFILE="expanded-19",
        PHASE4_START_DATE="2027-01-01",
        PHASE4_WARMUP_DATE="2026-12-29",
    )
    monkeypatch.setattr(cloud, "LEDGER", tmp_path / "synthetic-ledger.json")
    names = sorted(expanded_registry.expanded_adapters())
    assert len(names) == 19
    sample = collect_digest.curated_blog_adapters()["blog"]

    def listing(*args):
        now = collection_runner._now().astimezone(CT)
        if now.time() == time(4, 30) and now.date() >= START:
            return sample(*args)
        return SourcePage((), None)

    adapters = {name: lambda *_: SourcePage((), None) for name in names}
    adapters["HF Papers"] = listing
    monkeypatch.setattr(expanded_registry, "expanded_adapters", lambda: adapters)
    return run, db, names


def test_expanded_rehearsal(monkeypatch, tmp_path):
    run, db, names = configure(monkeypatch, tmp_path)
    first = date(2026, 12, 29)
    assert START == first + timedelta(days=3)
    assert LAST == first + timedelta(days=7)
    total = 0
    for offset in range(8):
        day = first + timedelta(days=offset)

        def at(h, m):
            return lambda: instant(day, time(h, m))

        for slot in sorted(TIMES["collect"]):
            report = run("collect", slot.strftime("%H:%M"), day)
            assert report["status"] == "confirmed"
            assert sorted(report["sources"]) == names
            total += 1
            if slot != time(4, 30):
                continue
            if day < START:
                assert run("process", "05:00", day) == {"status": "inactive"}
                assert operator.operate("seal", at(4, 50)) == {"status": "inactive"}
                continue
            cloud.LEDGER.write_text(
                json.dumps(
                    {
                        "digests": [
                            {
                                "date": str(day - timedelta(days=1)),
                                "telegram_sent": True,
                                "top_paper_id": "mock",
                            }
                        ]
                    }
                )
            )
            cutoff = at(5, 0)()
            pool, coverage = shadow_live_review._collect_pool(cutoff)
            assert coverage == dict.fromkeys(names, "confirmed")
            rows = {item.revision: dict(assessment=ROW, draft=DRAFT) for item in pool}
            assert rows
            packet = dict(
                namespace=cloud.NS, day=str(day), delivery="pending", responses=rows
            )
            if day == START:
                from src.delivery_intent import _key as intent

                db[cloud.key(day, "inbox")] = json.dumps(dict(packet, responses={}))
                with pytest.raises(ValueError, match="still open"):
                    operator.operate("seal", at(4, 49))
                db[intent(cloud.NS, day)] = "pending"
                with pytest.raises(ValueError, match="Unresolved"):
                    operator.operate("seal", at(4, 50))
                del db[intent(cloud.NS, day)]
                with pytest.raises(ValueError, match="does not match"):
                    operator.operate("seal", at(4, 50))
                assert cloud.key(day, "sealed") not in db
                key = collection_runner._key(
                    cloud.NS, collect_digest.collection_run_id(at(4, 30)())
                )
                raw = db.pop(key)
                with pytest.raises(ValueError, match="Missing manifest"):
                    operator.operate("seal", at(4, 50))
                broken = json.loads(raw)
                broken["observations"][names[0]]["observed_at"] = cutoff.isoformat()
                db[key] = json.dumps(broken)
                with pytest.raises(ValueError, match="observation time"):
                    operator.operate("seal", at(4, 50))
                broken = json.loads(raw)
                broken["run"]["sources"].pop()
                db[key] = json.dumps(broken)
                with pytest.raises(ValueError, match="roster"):
                    operator.operate("seal", at(4, 50))
                broken = json.loads(raw)
                broken["observations"][names[0]]["status"] = "fetch_failed"
                db[key] = json.dumps(broken)
                with pytest.raises(ValueError, match="final sweep"):
                    operator.operate("seal", at(4, 50))
                db[key] = raw
            db[cloud.key(day, "inbox")] = json.dumps(packet)
            assert operator.operate("seal", at(4, 50))["revisions"] == len(rows)
            assert operator.operate("seal", at(4, 56))["status"] == "sealed"
            if day == START:
                sealed_key = cloud.key(day, "sealed")
                raw = db[sealed_key]
                broken = json.loads(raw)
                broken["sources"].pop()
                db[sealed_key] = json.dumps(broken)
                with pytest.raises(ValueError, match="roster changed"):
                    run("process", "05:00", day)
                db[sealed_key] = raw
            outputs = [
                run(stage, moment, day)
                for stage, moment in (
                    ("process", "05:00"),
                    ("process", "05:45"),
                    ("recover", "06:30"),
                    ("recover", "07:05"),
                    ("deliver", "07:30"),
                    ("deliver", "07:45"),
                )
            ]
            before = db.copy()
            audit = operator.operate("audit", at(8, 18))
            assert before == db
            assert audit["coverage"] == dict.fromkeys(names, "confirmed")
            assert audit["same_outcome"] and audit["complete_coverage"]
            assert all(
                o["snapshot_id"] == audit["snapshot_id"]
                and o["payload_sha256"] == audit["cloud_payload_sha256"]
                for o in outputs
            )
    assert total == 56
    before = db.copy()
    assert run("collect", "00:00", LAST + timedelta(days=1)) == {"status": "inactive"}
    assert db == before


def test_profile_required_before_storage_and_stop(monkeypatch, tmp_path):
    from src.fetchers import expanded_registry

    run, db, _ = configure(monkeypatch, tmp_path)
    before = db.copy()
    with monkeypatch.context() as m:
        m.setattr(expanded_registry, "expanded_adapters", lambda: {})
        with pytest.raises(ValueError, match="roster"):
            run("collect", "04:30", START)
    for key, value in [
        ("PHASE4_SOURCE_PROFILE", ""),
        ("PHASE4_SOURCE_PROFILE", "unknown"),
        ("PHASE4_WARMUP_DATE", ""),
        ("PHASE4_OPERATOR", "verify"),
    ]:
        with monkeypatch.context() as m:
            m.setenv(key, value)
            with pytest.raises(ValueError, match="profile"):
                run("collect", "04:30", START)
    assert db == before
    calls = []

    def gh(cmd, verb, variable_name, *args):
        if verb == "set":
            calls.append((variable_name, args[-1]))
            return ""
        if variable_name == "PHASE4_SHADOW_ENABLED":
            return "false"
        return os.environ[variable_name]

    monkeypatch.setattr(operator, "gh", gh)
    moments = iter(
        [
            instant(LAST, time(23, 59)),
            instant(LAST + timedelta(days=1), time()),
        ]
    )
    assert operator.operate("stop", lambda: next(moments)) == {"status": "inactive"}
    assert not calls
    assert operator.operate("stop", lambda: instant(LAST, time(21, 15))) == {
        "status": "disabled"
    }
    assert calls == [("PHASE4_SHADOW_ENABLED", "false")]
    monkeypatch.setattr(operator, "gh", lambda *_: pytest.fail("late settings access"))
    assert operator.operate(
        "stop", lambda: instant(LAST + timedelta(days=1), time())
    ) == {"status": "inactive"}


def test_january_watchdog_and_retired_dispatches(monkeypatch, tmp_path):
    configure(monkeypatch, tmp_path)
    text = Path(".github/workflows/cloud-operator.yml").read_text()
    schedules = text.split("  schedule:", 1)[1].split("permissions:", 1)[0]
    assert " 12 *" not in schedules
    sent = []

    runs = []
    missing = 0

    def github(command, **kwargs):
        assert command[0] == "gh"
        if command[1] == "api":
            assert command[2:4] == ["--paginate", "--slurp"]
            assert (
                f"/{stage}.yml/runs?branch=main&created={original.date()}" in command[4]
            )
            return json.dumps(
                [dict(total_count=len(runs) + missing, workflow_runs=runs)]
            ).encode()
        assert command[1:3] == ["workflow", "run"]
        assert command[4:9] == ["--repo", operator.REPO, "--ref", "main", "-f"]
        sent.append((command[3], command[-1]))
        return b""

    monkeypatch.setattr(operator.subprocess, "check_output", github)
    for day in (START, LAST):
        for stage, slots in TIMES.items():
            for slot in slots:
                original = instant(day, slot)
                trigger = original + timedelta(minutes=8)
                dates = "2-6" if trigger.date() != day else "1-5"
                schedule = f"{trigger.minute} {trigger.hour} {dates} 1 *"
                assert f"cron: '{schedule}'" in schedules
                assert f"github.event.schedule == '{schedule}'" in text
                os.environ.update(
                    GITHUB_EVENT_NAME="schedule",
                    SHADOW_SCHEDULE=schedule,
                    OPERATOR_CREATED_AT=trigger.isoformat(),
                )
                assert (
                    operator.operate("retry", lambda: trigger)["status"] == "dispatched"
                )
                expected = (f"{stage}.yml", f"retry_slot={original.isoformat()}")
                assert sent.pop() == expected
                current = dict(
                    event="schedule",
                    created_at=original.isoformat(),
                    display_title=f"{stage} {operator.cron(stage, original)}",
                    status="completed",
                    conclusion="success",
                )
                runs[:] = [
                    dict(
                        current, created_at=(original - timedelta(hours=1)).isoformat()
                    ),
                    current,
                ]
                assert operator.operate("retry", lambda: trigger)["status"] == "covered"
                current["conclusion"] = "failure"
                assert (
                    operator.operate("retry", lambda: trigger)["status"] == "dispatched"
                )
                assert sent.pop() == expected
                current["event"] = "workflow_dispatch"
                assert operator.operate("retry", lambda: trigger)["status"] == "manual"
                runs.clear()
                missing = 1
                with pytest.raises(ValueError, match="Incomplete run history"):
                    operator.operate("retry", lambda: trigger)
                missing = 0
                os.environ["SHADOW_SCHEDULE"] = (
                    f"{trigger.minute} {trigger.hour} 19-23 12 *"
                )
                assert operator.operate("retry", lambda: trigger) == {
                    "status": "inactive"
                }
                assert not sent
    os.environ.update(PHASE4_START_DATE="2026-12-19", PHASE4_SOURCE_PROFILE="")
    with pytest.raises(ValueError, match="profile"):
        operator.operate("retry", lambda: instant(date(2026, 12, 19), time(4, 8)))
    monkeypatch.delenv("GITHUB_ACTIONS")
    with pytest.raises(ValueError, match="Offline replay"):
        operator.gh("version")


def test_expanded_workflows_require_explicit_opt_in():
    root = Path(".github/workflows")
    for stage in (*TIMES, "cloud-operator"):
        text = (root / f"{stage}.yml").read_text()
        guards = [line for line in text.splitlines() if line.startswith("    if:")]
        assert len(guards) == (4 if stage == "cloud-operator" else 1)
        for guard in guards:
            for clause in (
                "vars.PHASE4_SOURCE_PROFILE == 'expanded-19'",
                "vars.PHASE4_START_DATE == '2027-01-01'",
                "vars.PHASE4_WARMUP_DATE == '2026-12-29'",
                "vars.PHASE4_OPERATOR == 'cloud'",
                "github.ref == 'refs/heads/main'",
            ):
                assert clause in guard
    assert "false && github.ref" in (root / "shadow-live-review.yml").read_text()


def test_only_explicit_prospective_warmup(monkeypatch):
    from src.phase4_schedule import EXPANDED_START, instant, resolve

    begin = EXPANDED_START - timedelta(days=3)
    monkeypatch.setenv("PHASE4_OPERATOR", "verify")
    monkeypatch.delenv("PHASE4_WARMUP_DATE", raising=False)
    first = instant(begin, time())
    assert resolve("collect", first, first, EXPANDED_START, None) is None
    monkeypatch.setenv("PHASE4_WARMUP_DATE", str(begin))
    for i in range(3):
        slot = instant(begin + timedelta(days=i), time(4, 30))
        assert resolve("collect", slot, slot, EXPANDED_START, None) == slot
        for stage in ("process", "recover", "deliver"):
            assert resolve(stage, slot, slot, EXPANDED_START, None) is None
    stale = first + timedelta(minutes=15)
    assert resolve("collect", first, stale, EXPANDED_START, None) is None
    for day in (begin - timedelta(days=1), EXPANDED_START + timedelta(days=5)):
        slot = instant(day, time())
        assert resolve("collect", slot, slot, EXPANDED_START, None) is None


def test_release_access_is_limited_to_read_only_collection():
    workflows = Path(".github/workflows")
    text = (workflows / "collect.yml").read_text()
    assert "permissions:\n  contents: read\n  actions: read\n" in text
    assert "write" not in text
    step = text.split("      - name: Run isolated collect\n", 1)[1].split(
        "      - name:", 1
    )[0]
    binding = "SHADOW_GITHUB_RELEASES_TOKEN: ${{ github.token }}"
    assert binding in step
    assert text.count("SHADOW_GITHUB_RELEASES_TOKEN") == 1
    for stage in ("process", "recover", "deliver", "cloud-operator"):
        assert (
            "SHADOW_GITHUB_RELEASES_TOKEN"
            not in (workflows / f"{stage}.yml").read_text()
        )
