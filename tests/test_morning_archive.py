"""Archive settlement against a temporary Git remote and in-memory Redis."""

import importlib
import importlib.util
import json
import subprocess
from datetime import datetime, timedelta, timezone
from hashlib import sha256

import pytest

from src import digest_claim, kv_client
from src.collection_store import Candidate, save_collection
from src.daily_snapshot import freeze_snapshot
from src.delivery_audit import DeliveryAuditEvent
from src.delivery_intent import (
    DeliveryIntent,
    begin_delivery_intent,
    read_delivery_intent,
)
from src.git_digest_archive import DigestArchive, _commit
from src.json_exporter import _paper_id_for_item
from src.pending_archive import enqueue_archive_event, pending_archive_events
from src.preparation_state import acquire_preparation, publish_ready, record_skip
from src.prepared_brief import DRAFT_FIELDS, prepare_brief
from tests.memory_redis import writes
from tests.morning_redis import LifetimeRedis

NS = "digest-production-v1"
NOW = datetime(2026, 12, 15, 13, 30, tzinfo=timezone.utc)
DAY = NOW.date()
URL = "https://example.org/paper"
OLD_URL = "https://example.org/already-sent"
STORY = "Resumable checkpoints\n" + "Each finished step is saved for later. " * 20
LEDGER = json.dumps(
    {
        "digests": [
            {
                "date": "2026-12-01",
                "run_at": "2026-12-01T18:00:00+00:00",
                "telegram_sent": True,
                "delivery_status": "delivered",
                "top_paper_id": _paper_id_for_item({"url": OLD_URL}),
            }
        ]
    }
).encode()


@pytest.fixture
def setup(monkeypatch, tmp_path):
    # A revision without the module must fail each test in its own body.
    found = importlib.util.find_spec("src.morning_archive")
    morning_archive = importlib.import_module("src.morning_archive") if found else None
    redis = LifetimeRedis()
    monkeypatch.setattr(kv_client, "_kv_request", redis.request)
    monkeypatch.setattr(digest_claim, "kv_configured", lambda: True)
    monkeypatch.setattr("src.utils.retry.time.sleep", lambda _: None)
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare")
    main = _commit(str(remote), "", {"data/digests.json": LEDGER})
    git(remote, "update-ref", "refs/heads/main", main)
    archive = DigestArchive(remote)
    archive.migrate(expected_main=main, expected_sha256=sha256(LEDGER).hexdigest())
    legacy = tmp_path / "digests.json"
    legacy.write_bytes(LEDGER)
    return morning_archive, redis, archive, remote, legacy


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args]).decode()


def archived(remote, name):
    return git(remote, "show", f"digest-state:{name}")


def unavailable(*_, **__):
    raise OSError("Archive unavailable")


def prepare(day_start=NOW, *, ready=True, items=(("event", URL),), text="Resumable"):
    at = day_start - timedelta(hours=2)
    revisions = save_collection(
        NS,
        str(at),
        None,
        at,
        None,
        [Candidate(key, url, at, "direct", text) for key, url in items],
    )
    freeze_snapshot(NS, at, dict.fromkeys(revisions, at), {"s": "confirmed"}, "v2")
    lease = acquire_preparation(NS, at.date(), at, timedelta(minutes=15))
    if not ready:
        editorial = {
            "policy_version": "v2",
            "decisions": dict.fromkeys(revisions, "routine-bump"),
        }
        assert record_skip(
            lease, at, reason="no_verified_candidate", editorial=editorial
        )
        return None
    draft = {**dict.fromkeys(DRAFT_FIELDS, "Resumable"), "primary_source": items[0][1]}
    brief = prepare_brief(
        draft,
        verified_primary_source=items[0][1],
        evidence_revision=revisions[0],
        evidence_text=text,
    )
    from src.editorial_scope import BRIEF_NAMES

    assert publish_ready(
        lease,
        at,
        verified_payload=brief.payload,
        evidence_revision=revisions[0],
        verifier_version="checks",
        editorial={
            "policy_version": "v2",
            "decisions": {revisions[0]: "selected"},
            "focus_area": "reliability",
            "brief": {name: draft[key] for key, name in BRIEF_NAMES.items()},
            "grounding_report": {"deterministic_checks_passed": True},
        },
    )
    return brief


