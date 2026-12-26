import importlib.util
import json
import subprocess
from datetime import date, datetime, timezone
from unittest.mock import patch

import pytest


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args]).decode().strip()


@pytest.fixture
def adapter():
    if importlib.util.find_spec("src.git_audit_archive") is None:
        return None
    from src import git_audit_archive

    return git_audit_archive


@pytest.fixture
def remote(tmp_path):
    origin = tmp_path / "durable.git"
    origin.mkdir()
    _git(origin, "init", "--bare")
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "-b", "main")
    _git(source, "config", "user.email", "test@example.org")
    _git(source, "config", "user.name", "Archive Test")
    (source / "digests.json").write_text('{"digests": []}')
    _git(source, "add", "digests.json")
    _git(source, "commit", "-m", "Legacy ledger")
    _git(source, "push", str(origin), "HEAD:refs/heads/digest-state")
    _git(source, "push", str(origin), "HEAD:refs/heads/main")
    return origin, source


def test_git_archive_changes_only_digest_state_and_reloads_acknowledged_write(
    adapter, remote
):
    assert adapter is not None
    origin, _ = remote
    archive = adapter.GitAuditArchive(origin)
    before = archive.read_history()
    assert before.content == ""
    first = '{"event":"first"}'
    second = first + '\n{"event":"same-day retry"}\n'
    assert archive.write_history(before.commit, first)
    after = archive.read_history()
    assert after.commit != before.commit and after.content == first
    assert archive.write_history(after.commit, first)
    assert not archive.write_history(before.commit, second)
    with pytest.raises(ValueError, match="preserve"):
        archive.write_history(after.commit, '{"event":"replacement"}\n')
    assert archive.write_history(after.commit, second)
    assert archive.read_history().content == second
    assert _git(origin, "rev-parse", "main") == before.commit
    assert _git(origin, "show", "digest-state:digests.json") == '{"digests": []}'


def test_git_archive_loses_a_racing_push_instead_of_replacing_it(adapter, remote):
    assert adapter is not None
    origin, _ = remote
    archive = adapter.GitAuditArchive(origin)
    before = archive.read_history()
    original = adapter._git
    race_once = True

    def race(repository, *args, **kwargs):
        nonlocal race_once
        if args[0] == "push" and race_once:
            race_once = False
            assert archive.write_history(before.commit, "winner\n")
        return original(repository, *args, **kwargs)

    with patch.object(adapter, "_git", side_effect=race):
        assert not archive.write_history(before.commit, "loser\n")
    assert archive.read_history().content == "winner\n"


def test_git_archive_rejects_bad_branch_inputs_and_no_ack(adapter, remote):
    assert adapter is not None
    from src.archive_replay import AuditRevision

    origin, source = remote
    with pytest.raises(ValueError, match="GitHub HTTPS"):
        adapter.GitAuditArchive("ext::unexpected")
    adapter.GitAuditArchive("https://github.com/owner/repo.git")
    archive = adapter.GitAuditArchive(origin)
    with pytest.raises(ValueError, match="expected"):
        archive.write_history("not a commit", "")
    before = archive.read_history()
    with patch.object(archive, "_fetch", return_value=AuditRevision("bad", "")):
        assert not archive.write_history(before.commit, "never")
    with patch.object(adapter, "_commit_sha", return_value=False):
        with pytest.raises(ValueError, match="Invalid digest-state head"):
            archive.read_history()

    _git(source, "checkout", "--detach", before.commit)
    # Stage a real Git symlink without requiring host symlink privileges.
    target = subprocess.check_output(
        ["git", "-C", str(source), "hash-object", "-w", "--stdin"], input=b"digests.json"
    ).decode().strip()
    _git(source, "update-index", "--add", "--cacheinfo", f"120000,{target},delivery_audit.jsonl")
    _git(source, "commit", "-m", "Invalid symlink audit")
    _git(source, "push", str(origin), "HEAD:refs/heads/digest-state")
    with pytest.raises(ValueError, match="regular data file"):
        archive.read_history()


def test_git_archive_fails_on_server_rejection_and_never_creates_missing_branch(
    adapter, remote
):
    assert adapter is not None
    origin, _ = remote
    archive = adapter.GitAuditArchive(origin)
    before = archive.read_history()
    hook = origin / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(subprocess.CalledProcessError):
        archive.write_history(before.commit, "not written\n")
    assert archive.read_history() == before
    _git(origin, "update-ref", "-d", "refs/heads/digest-state")
    with pytest.raises(subprocess.CalledProcessError):
        archive.write_history(before.commit, "not written\n")


def test_git_archive_replays_redis_queue_through_durable_readback(adapter, remote):
    assert adapter is not None
    from src import pending_archive
    from src.archive_replay import replay_delivery_audit
    from src.delivery_audit import DeliveryAuditEvent

    origin, _ = remote
    archive = adapter.GitAuditArchive(origin)
    day = date(2026, 12, 15)
    event = DeliveryAuditEvent(
        day, "a" * 32, "delivered", datetime(2026, 12, 15, 13, 30, tzinfo=timezone.utc)
    )
    memory = {}

    def insert(key, entries):
        if key in memory:
            return False
        memory[key] = json.dumps(entries)
        return True

    def confirm(script, keys, args):
        (key,) = keys
        before, after, ttl = args
        assert ttl == str(pending_archive.CONFIRMED_TTL_SECONDS)
        assert (
            archive.read_history().commit
            == json.loads(after)[event._record()["event_id"]]["commit"]
        )
        if memory.get(key) != before:
            return 0
        memory[key] = after
        return 1

    with (
        patch.object(pending_archive, "kv_get_raw", side_effect=memory.get),
        patch.object(pending_archive, "kv_set_if_absent", side_effect=insert),
        patch.object(pending_archive, "kv_eval", side_effect=confirm),
    ):
        pending_archive.enqueue_archive_event("shadow", event)
        commit = replay_delivery_audit(
            "shadow", day, archive.read_history, archive.write_history
        )
        assert commit
        assert pending_archive.pending_archive_events("shadow", day) == []
        assert (
            replay_delivery_audit(
                "shadow", day, archive.read_history, archive.write_history
            )
            is None
        )
        assert json.loads(archive.read_history().content) == event._record()
        assert archive.read_history().commit == commit
