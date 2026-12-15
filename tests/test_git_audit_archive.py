import importlib.util
import subprocess
from unittest.mock import patch

import pytest

from src.archive_replay import AuditRevision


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
    (source / "delivery_audit.jsonl").symlink_to("digests.json")
    _git(source, "add", "delivery_audit.jsonl")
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
