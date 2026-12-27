"""Exercise the docs shortcut on real Git objects without checking out PR files."""

import subprocess
from functools import cache

import pytest

from docs_scope import docs_only, docs_paths
from measure import git


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.org")

    @cache
    def tree(items):
        git("read-tree", "--empty")
        for path, data in items:
            mode, body = data if isinstance(data, tuple) else ("100644", data)
            oid = (
                body
                if mode == "160000"
                else subprocess.check_output(
                    ["git", "hash-object", "-w", "--stdin"], input=body
                )
                .decode()
                .strip()
            )
            git("update-index", "--add", "--cacheinfo", mode, oid, path)
        return git("write-tree")

    def commit(files, *parents):
        options = [arg for parent in parents for arg in ("-p", parent)]
        return git("commit-tree", tree(tuple(files.items())), *options, "-m", "fixture")

    return commit


BASE = {"README.md": b"Welcome\n", "docs/Guide.md": b"Steps\n"}


def check(commit, files, before=BASE):
    base = commit(before)
    head = commit(files, base)
    merge = commit(files, base, head)
    return docs_only(base, head, merge, git)


def test_docs_use_git_objects_and_exact_merge(history):
    files = {
        **BASE,
        "README.md": b"Hello\n",
        "docs/sub-dir/intro_2.md": "Résumé\n".encode(),
    }
    base = history(BASE)
    head = history(files, base)
    merge = history(files, base, head)
    assert docs_paths(base, head, git)
    assert docs_only(base, head, merge, git)
    assert not docs_only(base, head, history(BASE, base, head), git)
    assert not docs_only(base, head, history(files, head, base), git)
    assert not docs_only(base, head, head, git)
    assert not docs_only(base, head[:8], merge, git)
    assert not docs_only(base, head, "refs/pull/12/merge", git)
    stale = history({**BASE, "README.md": b"Earlier"}, base)
    assert not docs_only(stale, head, history(files, stale, head), git)


@pytest.mark.parametrize(
    "path",
    [
        "AGENTS.md",
        "quality/README.md",
        "quality/contracts/159.json",
        "tests/help.md",
        ".github/workflows/ci.yml",
        "src/tool.py",
        "docs/EDITORIAL_V2.md",
        "docs/nested/AGENTS.md",
        "docs/PULL_REQUEST_TEMPLATE/request.md",
        "docs/.hidden.md",
        "docs/name.py.md",
        "docs/guide.md",
        "Docs/other.md",
        "docs/line\nbreak.md",
        "docs/tab\tname.md",
        "docs/guide.MD",
        "docs/gu\u0456de.md",
        "docs/guide.md ",
        "docs/example.md/tool.py",
    ],
)
def test_mixed_unsafe_or_consumed_markdown_uses_full_checks(history, path):
    assert not check(history, {**BASE, "README.md": b"Changed", path: b"text"})


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b" \n",
        b"NUL\x00byte",
        b"invalid\xff",
        b"escape\x1b",
        pytest.param(b"x" * 1_048_577, id="over-1-MiB"),
        ("100755", b"#!/bin/sh"),
        ("120000", b"../src/tool.py"),
        ("160000", "a" * 40),
    ],
)
def test_non_text_and_non_regular_files_use_full_checks(history, body):
    assert not check(history, {**BASE, "docs/file.md": body})


def test_noop_rename_deletion_and_mode_changes_use_full_checks(history):
    assert not check(history, BASE)
    assert not check(history, {"README.md": b"Changed"})
    assert not check(
        history, {"README.md": BASE["README.md"], "docs/new.md": b"Steps\n"}
    )
    assert not check(history, {**BASE, "README.md": ("100755", BASE["README.md"])})
    assert not check(history, BASE, {**BASE, "README.md": ("120000", b"docs/Guide.md")})
    assert not check(history, BASE, {**BASE, "README.md": b"binary\0"})
    assert not check(history, {**BASE, "docs/one/a.md": b"x", "docs/One/b.md": b"y"})


def test_missing_or_malformed_git_evidence_never_qualifies(history):
    files = {**BASE, "README.md": b"New"}
    base = history(BASE)
    head = history(files, base)
    merge = history(files, base, head)
    for broken in ("merge-base", "ls-tree", "cat-file", "show"):

        def incomplete(*args):
            return "truncated" if args[0] == broken else git(*args)

        assert not docs_only(base, head, merge, incomplete)
    assert not docs_only(base, head, "f" * 40, git)


def test_replacing_a_link_with_a_directory_uses_full_checks(history):
    before = {"README.md": b"Root", "docs": ("120000", b"other")}
    assert not check(history, BASE, before)


def test_leading_and_trailing_controls_force_full_checks(history):
    assert check(history, {**BASE, "README.md": b"  Note\n"})
    for body in (b"note\x0c", b"\x1cnote"):
        assert not check(history, {**BASE, "README.md": body})
