"""digest-state can catch up with main without rewriting or weakening a record."""

import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

import pytest

from src import git_digest_archive
from src.digest_archive import ledger, sent_ids
from src.git_digest_archive import DigestArchive, _commit

SOURCE = json.dumps(
    {
        "digests": [
            {
                "date": f"2026-12-{day}",
                "run_at": f"2026-12-{day}T18:01:00Z",
                "top_paper_id": f"item-{day}" if sent else "",
                "papers_fetched": 5,
                "telegram_sent": sent,
                "workflow_run_id": str(day),
                "delivery_status": status,
            }
            for day, sent, status in (
                (25, True, "delivered"),
                (24, False, "failed"),
                (23, True, "delivered"),
            )
        ],
        "note": "kept",
    },
    indent=2,
).encode()


def row(day, status="delivered", item=None):
    sent = status == "delivered"
    return {
        "date": f"2026-12-{day}",
        "local_date": f"2026-12-{day}",
        "run_at": f"2026-12-{day}T18:01:14Z",
        "top_paper_id": (item or f"item-{day}") if status != "skipped" else "",
        "papers_fetched": 9,
        "telegram_sent": sent,
        "workflow_run_id": f"9{day}",
        "delivery_status": status,
        **({"abstention_reason": "no_candidate"} if status == "skipped" else {}),
    }


class Remote:
    def __init__(self, path, raw):
        self.path = path
        path.mkdir()
        self.git("init", "--bare")
        self.main = None
        self.write_main(raw)
        self.archive = DigestArchive(path)
        self.root = self.archive.migrate(
            expected_main=self.main, expected_sha256=sha256(raw).hexdigest()
        )["commit"]

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.path), *args])

    def write_main(self, raw):
        self.main = _commit(str(self.path), self.main or "", {"data/digests.json": raw})
        self.git("update-ref", "refs/heads/main", self.main)

    def add(self, *rows, drop=0):
        data = json.loads(self.git("show", "main:data/digests.json"))
        days = {item["date"] for item in rows}
        kept = [item for item in data["digests"] if item["date"] not in days]
        data["digests"] = [*rows, *kept[: len(kept) - drop]]
        self.write_main(json.dumps(data, indent=2).encode())

    def state(self, name="digests.json"):
        return self.git("show", f"digest-state:{name}")

    def refresh(self, *, publish=True):
        preview = self.archive.refresh(expected_main=self.main)
        if not publish or preview["status"] != "preview":
            return preview
        return self.archive.refresh(
            expected_main=self.main, expected_state=preview["state"]
        )


@pytest.fixture
def remote(tmp_path):
    return Remote(tmp_path / "remote.git", SOURCE)


def test_later_days_are_added_without_touching_existing_rows(remote):
    before = ledger(remote.state())
    remote.add(row(27, "skipped"), row(26))
    head = remote.git("rev-parse", "digest-state")
    assert remote.refresh(publish=False)["status"] == "preview"
    assert remote.git("rev-parse", "digest-state") == head

    report = remote.refresh()
    assert report["added"] == ["2026-12-26", "2026-12-27"] and not report["upgraded"]
    after = ledger(remote.state())
    assert after == [row(27, "skipped"), row(26), *before]
    assert json.loads(remote.state())["note"] == "kept"
    assert json.loads(remote.state("abstentions.jsonl"))["date"] == "2026-12-27"
    # An ordinary child commit. The original root is still its parent.
    parents = remote.git("rev-list", "--parents", "-1", "digest-state").split()
    assert parents[1:] == [remote.root.encode()]
    assert remote.refresh()["status"] == "up_to_date"


def test_stronger_evidence_upgrades_and_weaker_evidence_never_downgrades(remote):
    remote.add(row(25, "skipped"), row(24))
    report = remote.refresh()
    assert report["upgraded"] == ["2026-12-24"]
    assert report["kept_existing"] == ["2026-12-25"]
    status = {x["date"]: x["delivery_status"] for x in ledger(remote.state())}
    assert status["2026-12-24"] == status["2026-12-25"] == "delivered"


def test_uncertain_row_is_added_and_only_confirmation_replaces_it(remote):
    remote.add(row(26, "ambiguous_delivery"))
    remote.refresh()
    remote.add(row(26, "skipped"))
    assert remote.refresh()["kept_existing"] == ["2026-12-26"]
    remote.add(row(26))
    assert remote.refresh()["upgraded"] == ["2026-12-26"]


def test_rows_trimmed_from_main_remain_archived(remote):
    remote.add(row(26), drop=1)
    remote.refresh()
    assert "item-23" in remote.archive.read_sent_ids()


def test_two_possible_deliveries_on_one_day_need_a_person(remote):
    remote.add(row(25, item="another-item"))
    head = remote.git("rev-parse", "digest-state")
    with pytest.raises(ValueError, match="2026-12-25"):
        remote.refresh()
    assert remote.git("rev-parse", "digest-state") == head


def test_refresh_keeps_records_written_by_the_morning_path(remote):
    from src.delivery_audit import DeliveryAuditEvent

    day = date(2026, 12, 27)
    entry = {
        **row(27, "ambiguous_delivery"),
        "canonical_event_id": "event",
    }
    event = DeliveryAuditEvent(
        day,
        "a" * 32,
        "ambiguous_delivery",
        datetime(2026, 12, 27, 13, 30, tzinfo=timezone.utc),
        "b" * 64,
        "event",
    )
    remote.archive.record_day(entry=entry, candidates=[], events=(event,))
    audit = remote.state("delivery_audit.jsonl")
    remote.add(row(26))
    remote.refresh()
    assert ledger(remote.state())[:2] == [entry, row(26)]
    assert remote.state("delivery_audit.jsonl") == audit


