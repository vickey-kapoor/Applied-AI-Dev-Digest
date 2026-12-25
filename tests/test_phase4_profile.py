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
        if now.time() == time(4, 30) and now.date() >= cloud.START:
            return sample(*args)
        return SourcePage((), None)

    adapters = {name: lambda *_: SourcePage((), None) for name in names}
    adapters["HF Papers"] = listing
    monkeypatch.setattr(expanded_registry, "expanded_adapters", lambda: adapters)
    return run, db, names


def test_expanded_rehearsal(monkeypatch, tmp_path):
    run, db, names = configure(monkeypatch, tmp_path)
    first = date(2026, 12, 29)
    assert cloud.START == first + timedelta(days=3)
    assert cloud.LAST == first + timedelta(days=7)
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
            if day < cloud.START:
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
            if day == cloud.START:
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
            if day == cloud.START:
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
    assert run("collect", "00:00", cloud.LAST + timedelta(days=1)) == {
        "status": "inactive"
    }
    assert db == before


def test_profile_required_before_storage_and_stop(monkeypatch, tmp_path):
    from src.fetchers import expanded_registry

    run, db, _ = configure(monkeypatch, tmp_path)
    before = db.copy()
    with monkeypatch.context() as m:
        m.setattr(expanded_registry, "expanded_adapters", lambda: {})
        with pytest.raises(ValueError, match="roster"):
            run("collect", "04:30", cloud.START)
    for key, value in [
        ("PHASE4_SOURCE_PROFILE", ""),
        ("PHASE4_SOURCE_PROFILE", "unknown"),
        ("PHASE4_WARMUP_DATE", ""),
        ("PHASE4_OPERATOR", "verify"),
    ]:
        with monkeypatch.context() as m:
            m.setenv(key, value)
            with pytest.raises(ValueError, match="profile"):
                run("collect", "04:30", cloud.START)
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
            instant(cloud.LAST, time(23, 59)),
            instant(cloud.LAST + timedelta(days=1), time()),
        ]
    )
    assert operator.operate("stop", lambda: next(moments)) == {"status": "inactive"}
    assert not calls
    assert operator.operate("stop", lambda: instant(cloud.LAST, time(21, 15))) == {
        "status": "disabled"
    }
    assert calls == [("PHASE4_SHADOW_ENABLED", "false")]
    monkeypatch.setattr(operator, "gh", lambda *_: pytest.fail("late settings access"))
    assert operator.operate(
        "stop", lambda: instant(cloud.LAST + timedelta(days=1), time())
    ) == {"status": "inactive"}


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
