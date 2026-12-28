"""Create and update an orphan digest-state branch without a working checkout."""

import argparse
import json
import re
from hashlib import sha256
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from src.digest_archive import (
    LEDGER,
    QUIET,
    delivered_events,
    delivered_identities,
    REQUIRED,
    _append,
    _dump,
    _lines,
    append_day,
    bootstrap,
    ledger,
    sent_ids,
)
from src.event_match import event_of, events_match
from src.git_audit_archive import GitAuditArchive, _BRANCH, _git
from src.ledger_merge import merge_rows

if TYPE_CHECKING:
    from collections.abc import Iterable

    from src.prepare_snapshot import PreparationEvidence

LEGACY = "data/digests.json"


def _read(repo: str, head: str, path: str) -> bytes:
    if not _git(repo, "ls-tree", head, "--", path).stdout.startswith(b"100644 blob "):
        raise ValueError("Archive input must be a regular file")
    return _git(repo, "cat-file", "blob", f"{head}:{path}").stdout


def _commit(repo: str, parent: str, changes: dict[str, bytes]) -> str:
    _git(repo, "read-tree", parent or "--empty")
    for name, data in changes.items():
        blob = (
            _git(repo, "hash-object", "-w", "--stdin", data=data)
            .stdout.decode()
            .strip()
        )
        _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
    tree = _git(repo, "write-tree").stdout.decode().strip()
    parents = ["-p", parent] if parent else []
    return (
        _git(
            repo,
            "-c",
            "user.name=Applied AI Dev Digest",
            "-c",
            "user.email=github-actions[bot]@users.noreply.github.com",
            "commit-tree",
            tree,
            *parents,
            "-m",
            "Archive digest records",
        )
        .stdout.decode()
        .strip()
    )


