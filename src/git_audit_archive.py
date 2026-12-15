"""Git adapter for the append-only delivery audit on the digest-state branch."""

import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from src.archive_replay import AuditRevision
from src.pending_archive import _commit_sha

_BRANCH = "refs/heads/digest-state"
_FILE = "delivery_audit.jsonl"
_GITHUB_REMOTE = r"https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9_.-]+"


def _git(
    repository: str, *args: str, data: bytes | None = None, check: bool = True
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", repository, *args],
        input=data,
        capture_output=True,
        timeout=60,
        check=check,
    )


class GitAuditArchive:
    """Use an explicitly configured GitHub HTTPS repository or a local test remote.

    Each operation uses its own temporary bare repository. The remote branch
    must already exist. Reads fetch the durable remote head, never a local
    branch or a commit returned by a previous write.
    """

    def __init__(self, remote: str | Path):
        if isinstance(remote, Path):
            self._remote = str(remote.resolve())
        elif re.fullmatch(_GITHUB_REMOTE, remote):
            self._remote = remote
        else:
            raise ValueError("Expected a GitHub HTTPS repository or local Git path")

    def _fetch(self, repository: str) -> AuditRevision:
        _git(repository, "fetch", "--no-tags", self._remote, _BRANCH)
        head = _git(repository, "rev-parse", "FETCH_HEAD").stdout.decode().strip()
        if not _commit_sha(head):
            raise ValueError("Invalid digest-state head")
        row = _git(repository, "ls-tree", head, "--", _FILE).stdout
        if not row:
            return AuditRevision(head, "")
        if not row.startswith(b"100644 blob "):
            raise ValueError("Delivery audit must be a regular data file")
        content = _git(repository, "cat-file", "blob", f"{head}:{_FILE}").stdout
        return AuditRevision(head, content.decode("utf-8"))

    def read_history(self) -> AuditRevision:
        with TemporaryDirectory() as repo:
            _git(repo, "init", "--bare")
            return self._fetch(repo)

    def write_history(self, expected_commit: str, content: str) -> bool:
        """Append at the expected remote head. Return False only for stale writes."""
        if not _commit_sha(expected_commit):
            raise ValueError("Invalid expected digest-state head")
        with TemporaryDirectory() as repo:
            _git(repo, "init", "--bare")
            current = self._fetch(repo)
            if current.commit != expected_commit:
                return False
            if current.content == content:
                return True
            prefix = current.content
            if prefix and not prefix.endswith("\n"):
                prefix += "\n"
            if not content.startswith(prefix):
                raise ValueError(
                    "Delivery audit updates must preserve the existing file"
                )
            blob = (
                _git(repo, "hash-object", "-w", "--stdin", data=content.encode("utf-8"))
                .stdout.decode()
                .strip()
            )
            _git(repo, "read-tree", expected_commit)
            _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{_FILE}")
            tree = _git(repo, "write-tree").stdout.decode().strip()
            commit = (
                _git(
                    repo,
                    "-c",
                    "user.name=Applied AI Dev Digest",
                    "-c",
                    "user.email=github-actions[bot]@users.noreply.github.com",
                    "commit-tree",
                    tree,
                    "-p",
                    expected_commit,
                    "-m",
                    "Append delivery audit events",
                )
                .stdout.decode()
                .strip()
            )
            result = _git(
                repo,
                "push",
                # The commit is a direct child of expected_commit. The lease
                # fences branch deletion and even a rewind during this push.
                f"--force-with-lease={_BRANCH}:{expected_commit}",
                self._remote,
                f"{commit}:{_BRANCH}",
                check=False,
            )
            if result.returncode == 0:
                return True
            if self._fetch(repo).commit != expected_commit:
                return False
            raise subprocess.CalledProcessError(
                result.returncode, result.args, result.stdout, result.stderr
            )
