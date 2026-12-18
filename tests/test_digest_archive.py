"""Exercise production archive primitives against temporary Git remotes only."""

import importlib.util
import json
import subprocess
import sys
from datetime import date, datetime, timezone
from hashlib import sha256
from unittest.mock import patch

import pytest

from src.delivery_audit import DeliveryAuditEvent
from src.json_exporter import _paper_id_for_item
from src.prepared_brief import DRAFT_FIELDS, prepare_brief

URL = "https://example.org/release"
ITEM = {"url": URL}
OLD = {
    "date": "2026-10-01",
    "run_at": "2026-10-01T01:00:00Z",
    "telegram_sent": True,
    "top_paper_id": _paper_id_for_item(ITEM),
}
SKIP = {
    "date": "2026-10-02",
    "local_date": "2026-10-02",
    "run_at": "2026-10-02T15:00:00Z",
    "telegram_sent": False,
    "delivery_status": "skipped",
    "abstention_reason": "empty",
    "papers_fetched": 0,
    "top_paper_id": "",
    "workflow_run_id": "101",
}
RAW = json.dumps({"digests": [SKIP, OLD], "legacy": "preserve"}, indent=2).encode()
DAY = date(2026, 11, 1)
WHEN = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
BRIEF = {**dict.fromkeys(DRAFT_FIELDS, "Resumable checkpoints"), "primary_source": URL}
EVIDENCE = "Resumable checkpoints"
PREPARED = prepare_brief(
    BRIEF,
    verified_primary_source=URL,
    evidence_revision="c" * 64,
    evidence_text=EVIDENCE,
)
CANDIDATE = dict(
    id="c" * 64,
    date=DAY.isoformat(),
    source="vendor",
    title="Checkpoints",
    canonical_url=URL,
    focus_area_match=True,
    ranker_decision="keep",
    rejection_reason="",
    provenance="primary",
)
ENTRY = dict(
    date=DAY.isoformat(),
    local_date=DAY.isoformat(),
    run_at=WHEN.isoformat(),
    workflow_run_id="102",
    delivery_status="delivered",
    telegram_sent=True,
    top_paper_id="sent",
    canonical_event_id="event",
    papers_fetched=1,
)
DETAIL = dict(
    brief=BRIEF,
    focus_area="reliability",
    provenance="primary",
    grounding_passed=True,
    evidence_revision="c" * 64,
)
EVENT = DeliveryAuditEvent(
    DAY, "a" * 32, "delivered", WHEN, PREPARED.payload_sha256, "event"
)
BATCH = dict(entry=ENTRY, candidates=[CANDIDATE], detail=DETAIL, events=(EVENT,))


def modules():
    assert importlib.util.find_spec("src.git_digest_archive"), (
        "Digest archive is required"
    )
    from src import digest_archive, git_digest_archive

    return digest_archive, git_digest_archive


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args])


@pytest.fixture
def remote(tmp_path):
    repo = tmp_path / "temp.git"
    repo.mkdir()
    git(repo, "init", "--bare")
    return repo


def origin(repo):
    _, a = modules()
    main = a._commit(
        str(repo), "", {"data/digests.json": RAW, "README.md": b"not state"}
    )
    git(repo, "update-ref", "refs/heads/main", main)
    return a.DigestArchive(repo), dict(
        expected_main=main, expected_sha256=sha256(RAW).hexdigest()
    )