class DigestArchive(GitAuditArchive):
    """Only publish to the state ref, with an exact remote-head lease."""

    # The files of the last commit read. Every read still asks for the current head.
    _last: tuple[str, dict[str, bytes]] | None = None

    def _publish(self, repo: str, parent: str, changes: dict[str, bytes]) -> str | None:
        commit = _commit(repo, parent, changes)
        push = _git(
            repo,
            "push",
            f"--force-with-lease={_BRANCH}:{parent}",
            self._remote,
            f"{commit}:{_BRANCH}",
            check=False,
        )
        # A lost push response is not proof that the write failed.
        actual = self._fetch(repo).commit
        if (
            actual == commit
            or _git(
                repo, "merge-base", "--is-ancestor", commit, actual, check=False
            ).returncode
            == 0
        ):
            return commit
        if push.returncode == 0 or parent == actual or not parent:
            raise RuntimeError("Could not confirm archive publication")
        if _git(
            repo, "merge-base", "--is-ancestor", parent, actual, check=False
        ).returncode:
            raise RuntimeError("Archive was rewritten")
        return None

    def migrate(
        self, *, expected_main: str, expected_sha256: str | None = None
    ) -> dict:
        """Preview by default. A second pinned digest is required for creation."""
        with TemporaryDirectory() as repo:
            _git(repo, "init", "--bare")
            _git(
                repo, "fetch", "--no-tags", "--depth=1", self._remote, "refs/heads/main"
            )
            main = _git(repo, "rev-parse", "FETCH_HEAD").stdout.decode().strip()
            if main != expected_main:
                raise ValueError("Main moved. Refresh the preview")
            raw = _read(repo, main, LEGACY)
            files = bootstrap(raw)
            checksum = sha256(raw).hexdigest()
            report = dict(
                source=main,
                sha256=checksum,
                records=len(ledger(raw)),
                sent_ids=len(sent_ids(files)),
            )
            if expected_sha256 is None:
                return dict(report, status="preview")
            if checksum != expected_sha256:
                raise ValueError("Ledger checksum mismatch")
            if _git(repo, "ls-remote", "--heads", self._remote, _BRANCH).stdout:
                current = self._fetch(repo).commit
                expected_tree = _git(
                    repo, "rev-parse", _commit(repo, "", files) + "^{tree}"
                ).stdout
                if (
                    _git(repo, "rev-parse", current + "^{tree}").stdout != expected_tree
                    or len(
                        _git(
                            repo, "rev-list", "-1", "--parents", current
                        ).stdout.split()
                    )
                    != 1
                ):
                    raise ValueError("Existing archive differs, refusing migration")
                return dict(report, status="already_present", commit=current)
            if (
                _git(repo, "ls-remote", self._remote, "refs/heads/main")
                .stdout.split()[0]
                .decode()
                != main
            ):
                raise ValueError("Main moved during migration")
            created = self._publish(repo, "", files)
            return dict(report, status="created", commit=created)

    def refresh(self, *, expected_main: str, expected_state: str | None = None) -> dict:
        """Add days that the current sender recorded on main after the migration.

        Preview by default. Publishing needs the state commit from the preview.
        The result is an ordinary child commit, so nothing is rewritten.
        """
        with TemporaryDirectory() as repo:
            _git(repo, "init", "--bare")
            _git(repo, "fetch", "--no-tags", self._remote, "refs/heads/main")
            main = _git(repo, "rev-parse", "FETCH_HEAD").stdout.decode().strip()
            if main != expected_main:
                raise ValueError("Main moved. Refresh the preview")
            source = _read(repo, main, LEGACY)
            parent, files = self._snapshot(repo)
            if expected_state not in (None, parent):
                raise ValueError("digest-state moved. Refresh the preview")
            rows, days = merge_rows(ledger(files[LEDGER]), ledger(source))
            changes = {}
            if days["added"] or days["upgraded"]:
                changes[LEDGER] = _dump(dict(json.loads(files[LEDGER]), digests=rows))
                known = {row["date"] for row in _lines(files[QUIET])}
                quiet = [
                    row
                    for row in _lines(bootstrap(source)[QUIET])
                    if row["date"] in days["added"] and row["date"] not in known
                ]
                if quiet:
                    changes[QUIET] = _append(files[QUIET], quiet)
            updated = {**files, **changes}
            if not sent_ids(files) <= sent_ids(updated):
                raise ValueError("Refresh would forget a delivered item")
            report = dict(
                source=main,
                state=parent,
                sha256=sha256(updated[LEDGER]).hexdigest(),
                records=len(rows),
                sent_ids=len(sent_ids(updated)),
                added=days["added"],
                upgraded=days["upgraded"],
                kept_existing=days["kept_existing"],
            )
            if not changes:
                return dict(report, status="up_to_date")
            if expected_state is None:
                return dict(report, status="preview")
            commit = self._publish(repo, parent, changes)
            if commit is None:
                raise RuntimeError("digest-state moved during the refresh")
            return dict(report, status="refreshed", commit=commit)

    def _snapshot(self, repo: str) -> tuple[str, dict[str, bytes]]:
        revision = self._fetch(repo)
        if self._last is not None and self._last[0] == revision.commit:
            return revision.commit, dict(self._last[1])
        names = (
            _git(
                repo,
                "ls-tree",
                "-r",
                "--name-only",
                revision.commit,
                "--",
                "candidates_archive",
            )
            .stdout.decode()
            .splitlines()
        )
        files: dict[str, bytes] = {}
        for path in (*REQUIRED, *names):
            if path not in REQUIRED and not re.fullmatch(
                r"candidates_archive/\d{4}-(?:0[1-9]|1[0-2])\.jsonl", path
            ):
                raise ValueError("Unexpected candidate archive path")
            files[path] = _read(repo, revision.commit, path)
        self._last = revision.commit, dict(files)
        return revision.commit, files

    def read_files(self) -> dict[str, bytes]:
        """Return every archive file from one commit of the current branch head."""
        with TemporaryDirectory() as repo:
            _git(repo, "init", "--bare")
            return self._snapshot(repo)[1]

    def read_ledger(self) -> list[dict]:
        with TemporaryDirectory() as repo:
            _git(repo, "init", "--bare")
            return ledger(self._snapshot(repo)[1][LEDGER])

    def read_sent_ids(self) -> frozenset[str]:
        with TemporaryDirectory() as repo:
            _git(repo, "init", "--bare")
            return sent_ids(self._snapshot(repo)[1])

    def read_delivered_identities(self, candidates: dict[str, dict]) -> frozenset[str]:
        with TemporaryDirectory() as repo:
            _git(repo, "init", "--bare")
            return delivered_identities(self._snapshot(repo)[1], candidates)

    def read_delivered_copies(
        self, pool: "Iterable[PreparationEvidence]", since: str
    ) -> frozenset[str]:
        """Return pool identities that repeat a delivery from another address."""
        with TemporaryDirectory() as repo:
            _git(repo, "init", "--bare")
            events = delivered_events(self._snapshot(repo)[1], since)
        return frozenset(
            item.canonical_id
            for item in pool
            if item.canonical_id is not None
            and any(events_match(event_of(item), event) for event in events)
        )

    def record_day(self, **kwargs) -> str:
        """Recompute after conflicts, never repeat delivery or replace a winner."""
        with TemporaryDirectory() as repo:
            _git(repo, "init", "--bare")
            for _ in range(3):
                parent, files = self._snapshot(repo)
                updated = append_day(files, **kwargs)
                changes = {k: v for k, v in updated.items() if v != files.get(k)}
                if not changes:
                    return parent
                commit = self._publish(repo, parent, changes)
                if commit:
                    return commit
            raise RuntimeError("Archive conflicts exhausted the retry budget")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--remote", required=True)
    parser.add_argument("--main", required=True)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--create-with-sha256")
    action.add_argument("--refresh", action="store_true")
    parser.add_argument("--state", help="publish the refresh onto this commit")
    args = parser.parse_args()
    if args.state and not args.refresh:
        parser.error("--state requires --refresh")
    archive = DigestArchive(args.remote)
    if args.refresh:
        report = archive.refresh(expected_main=args.main, expected_state=args.state)
    else:
        report = archive.migrate(
            expected_main=args.main, expected_sha256=args.create_with_sha256
        )
    print(json.dumps(report))


if __name__ == "__main__":
    main()