def attempt(brief, *events, now=NOW):
    intent = DeliveryIntent(now.date(), "a" * 32, brief.payload_sha256, "event")
    begin_delivery_intent(NS, intent, now=now)
    for kind in events:
        enqueue_archive_event(
            NS,
            DeliveryAuditEvent(
                intent.day, intent.attempt_id, kind, now, brief.payload_sha256, "event"
            ),
        )
    return intent


def settle(module, archive, *, day=DAY, later=timedelta(0)):
    now = NOW + later
    return module.settle_day(
        NS, day, archive, today=now.date(), now=now, run_id="1"
    ).value


def forget_expired(redis):
    """Drop every record with a lifetime, as a long outage does."""
    for key in list(redis.values):
        if key in redis.expiring:
            del redis.values[key]


def test_delivered_day_is_published_once_and_clears_pending_work(setup):
    module, _, archive, remote, _ = setup
    intent = attempt(prepare(), "claimed", "delivered")
    assert settle(module, archive) == "settled"
    assert not pending_archive_events(NS, DAY)
    persisted, proof = read_delivery_intent(NS, DAY)
    assert persisted == intent and proof.outcome.value == "delivered"
    row = json.loads(archived(remote, "digests.json"))["digests"][0]
    assert row["canonical_event_id"] == "event" and row["telegram_sent"] is True
    assert row["top_paper_id"] == _paper_id_for_item({"url": URL})
    assert len(archived(remote, "delivery_audit.jsonl").splitlines()) == 2
    detail = json.loads(archived(remote, "digest_history.jsonl"))
    assert detail["brief"]["primary_source"] == URL
    assert "verifier checks" in detail["provenance"]
    head = git(remote, "rev-parse", "digest-state")
    assert settle(module, archive) == "settled"
    assert git(remote, "rev-parse", "digest-state") == head
    assert git(remote, "show", "main:data/digests.json").encode() == LEDGER


def test_quiet_day_is_published_without_delivery_records(setup):
    module, _, archive, remote, _ = setup
    prepare(ready=False)
    assert settle(module, archive) == "settled"
    assert settle(module, archive) == "settled"
    (row,) = archived(remote, "abstentions.jsonl").splitlines()
    assert json.loads(row)["abstention_reason"] == "no_verified_candidate"
    assert not archived(remote, "delivery_audit.jsonl")


def test_unprepared_or_unsent_day_has_nothing_to_publish(setup):
    module, _, archive, remote, _ = setup
    head = git(remote, "rev-parse", "digest-state")
    assert settle(module, archive) == "nothing"
    prepare()
    assert settle(module, archive) == "nothing"
    assert git(remote, "rev-parse", "digest-state") == head


def test_open_attempt_waits_today_and_stays_uncertain_tomorrow(setup):
    module, _, archive, remote, _ = setup
    attempt(prepare(), "claimed")
    head = git(remote, "rev-parse", "digest-state")
    assert settle(module, archive) == "unresolved"
    assert git(remote, "rev-parse", "digest-state") == head
    assert settle(module, archive, later=timedelta(days=1)) == "settled"
    row = json.loads(archived(remote, "digests.json"))["digests"][0]
    assert row["delivery_status"] == "ambiguous_delivery"
    assert row["telegram_sent"] is False
    assert read_delivery_intent(NS, DAY)[1].outcome.value == "ambiguous_delivery"
    # The uncertain event is not selected again.
    assert "event" in archive.read_delivered_identities({})


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        ("delivered", "delivered"),
        ("ambiguous_delivery", "ambiguous_delivery"),
        ("pre_delivery_failed", "proven_non_delivery"),
        ("sending", None),
    ],
)
def test_lost_terminal_event_is_recovered_from_the_claim(setup, status, outcome):
    module, redis, archive, _, _ = setup
    brief = prepare()
    attempt(brief, "claimed")
    redis.values[digest_claim.claim_key(str(DAY))] = json.dumps(
        {
            "owner": digest_claim.PREPARED_OWNER + "a" * 32,
            "status": status,
            "payload_hash": brief.payload_sha256,
            "at": NOW.isoformat(),
        }
    )
    if outcome is None:
        assert settle(module, archive) == "unresolved"
        return
    assert settle(module, archive) == "settled"
    assert read_delivery_intent(NS, DAY)[1].outcome.value == outcome