def test_orphan_migration_and_daily_publication(remote, monkeypatch, capsys):
    m, a = modules()
    archive, pins = origin(remote)
    with monkeypatch.context() as mp:
        mp.setattr(a, "DigestArchive", lambda _: archive)
        mp.setattr(
            sys, "argv", ["tool", "--remote", "local", "--main", pins["expected_main"]]
        )
        a.main()
        report = json.loads(capsys.readouterr().out)
        assert (
            report["status"] == "preview"
            and report["records"] == 2
            and report["sent_ids"] == 1
        )
    assert not git(remote, "branch", "--list", "digest-state")
    for bad in ({"expected_main": "e" * 40}, {"expected_sha256": "f" * 64}):
        with pytest.raises(ValueError):
            archive.migrate(**{**pins, **bad})
    root = archive.migrate(**pins)["commit"]
    assert git(remote, "rev-list", "--parents", "-1", root).decode().split() == [root]
    assert git(remote, "show", "digest-state:digests.json") == RAW
    assert set(git(remote, "ls-tree", "--name-only", root).decode().split()) == set(
        m.REQUIRED
    )
    assert archive.migrate(**pins)["status"] == "already_present"
    head = archive.record_day(**BATCH)
    assert archive.record_day(**BATCH) == head
    assert git(remote, "rev-parse", "main").decode().strip() == pins["expected_main"]
    assert git(remote, "show", "main:data/digests.json") == RAW
    assert archive.read_delivered_identities({"old": ITEM}) == {"old", "event"}
    assert archive.read_sent_ids() == {OLD["top_paper_id"], "sent"}
    assert json.loads(archive.read_history().content)["event_type"] == "delivered"
    assert (
        json.loads(git(remote, "show", "digest-state:candidates_archive/2026-11.jsonl"))
        == CANDIDATE
    )
    with pytest.raises(ValueError):
        archive.migrate(**pins)


def test_legacy_compatibility_and_exact_replay():
    m, _ = modules()
    files = m.bootstrap(RAW)
    assert m.delivered_identities(
        files, {"old": ITEM, "unseen": {"url": "https://example.com"}}
    ) == {"old"}
    assert json.loads(files[m.QUIET])["abstention_reason"] == "empty"
    after = m.append_day(files, **BATCH)
    assert m.delivered_identities(after, {}) == {"event"}
    assert json.loads(after[m.HISTORY])["brief"] == BRIEF
    assert json.loads(after[m.LEDGER]) == {
        "legacy": "preserve",
        "digests": [ENTRY, SKIP, OLD],
    }
    assert m.append_day(after, **BATCH) == after
    assert files[m.LEDGER] == RAW
    with pytest.raises(ValueError):
        m.append_day(after, **{**BATCH, "entry": dict(ENTRY, workflow_run_id="other")})
    with pytest.raises(ValueError):
        m.append_day(after, **{**BATCH, "detail": dict(DETAIL, provenance="other")})


def test_quiet_ambiguous_and_legacy_dates():
    m, _ = modules()
    files = m.bootstrap(RAW)

    def skip(day):
        return dict(SKIP, date=day, local_date=day)

    with pytest.raises(ValueError):
        m.append_day(files, entry=skip("2026-09-30"), candidates=[])
    quiet = m.append_day(files, entry=skip("2026-11-02"), candidates=[])
    assert quiet[m.QUIET].startswith(files[m.QUIET])
    assert len(quiet[m.QUIET].splitlines()) == 2
    uncertain = dict(ENTRY, delivery_status="ambiguous_delivery", telegram_sent=False)
    event = DeliveryAuditEvent(
        DAY, "b" * 32, "ambiguous_delivery", WHEN, PREPARED.payload_sha256, "event"
    )
    out = m.append_day(quiet, entry=uncertain, candidates=[], events=(event,))
    assert out[m.HISTORY] == b"" and out[m.QUIET] == quiet[m.QUIET]
    with pytest.raises(ValueError):
        m.append_day(out, entry=skip(DAY.isoformat()), candidates=[])


@pytest.mark.parametrize(
    "raw",
    [
        b"{}",
        b'{"digests":[]}',
        b'{"digests":[],"digests":[]}',
        b'{"digests":[{}]}',
        *[
            json.dumps({"digests": [dict(OLD, **change)]}).encode()
            for change in (
                dict(delivery_status="skipped"),
                dict(delivery_status="invalid"),
                dict(top_paper_id=""),
                dict(date="bad"),
            )
        ],
    ],
)
def test_bad_source(raw):
    m, _ = modules()
    with pytest.raises(ValueError):
        m.bootstrap(raw)


