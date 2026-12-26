"""A rollback ledger stops the current sender repeating a morning delivery."""

import importlib.util
import json
import socket
from datetime import date, datetime
from pathlib import Path

import pytest
import requests

from src.delivery_audit import DeliveryAuditEvent
from tests.morning_support import World


@pytest.fixture
def world(monkeypatch, tmp_path):
    assert importlib.util.find_spec("src.rollback_ledger"), (
        "The rollback command is required"
    )
    return World(monkeypatch, tmp_path)


def command(world, capsys, *extra, ledger=None):
    from src import rollback_ledger

    code = rollback_ledger.main(
        [
            *("--repo", str(world.remote), "--state-ref", "refs/heads/digest-state"),
            *("--ledger", str(ledger or world.legacy), *extra),
        ]
    )
    return code, json.loads(capsys.readouterr().out)


def item(world):
    """The same changelog entry, as the current sender's fetcher returns it."""
    from src.constants import OPENAI_CHANGELOG_URL

    return {"url": OPENAI_CHANGELOG_URL, "identity": world.topic}


def test_current_sender_skips_a_morning_delivery_after_rollback(
    world, monkeypatch, tmp_path, capsys
):
    from src import json_exporter

    world.ready().run("deliver")
    before = world.legacy.read_bytes()
    output = tmp_path / "merged.json"
    code, report = command(world, capsys)
    assert code == 0 and report["status"] == "preview" and not output.exists()
    code, report = command(world, capsys, "--output", str(output))
    assert code == 0 and report["added"] == [str(world.day)]
    assert world.legacy.read_bytes() == before

    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(json_exporter, "DATA_DIR", str(data))
    selected = json_exporter._paper_id_for_item(item(world))
    (data / "digests.json").write_bytes(before)
    assert selected not in json_exporter.get_sent_top_paper_ids()
    (data / "digests.json").write_bytes(output.read_bytes())
    assert selected in json_exporter.get_sent_top_paper_ids()
    assert json_exporter.has_delivered_or_ambiguous_on_date(str(world.day))
    # Every earlier row survives, and a second run finds nothing to add.
    rows = json.loads(output.read_bytes())["digests"]
    assert rows[1:] == json.loads(before)["digests"]
    code, again = command(world, capsys, ledger=output)
    assert code == 0 and not again["added"]
    assert again["output_sha256"] == report["output_sha256"]


def test_command_is_offline(world, monkeypatch, capsys):
    world.ready().run("deliver")

    def forbidden(*_, **__):
        raise AssertionError("The rollback command must work offline")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(requests.Session, "request", forbidden)
    world.redis.fail = forbidden
    assert command(world, capsys)[0] == 0


def test_quiet_and_missed_days_are_not_copied(world, capsys):
    world.assessment.update(exclusion="routine-bump")
    world.at(4, 30).run("collect")
    world.at(5).run("prepare")
    world.at(7, 30).run("deliver")
    world.assessment.update(exclusion=None)
    world.at(4, 30, days=1).ready()
    assert world.at(9, 0, days=1).run("deliver")["status"] == "missed"
    code, report = command(world, capsys)
    assert code == 0 and not report["added"]
    assert report["output_sha256"] == report["ledger_sha256"]


def test_uncertain_delivery_is_copied_and_needs_a_person(world, tmp_path, capsys):
    world.ready()
    world.post.side_effect = requests.ReadTimeout("late")
    world.run("deliver")
    output = tmp_path / "merged.json"
    code, report = command(world, capsys, "--output", str(output))
    assert code == 2 and report["uncertain_days"] == [str(world.day)]
    row = json.loads(output.read_bytes())["digests"][0]
    # Uncertain evidence is never rewritten as a confirmed delivery.
    assert row["delivery_status"] == "ambiguous_delivery"
    assert row["telegram_sent"] is False


def ledger_with(world, tmp_path, **fields):
    data = json.loads(world.legacy.read_text())
    data["digests"].insert(
        0,
        {
            "date": str(world.day),
            "local_date": str(world.day),
            "run_at": f"{world.day}T18:01:00Z",
            "papers_fetched": 3,
            "workflow_run_id": "55",
            **fields,
        },
    )
    path = tmp_path / "current.json"
    path.write_text(json.dumps(data))
    return path


