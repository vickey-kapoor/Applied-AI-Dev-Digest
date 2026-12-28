"""A failing new test blocks its own PR, not every other one."""

import subprocess

import pytest
from history import feedback, fingerprint, unmerged


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "test")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "test@example.com")

    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    git("init", "-q", "-b", "trunk")
    git("commit", "-q", "--allow-empty", "-m", "main")

    def commit(branch, start="trunk"):
        git("checkout", "-q", "-B", branch, start)
        git("commit", "-q", "--allow-empty", "-m", branch)
        return git("rev-parse", "HEAD")

    return commit


def record(pr, head, *names):
    return dict(
        pr=pr, head=head, gates={"G03": "FAIL"}, failed=[fingerprint(n) for n in names]
    )


def judge(records, base, cases, pr, candidate):
    elsewhere = unmerged(records, base, pr, candidate)
    return feedback(records, cases, pr, 3, elsewhere=elsewhere)["status"]


def test_two_prs_with_failed_new_tests_do_not_block_each_other(repo):
    first, second, third = repo("first"), repo("second"), repo("third")
    records = {"a": record(1, first, "one"), "b": record(2, second, "two")}
    assert judge(records, {}, {"one": "passed"}, 1, first) == "PASS"
    assert judge(records, {}, {"two": "passed"}, 2, second) == "PASS"
    assert judge(records, {}, {}, 3, third) == "PASS"
    # A test this PR does contain must pass, whoever saw it fail.
    assert judge(records, {}, {"one": "failure"}, 3, third) == "BLOCKED"


def test_a_failed_test_still_cannot_be_dropped_or_renamed(repo):
    first = repo("first")
    built_on_it = repo("next", "first")
    records = {"a": record(1, first, "one")}
    # Its own PR, even after the test was renamed.
    assert judge(records, {}, {"renamed": "passed"}, 1, built_on_it) == "BLOCKED"
    # A new PR that carries the same commits.
    assert judge(records, {}, {}, 9, built_on_it) == "BLOCKED"
    # A test that reached main.
    assert judge(records, {"one": "passed"}, {}, 9, repo("other")) == "BLOCKED"
    # Runs without a PR and unreadable history keep the strict rule.
    assert judge({"a": record(0, first, "one")}, {}, {}, 9, repo("other")) == "BLOCKED"
    assert judge(records, {}, {}, 0, repo("other")) == "BLOCKED"
    assert judge(records, {}, {}, 9, "f" * 40) == "BLOCKED"
    assert judge(None, {}, {}, 9, first) == "BLOCKED"