@pytest.mark.parametrize(
    "bad",
    [
        dict(entry=dict(ENTRY, local_date="2026-11-02")),
        dict(entry=dict(ENTRY, papers_fetched=-1)),
        dict(entry=dict(ENTRY, delivery_status="failed", telegram_sent=False)),
        dict(entry=SKIP),
        dict(events=()),
        dict(
            events=(DeliveryAuditEvent(date(2026, 10, 1), "a" * 32, "claimed", WHEN),)
        ),
        dict(candidates=[CANDIDATE, CANDIDATE]),
        dict(candidates=[dict(CANDIDATE, html="forbidden")]),
        dict(detail=dict(DETAIL, grounding_passed=False)),
        dict(detail=dict(DETAIL, focus_area="other")),
        dict(detail=dict(DETAIL, brief={})),
        dict(
            entry=dict(
                ENTRY, delivery_status="ambiguous_delivery", telegram_sent=False
            ),
            events=(
                DeliveryAuditEvent(
                    DAY,
                    "b" * 32,
                    "ambiguous_delivery",
                    WHEN,
                    PREPARED.payload_sha256,
                    "event",
                ),
            ),
        ),
    ],
)
def test_reject_conflicts_and_raw_content(bad):
    m, _ = modules()
    with pytest.raises(ValueError):
        m.append_day(m.bootstrap(RAW), **{**BATCH, **bad})


def test_concurrent_audit_survives_and_retry_limit(remote):
    m, a = modules()
    archive, pins = origin(remote)
    root = archive.migrate(**pins)["commit"]
    with patch.object(archive, "_publish", return_value=None) as write:
        with pytest.raises(RuntimeError):
            archive.record_day(**BATCH)
        assert write.call_count == 3
    original = archive._publish
    earlier = DeliveryAuditEvent(
        DAY, EVENT.attempt_id, "claimed", WHEN, PREPARED.payload_sha256, "event"
    )

    def contend(repo, parent, changes):
        if parent == root:
            assert archive.write_history(
                root, m.reconcile_delivery_audit("", [earlier])
            )
        return original(repo, parent, changes)

    with patch.object(archive, "_publish", side_effect=contend):
        archive.record_day(**BATCH)
    assert [
        json.loads(line)["event_type"]
        for line in archive.read_history().content.splitlines()
    ] == ["claimed", "delivered"]


def test_unsafe_tree(remote):
    _, a = modules()
    with pytest.raises(ValueError):
        a._read(
            str(remote),
            a._commit(str(remote), "", {"unexpected": b"x"}),
            "digests.json",
        )


def test_reject_changed_payload_and_unresolved_claim():
    m, _ = modules()
    files = m.bootstrap(RAW)
    for change in [
        dict(entry=dict(ENTRY, raw_html="content")),
        dict(candidates=[CANDIDATE, CANDIDATE]),
        dict(detail=dict(DETAIL, brief=dict(BRIEF, experiment="changed"))),
        dict(
            events=(
                EVENT,
                DeliveryAuditEvent(DAY, EVENT.attempt_id, "proven_non_delivery", WHEN),
            )
        ),
    ]:
        with pytest.raises(ValueError):
            m.append_day(files, **{**BATCH, **change})
    with pytest.raises(ValueError):
        m._lines(b"[1]")
    files[m.AUDIT] = m.reconcile_delivery_audit(
        "", [DeliveryAuditEvent(DAY, "d" * 32, "claimed", WHEN)]
    ).encode()
    with pytest.raises(ValueError):
        m.append_day(
            files,
            entry=dict(SKIP, date=DAY.isoformat(), local_date=DAY.isoformat()),
            candidates=[],
        )