def test_another_attempts_claim_is_not_proof(setup):
    """Every attempt of a day has the same payload hash."""
    module, redis, archive, _, _ = setup
    brief = prepare()
    attempt(brief, "claimed")
    redis.values[digest_claim.claim_key(str(DAY))] = json.dumps(
        {
            "owner": digest_claim.PREPARED_OWNER + "b" * 32,
            "status": "pre_delivery_failed",
            "payload_hash": brief.payload_sha256,
            "at": NOW.isoformat(),
        }
    )
    assert settle(module, archive) == "unresolved"
    assert settle(module, archive, later=timedelta(days=1)) == "settled"
    assert read_delivery_intent(NS, DAY)[1].outcome.value == "ambiguous_delivery"


def test_another_payloads_claim_is_not_proof(setup):
    module, redis, archive, _, _ = setup
    attempt(prepare(), "claimed")
    redis.values[digest_claim.claim_key(str(DAY))] = json.dumps(
        {"status": "delivered", "payload_hash": "0" * 64, "at": NOW.isoformat()}
    )
    assert settle(module, archive) == "unresolved"


@pytest.mark.parametrize("kind", ["delivered", "proven_non_delivery"])
@pytest.mark.parametrize("lost", ["archive:reconcile:", "delivery:intent:"])
def test_interrupted_settlement_resumes_with_the_same_outcome(setup, kind, lost):
    module, redis, archive, remote, _ = setup
    attempt(prepare(), "claimed", kind)
    redis.fail = lambda command: (
        writes(lost)(command) and "batch" not in str(command[3])
    )
    with pytest.raises(Exception):
        settle(module, archive)
    redis.fail = lambda _: False
    assert read_delivery_intent(NS, DAY)[1] is None
    assert settle(module, archive, later=timedelta(days=1)) == "settled"
    assert read_delivery_intent(NS, DAY)[1].outcome.value == kind
    assert len(archived(remote, "delivery_audit.jsonl").splitlines()) == 2


def test_unavailable_archive_keeps_the_work_pending(setup, tmp_path):
    module, _, archive, _, _ = setup
    attempt(prepare(), "claimed", "delivered")
    with pytest.raises(Exception):
        settle(module, DigestArchive(tmp_path / "missing.git"))
    assert len(pending_archive_events(NS, DAY)) == 2
    assert settle(module, archive) == "settled"


def test_selection_history_reads_both_ledgers_and_fails_closed(setup, tmp_path):
    module, _, archive, _, legacy = setup
    attempt(prepare(), "claimed", "delivered")
    settle(module, archive)
    tomorrow = NOW + timedelta(days=1)
    recent = "https://example.org/sent-by-current-sender"
    ledger = json.loads(LEDGER)
    ledger["digests"].append(
        {
            "date": "2026-12-14",
            "run_at": "2026-12-14T18:00:00+00:00",
            "telegram_sent": True,
            "top_paper_id": _paper_id_for_item({"url": recent}),
        }
    )
    legacy.write_text(json.dumps(ledger))
    prepare(
        tomorrow,
        items=[
            ("event", URL),
            ("event", URL + "/copy"),
            ("old", OLD_URL),
            ("recent", recent),
            ("moved", "https://example.org/moved"),
            ("moved", OLD_URL),
            ("new", "https://example.org/new"),
        ],
    )

    def history(source=archive, ledger=legacy):
        return module.read_selection_history(NS, tomorrow.date(), source, ledger)

    assert history() == {"event", "old", "recent", "moved"}
    with pytest.raises(Exception):
        history(source=DigestArchive(tmp_path / "missing.git"))
    with pytest.raises(OSError):
        history(ledger=tmp_path / "missing.json")


def test_a_copy_of_an_archived_story_is_excluded_at_another_address(setup):
    module, _, archive, remote, legacy = setup
    attempt(prepare(text=STORY), "claimed", "delivered")
    settle(module, archive)
    (candidate,) = map(
        json.loads, archived(remote, "candidates_archive/2026-12.jsonl").splitlines()
    )
    assert "event_fingerprint" in candidate

    copy = "https://blogs.example.net/copied-story"
    tomorrow = NOW + timedelta(days=1)
    prepare(tomorrow, items=[("copy", copy)], text=STORY)
    history = module.read_selection_history(NS, tomorrow.date(), archive, legacy)
    assert "copy" in history


