"""Two PRs that each add a lesson merge without a person or a new approval."""

import json
import subprocess
from unittest.mock import patch

import pytest
import recheck
import trusted


def ledger(*names, **changed):
    rows = [{"id": name, "note": changed.get(name, "é")} for name in names]
    return json.dumps(rows, indent=2, ensure_ascii=False) + "\n"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "test")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "test@example.com")
    trusted.git("init", "-q", "-b", "trunk")
    (tmp_path / "quality").mkdir()

    def commit(branch, **files):
        if branch == "topic":
            trusted.git("checkout", "-qb", branch, "trunk")
        elif (tmp_path / "code").exists():
            trusted.git("checkout", "-q", branch)
        for name, text in files.items():
            path = trusted.LEDGER if name == "ledger" else name
            (tmp_path / path).write_text(text, encoding="utf-8")
        trusted.git("add", ".")
        trusted.git("commit", "-qm", branch)
        return trusted.git("rev-parse", "HEAD")

    return commit


def diverge(commit, ours, main, base=ledger("a"), **both):
    commit("trunk", ledger=base, code="1\n")
    head = commit("topic", ledger=ours, own="own\n", **both)
    tip = commit(
        "trunk",
        ledger=main,
        theirs="theirs\n",
        **{k: v + "main\n" for k, v in both.items()},
    )
    trusted.git("update-ref", "refs/remotes/origin/main", tip)
    return head, tip


def test_added_lessons_merge_and_keep_the_decision(repo):
    head, tip = diverge(repo, ledger("a", "mine"), ledger("a", "main"))
    merge = recheck.join(head, tip)
    assert trusted.git("show", f"{merge}:{trusted.LEDGER}") + "\n" == ledger(
        "a", "main", "mine"
    )
    assert trusted.git("show", f"{merge}:own") == "own"
    assert trusted.git("show", f"{merge}:theirs") == "theirs"
    assert trusted.git("rev-list", "--parents", "-n1", merge).split()[1:] == [head, tip]
    assert trusted.lineage(merge) == [merge, head]
    # The same merge with any other content is a new change.
    trusted.git("checkout", "-q", merge)
    for path, text in (
        (trusted.LEDGER, ledger("a", "mine", "main")),
        ("own", "edited\n"),
    ):
        with open(path, "w", encoding="utf-8") as file:
            file.write(text)
        trusted.git("commit", "-qa", "--amend", "--no-edit")
        edited = trusted.git("rev-parse", "HEAD")
        assert trusted.lineage(edited) == [edited]
        trusted.git("checkout", "-q", merge)


@pytest.mark.parametrize(
    "ours, main",
    [
        (
            ledger("a", "mine", a="edited"),
            ledger("a", "main"),
        ),  # An old lesson changed.
        (ledger("mine"), ledger("a", "main")),  # An old lesson was removed.
        (ledger("a", "mine"), ledger("a", "main", a="edited")),
        (
            ledger("a", "same"),
            ledger("a", "same", same="other"),
        ),  # One name, two lessons.
        (ledger("a", "mine")[:-4] + "\n]\n", ledger("a", "main")),  # Not valid JSON.
    ],
)
def test_other_ledger_conflicts_need_a_person(ours, main):
    assert trusted.appended(ledger("a"), ours, main) is None


def test_a_second_conflict_needs_a_person(repo):
    head, tip = diverge(repo, ledger("a", "mine"), ledger("a", "main"), code="2\n")
    assert recheck.join(head, tip) is None


def test_the_sweep_pushes_the_merge_with_the_owners_token(monkeypatch):
    monkeypatch.setenv("MERGE_TOKEN", "owner")
    pr = dict(
        number=7,
        state="open",
        draft=False,
        mergeable=False,
        base=dict(ref="main", sha="b" * 40),
        head=dict(sha="a" * 40, ref="topic", repo=dict(full_name="org/repo")),
    )
    with (
        patch("recheck.api", return_value=pr),
        patch("recheck.git", return_value="c" * 40),
        patch("recheck.evidence", return_value=({}, {}, {})),
        patch("recheck.spending", return_value=[]),
        patch("recheck.join", return_value="d" * 40),
        patch("recheck.subprocess.run") as run,
    ):
        assert (
            recheck.recheck(7, "org/repo", "b" * 40, may_update=False) == recheck.TURN
        )
        run.assert_not_called()
        assert recheck.recheck(7, "org/repo", "b" * 40) == "updated"
        command = run.call_args.args[0]
        assert command[-2:] == [
            "https://github.com/org/repo.git",
            "d" * 40 + ":refs/heads/topic",
        ]
        assert run.call_args.kwargs["env"]["GH_TOKEN"] == "owner"
        assert not any("force" in part or part.startswith("+") for part in command)
        # The branch moved or GitHub refused both tokens. The next PR still gets its turn.
        run.side_effect = subprocess.CalledProcessError(1, "git", stderr=b"rejected")
        with pytest.raises(subprocess.CalledProcessError):
            recheck.recheck(7, "org/repo", "b" * 40)