def test_pending_batch_recovery(monkeypatch):
    modules()
    from src import archive_batch as a
    from unittest.mock import Mock

    pending = {}

    def nx(k, v):
        if k in pending:
            return False
        pending[k] = json.dumps(v)
        return True

    def cas(k, raw, v, ttl):
        assert pending[k] == raw and ttl == 14 * 86400
        pending[k] = json.dumps(v)
        return True

    monkeypatch.setattr(a, "kv_get_raw", pending.get)
    monkeypatch.setattr(a, "kv_set_if_absent", nx)
    monkeypatch.setattr(a, "kv_compare_and_set", cas)
    archive = Mock()
    with pytest.raises(ValueError):
        a.enqueue_day("", DAY, **BATCH)
    with pytest.raises(ValueError):
        a.enqueue_day("test", WHEN.date().replace(day=2), **BATCH)
    a.enqueue_day("test", DAY, **BATCH)
    a.enqueue_day("test", DAY, **BATCH)
    with pytest.raises(ValueError):
        a.enqueue_day(
            "test", DAY, **{**BATCH, "entry": dict(ENTRY, workflow_run_id="later")}
        )
    assert a.replay_day("other", DAY, archive) is None
    key = next(iter(pending))
    raw = pending[key]
    with pytest.raises(ValueError):
        a._load(raw, "other")
    pending[key] = raw.replace("Checkpoints", "Changed")
    with pytest.raises(ValueError):
        a.replay_day("test", DAY, archive)
    pending[key] = raw
    archive.record_day.assert_not_called()
    archive.record_day.return_value = None
    with pytest.raises(ValueError):
        a.replay_day("test", DAY, archive)
    assert pending[key] == raw
    archive.record_day.return_value = "f" * 40
    with (
        patch.object(a, "kv_compare_and_set", return_value=False),
        pytest.raises(RuntimeError),
    ):
        a.replay_day("test", DAY, archive)
    assert a.replay_day("test", DAY, archive) == "f" * 40
    archive.record_day.assert_called_with(**BATCH)
    archive.reset_mock()
    assert a.replay_day("test", DAY, archive) == "f" * 40
    archive.record_day.assert_not_called()


def test_reset_ledger_blocks_selection_and_writes():
    m, _ = modules()
    files = m.bootstrap(RAW)
    assert m.sent_ids(files) == {OLD["top_paper_id"]}
    files[m.LEDGER] = b'{"digests":[]}'
    with pytest.raises(ValueError):
        m.sent_ids(files)
    with pytest.raises(ValueError):
        m.delivered_identities(files, {"old": ITEM})
    with pytest.raises(ValueError):
        m.append_day(files, **BATCH)


def test_confirmed_audit_requires_consistent_sent_history():
    m, _ = modules()
    files = m.bootstrap(RAW)
    complete = m.append_day(files, **BATCH)
    assert m.delivered_identities(complete, {}) == {"event"}
    ambiguous = DeliveryAuditEvent(
        DAY,
        EVENT.attempt_id,
        "ambiguous_delivery",
        WHEN,
        PREPARED.payload_sha256,
        "event",
    )
    uncertain = m.append_day(
        files,
        entry=dict(ENTRY, delivery_status="ambiguous_delivery", telegram_sent=False),
        candidates=[CANDIDATE],
        events=(ambiguous,),
    )
    confirmed = DeliveryAuditEvent(
        DAY,
        EVENT.attempt_id,
        "reconciled_delivered",
        WHEN,
        PREPARED.payload_sha256,
        "event",
    )
    uncertain[m.AUDIT] = m.reconcile_delivery_audit(
        uncertain[m.AUDIT].decode(), [confirmed]
    ).encode()
    files[m.AUDIT] = complete[m.AUDIT]
    for stale in (uncertain, files):
        with pytest.raises(ValueError):
            m.delivered_identities(stale, {})
        with pytest.raises(ValueError):
            m.sent_ids(stale)


@pytest.mark.parametrize("pool", [[], [dict(CANDIDATE, id="b" * 64)]])
def test_winning_revision_must_be_archived(pool):
    m, _ = modules()
    from src import archive_batch as a

    files = m.bootstrap(RAW)
    assert m.append_day(files, **BATCH)[m.HISTORY]
    bad = {**BATCH, "candidates": pool}
    with pytest.raises(ValueError):
        m.append_day(files, **bad)
    with patch.object(a, "kv_set_if_absent") as write, pytest.raises(ValueError):
        a.enqueue_day("test", DAY, **bad)
    write.assert_not_called()