@pytest.mark.parametrize("days", [1, 20])
def test_a_staged_delivery_is_published_after_any_outage(setup, days):
    """A staged day never expires, so no outage may be too long to repair."""
    module, redis, archive, remote, _ = setup
    attempt(prepare(), "claimed", "delivered")
    with pytest.MonkeyPatch.context() as patch, pytest.raises(OSError):
        patch.setattr(archive, "record_day", unavailable)
        settle(module, archive)
    if days > module.SETTLE_DAYS:
        forget_expired(redis)
    now = NOW + timedelta(days=days)
    module.settle_previous_days(NS, archive, today=now.date(), now=now, run_id="2")
    row = json.loads(archived(remote, "digests.json"))["digests"][0]
    assert row["date"] == str(DAY) and row["telegram_sent"] is True
    assert not pending_archive_events(NS, DAY)


def test_either_ledger_closes_the_day(setup):
    module, _, archive, _, legacy = setup
    assert not module.day_is_closed(DAY, archive, legacy)
    prepare(ready=False)
    settle(module, archive)
    assert module.day_is_closed(DAY, archive, legacy)
    tomorrow = DAY + timedelta(days=1)
    assert not module.day_is_closed(tomorrow, archive, legacy)
    row = {
        "date": str(tomorrow),
        "run_at": f"{tomorrow}T18:00:00+00:00",
        "telegram_sent": False,
    }
    for status, closed in (("failed", False), ("ambiguous_delivery", True)):
        legacy.write_text(json.dumps({"digests": [dict(row, delivery_status=status)]}))
        assert module.day_is_closed(tomorrow, archive, legacy) is closed


def test_title_is_short_and_falls_back_to_the_event_identity():
    assert importlib.util.find_spec("src.morning_archive"), "Settlement is required"
    from src import morning_archive

    assert hasattr(morning_archive, "_title"), "Archived titles are required"
    record = {"canonical_id": "event", "evidence": "Published Dec 1\nstub"}
    assert morning_archive._title(record) == "event"
    record["evidence"] = "word " * 400
    assert len(morning_archive._title(record)) <= 300


def open_claim(redis, brief, owner):
    key = f"digest:claim:{DAY}"
    redis.values[key] = json.dumps(
        {
            "status": "sending",
            "owner": owner,
            "payload_hash": brief.payload_sha256,
            "at": NOW.isoformat(),
            "crossed_midnight": False,
        }
    )
    return key


@pytest.mark.parametrize(
    ("event", "status"),
    [("delivered", "delivered"), ("ambiguous_delivery", "ambiguous_delivery")],
)
def test_open_claim_is_closed_from_the_archived_outcome(setup, event, status):
    module, redis, archive, _, _ = setup
    brief = prepare()
    attempt(brief, "claimed", event)
    key = open_claim(redis, brief, "prepared-" + "a" * 32)
    assert settle(module, archive) == "settled"
    claim = json.loads(redis.values[key])
    assert (claim["status"], claim["reason"]) == (status, "settled_from_archive")
    assert claim["crossed_midnight"] is False


@pytest.mark.parametrize(
    ("owner", "later", "status"),
    [
        ("prepared-" + "a" * 32, 1, "pre_delivery_failed"),
        ("prepared-" + "a" * 32, 0, "sending"),
        ("the-current-sender", 1, "sending"),
    ],
)
def test_claim_without_an_attempt_is_closed_only_when_its_day_is_over(
    setup, owner, later, status
):
    module, redis, archive, _, _ = setup
    key = open_claim(redis, prepare(), owner)
    settle(module, archive, later=timedelta(days=later))
    assert json.loads(redis.values[key])["status"] == status


@pytest.mark.parametrize(
    ("events", "minutes", "reason"),
    [
        ((), -1, None),
        ((), 0, "not_sent"),
        (("claimed",), 0, None),
        (("claimed", "ambiguous_delivery"), 0, None),
        (("claimed", "delivered"), 0, None),
        (("claimed", "proven_non_delivery"), 0, "rejected"),
    ],
)
def test_only_a_brief_that_cannot_have_arrived_is_missed(
    setup, events, minutes, reason
):
    from src.missed_day import close_if_missed, read_missed

    brief = prepare()
    if events:
        attempt(brief, *events)
    closes = NOW + timedelta(minutes=30)
    now = closes + timedelta(minutes=minutes)
    record = close_if_missed(
        NS, DAY, now, preparation_closed=NOW, delivery_closed=closes
    )
    assert (record and record["reason"]) == reason
    assert read_missed(NS, DAY) == record