def test_only_stronger_evidence_replaces_an_existing_row(world, tmp_path, capsys):
    world.ready().run("deliver")
    from src.json_exporter import _paper_id_for_item

    same = _paper_id_for_item(item(world))
    weaker = ledger_with(
        world, tmp_path, telegram_sent=False, delivery_status="failed", top_paper_id=""
    )
    assert command(world, capsys, ledger=weaker)[1]["upgraded"] == [str(world.day)]
    equal = ledger_with(
        world,
        tmp_path,
        telegram_sent=True,
        delivery_status="delivered",
        top_paper_id=same,
    )
    report = command(world, capsys, ledger=equal)[1]
    assert report["already_present"] == [str(world.day)]
    assert report["output_sha256"] == report["ledger_sha256"]
    other = ledger_with(
        world,
        tmp_path,
        telegram_sent=True,
        delivery_status="delivered",
        top_paper_id="another-item",
    )
    code, report = command(world, capsys, ledger=other)
    assert code == 1 and str(world.day) in report["reason"]


def test_confirmed_row_is_never_replaced_by_an_uncertain_one(world, tmp_path, capsys):
    from src.json_exporter import _paper_id_for_item

    world.ready()
    world.post.side_effect = requests.ReadTimeout("late")
    world.run("deliver")
    path = ledger_with(
        world,
        tmp_path,
        telegram_sent=True,
        delivery_status="delivered",
        top_paper_id=_paper_id_for_item(item(world)),
    )
    code, report = command(world, capsys, ledger=path)
    assert code == 0 and report["output_sha256"] == report["ledger_sha256"]


def test_refuses_missing_state_existing_output_and_ledger_overwrite(world, capsys):
    from src import rollback_ledger

    before = world.legacy.read_bytes()
    code, report = command(world, capsys, "--output", str(world.legacy))
    assert code == 1 and report["status"] == "refused"
    assert world.legacy.read_bytes() == before
    assert (
        rollback_ledger.main(
            ["--repo", str(world.remote), "--ledger", str(world.legacy)]
        )
        == 1
    )


def test_audit_ahead_of_the_ledger_is_refused(world):
    from src import rollback_ledger
    from src.digest_archive import AUDIT

    world.ready().run("deliver")
    _, files = rollback_ledger.read_state(Path(world.remote), "refs/heads/digest-state")
    event = json.loads(files[AUDIT].splitlines()[0])
    for kind in ("delivered", "ambiguous_delivery"):
        line = json.dumps(
            DeliveryAuditEvent(
                date(2026, 12, 20),
                "f" * 32,
                kind,
                datetime.fromisoformat(event["occurred_at"]),
                event["payload_sha256"],
                event["canonical_event_id"],
            )._record()
        ).encode()
        broken = {**files, AUDIT: files[AUDIT] + line + b"\n"}
        with pytest.raises(ValueError, match="missing from digest ledger"):
            rollback_ledger.build(world.legacy.read_bytes(), broken)


def test_missing_state_is_refused_without_writing(tmp_path, capsys):
    assert importlib.util.find_spec("src.rollback_ledger"), (
        "The rollback command is required"
    )
    from src import rollback_ledger

    ledger, output = tmp_path / "digests.json", tmp_path / "merged.json"
    ledger.write_text('{"digests": []}')
    arguments = ["--repo", str(tmp_path), "--ledger", str(ledger)]
    assert rollback_ledger.main([*arguments, "--output", str(output)]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "refused"
    assert not output.exists()


@pytest.mark.parametrize("uncertain", [False, True])
def test_copied_rows_have_the_current_senders_own_form(
    world, monkeypatch, tmp_path, capsys, uncertain
):
    """The current sender must not meet a field or a time format of ours."""
    from src import json_exporter

    world.ready()
    if uncertain:
        world.post.side_effect = requests.ReadTimeout("late")
    world.run("deliver")
    output = tmp_path / "merged.json"
    command(world, capsys, "--output", str(output))
    copied = json.loads(output.read_bytes())["digests"][0]

    data = tmp_path / "data"
    data.mkdir()
    (data / "digests.json").write_text(json.dumps({"digests": []}))
    monkeypatch.setattr(json_exporter, "DATA_DIR", str(data))
    json_exporter.export_digest(
        top_paper_id=json_exporter._paper_id_for_item(item(world)),
        papers_fetched=copied["papers_fetched"],
        telegram_sent=not uncertain,
        workflow_run_id=copied["workflow_run_id"],
        delivery_status="ambiguous_delivery" if uncertain else "delivered",
    )
    own = json.loads((data / "digests.json").read_text())["digests"][0]
    assert list(copied) == list(own)
    varying = {"date", "local_date", "run_at"}
    assert {k: v for k, v in copied.items() if k not in varying} == {
        k: v for k, v in own.items() if k not in varying
    }
    assert copied["run_at"].endswith("Z")
    assert json_exporter._entry_local_date(copied) == str(world.day)