def test_confirming_an_uncertain_day_keeps_what_finds_its_copies(remote):
    from src.delivery_audit import DeliveryAuditEvent
    from src.event_match import archive_print
    from src.prepare_snapshot import PreparationEvidence

    at = datetime(2026, 12, 27, 13, 30, tzinfo=timezone.utc)
    text = "Resumable checkpoints\n" + "Each finished step is saved for later. " * 20
    candidate = {
        "id": "c" * 64,
        "date": "2026-12-27",
        "source": "example.org",
        "title": "event",
        "canonical_url": "https://example.org/a",
        "focus_area_match": True,
        "ranker_decision": "selected",
        "rejection_reason": "",
        "provenance": "direct",
        "event_fingerprint": archive_print(text),
    }
    remote.archive.record_day(
        entry={**row(27, "ambiguous_delivery"), "canonical_event_id": "event"},
        candidates=[candidate],
        events=(
            DeliveryAuditEvent(
                at.date(), "a" * 32, "ambiguous_delivery", at, "b" * 64, "event"
            ),
        ),
    )
    remote.add(row(27))
    assert remote.refresh()["upgraded"] == ["2026-12-27"]
    assert ledger(remote.state())[0] == {**row(27), "canonical_event_id": "event"}

    url = "https://copy.example.net/a"
    copy = PreparationEvidence("d" * 64, url, at, text, url)
    assert remote.archive.read_delivered_copies([copy], "2026-12-01") == {url}
    assert remote.refresh()["status"] == "up_to_date"


def test_moved_branches_are_refused(remote):
    preview = remote.archive.refresh(expected_main=remote.main)
    old_main = remote.main
    remote.add(row(26))
    with pytest.raises(ValueError, match="Main moved"):
        remote.archive.refresh(expected_main=old_main)
    remote.refresh()
    remote.add(row(27))
    with pytest.raises(ValueError, match="digest-state moved"):
        remote.archive.refresh(
            expected_main=remote.main, expected_state=preview["state"]
        )


def test_command_previews_then_publishes(remote, monkeypatch, capsys):
    remote.add(row(26))
    monkeypatch.setattr(git_digest_archive, "DigestArchive", lambda _: remote.archive)

    def command(*args):
        argv = ["tool", "--remote", "local", "--main", remote.main, *args]
        monkeypatch.setattr(sys, "argv", argv)
        git_digest_archive.main()
        return json.loads(capsys.readouterr().out)

    preview = command("--refresh")
    assert preview["status"] == "preview"
    assert command("--refresh", "--state", preview["state"])["status"] == "refreshed"
    with pytest.raises(SystemExit):
        command("--state", preview["state"])


def test_real_ledger_accepts_the_next_day(tmp_path):
    raw = (Path(__file__).resolve().parents[1] / "data/digests.json").read_bytes()
    remote = Remote(tmp_path / "remote.git", raw)
    assert remote.state() == raw
    before = ledger(raw)
    newest = max(item["date"] for item in before)
    following = str(date.fromisoformat(newest) + timedelta(days=1))
    new = {
        **row(26),
        "date": following,
        "local_date": following,
        "run_at": f"{following}T18:01:14Z",
        "top_paper_id": "next-item",
    }
    remote.add(new)
    assert remote.refresh()["added"] == [following]
    assert ledger(remote.state()) == [new, *before]
    files = {
        name: remote.state(name) for name in ("digests.json", "delivery_audit.jsonl")
    }
    assert sent_ids(files) == {
        "next-item",
        *(item["top_paper_id"] for item in before if item["telegram_sent"]),
    }


def test_a_refresh_that_loses_the_race_reports_it(remote, monkeypatch):
    remote.add(row(26))
    preview = remote.archive.refresh(expected_main=remote.main)
    monkeypatch.setattr(DigestArchive, "_publish", lambda *_: None)
    with pytest.raises(RuntimeError, match="moved during the refresh"):
        remote.archive.refresh(
            expected_main=remote.main, expected_state=preview["state"]
        )


def test_archive_files_are_read_from_one_commit(remote):
    files = remote.archive.read_files()
    assert files["digests.json"] == remote.state()
    remote.git("update-ref", "refs/heads/digest-state", _commit_extra(remote))
    with pytest.raises(ValueError, match="Unexpected candidate archive path"):
        remote.archive.read_files()


def _commit_extra(remote):
    changes = {"candidates_archive/notes.txt": b"x"}
    return _commit(str(remote.path), remote.root, changes)


def test_two_existing_rows_for_one_day_need_a_person():
    from src.ledger_merge import merge_rows

    twice = [row(25), {**row(25), "papers_fetched": 1}]
    with pytest.raises(ValueError, match="Several ledger rows"):
        merge_rows(twice, [{**row(25), "papers_fetched": 2}])


def test_a_result_that_drops_a_row_is_refused():
    from src import ledger_merge

    with pytest.raises(ValueError, match="would be lost"):
        ledger_merge._verify([row(25), row(24)], [row(25)], set())