def test_damaged_missed_record_is_never_read_as_an_open_day(setup):
    from src import missed_day

    setup[1].values[missed_day._key(NS, DAY)] = json.dumps({"day": str(DAY)})
    with pytest.raises(ValueError, match="missed delivery record"):
        missed_day.read_missed(NS, DAY)


@pytest.mark.parametrize("kind", ["quiet", "missed"])
def test_a_staged_day_without_a_send_is_published_after_any_outage(setup, kind):
    """Only a delivery was remembered by its story. These days have none."""
    module, redis, archive, remote, _ = setup
    prepare(ready=kind == "missed")
    if kind == "missed":
        from src.missed_day import close_if_missed

        close_if_missed(
            NS,
            DAY,
            NOW + timedelta(hours=1),
            preparation_closed=NOW,
            delivery_closed=NOW + timedelta(minutes=30),
            closed_elsewhere=lambda: False,
        )
    with pytest.MonkeyPatch.context() as patch, pytest.raises(OSError):
        patch.setattr(archive, "record_day", unavailable)
        settle(module, archive, later=timedelta(hours=1))
    forget_expired(redis)
    now = NOW + timedelta(days=20)
    for _ in range(2):
        module.settle_previous_days(NS, archive, today=now.date(), now=now, run_id="2")
    row = json.loads(archived(remote, "digests.json"))["digests"][0]
    assert row["date"] == str(DAY)
    assert row["delivery_status"] == {"quiet": "skipped"}.get(kind, kind)
    from src.archive_recovery import open_days

    assert open_days(NS) == []


@pytest.mark.parametrize("events", [("claimed", "delivered"), ("claimed",), ()])
def test_a_sent_brief_is_archived_after_any_outage(setup, events):
    """The run can stop after the send, before anything is staged."""
    from src.archive_recovery import open_days

    module, redis, archive, remote, _ = setup
    brief = prepare()
    module.keep_day_evidence(NS, DAY)
    module.keep_day_evidence(NS, DAY)
    attempt(brief, *events)
    forget_expired(redis)
    now = NOW + timedelta(days=20)
    for _ in range(2):
        module.settle_previous_days(NS, archive, today=now.date(), now=now, run_id="2")
    row = json.loads(archived(remote, "digests.json"))["digests"][0]
    sent = "delivered" in events
    assert (row["date"], row["telegram_sent"]) == (str(DAY), sent)
    assert row["delivery_status"] == ("delivered" if sent else "ambiguous_delivery")
    assert bool(archived(remote, "digest_history.jsonl")) is sent
    # The day is settled, so its evidence may expire now.
    assert open_days(NS) == [] and module._evidence_key(NS, DAY) in redis.expiring


def test_kept_evidence_for_another_day_is_refused(setup):
    module, redis, *_ = setup
    prepare()
    redis.values[module._evidence_key(NS, DAY)] = json.dumps({"day": "2026-12-14"})
    with pytest.raises(ValueError, match="kept archive evidence"):
        module.keep_day_evidence(NS, DAY)


def test_evidence_that_changes_while_it_is_released_keeps_the_day_open(
    setup, monkeypatch
):
    from src.archive_recovery import open_days

    module, _, archive, *_ = setup
    attempt(prepare(), "claimed", "delivered")
    module.keep_day_evidence(NS, DAY)
    monkeypatch.setattr(module, "kv_compare_and_set", lambda *_: False)
    now = NOW + timedelta(days=1)
    with pytest.raises(RuntimeError, match="evidence changed"):
        module.settle_previous_days(NS, archive, today=now.date(), now=now, run_id="2")
    assert open_days(NS) == [DAY]


def test_records_that_never_expire_can_be_extended_every_day(setup):
    """The second delivery must not be refused because the record has no lifetime."""
    from src.archive_recovery import _key, _known, remember_delivery

    _, redis, *_ = setup
    for back in range(3):
        remember_delivery(NS, DAY - timedelta(days=back), f"item-{back}")
    assert len(_known(redis.values[_key(NS)])) == 3
    assert _key(NS) not in redis.expiring


def test_settling_earlier_days_leaves_today_to_its_own_stage(setup):
    module, _, archive, *_ = setup
    attempt(prepare(), "claimed", "delivered")
    with pytest.MonkeyPatch.context() as patch, pytest.raises(OSError):
        patch.setattr(archive, "record_day", unavailable)
        settle(module, archive)
    module.settle_previous_days(NS, archive, today=DAY, now=NOW, run_id="2")
    assert pending_archive_events(NS, DAY)
