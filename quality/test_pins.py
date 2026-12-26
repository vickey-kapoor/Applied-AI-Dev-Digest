"""Version-only updates and carried-forward decisions, on real git history."""

import json
import os
import subprocess
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

import pins
import reviews

OLD, NEW = "a" * 40, "b" * 40


def diff(path, *lines):
    return "\n".join([f"diff --git a/{path} b/{path}", "--- a/x", "+++ b/x", "@@ -1 +1 @@", *lines])


class Pins(unittest.TestCase):
    def test_only_exact_pins_reach_the_audit(self):
        self.assertEqual(pins.pinned("# note\n\nopenai==3.74.1\npytest-mock==3.17.0\n"), ["openai", "pytest-mock"])
        for bad in ("", "openai", "openai>=3", "openai==3.*", "-r other.txt", "--index-url https://x.test",
                    "openai @ https://x.test/a.whl", "openai==3 ; python_version>'3'", "a==1\nA==2",
                    "a==1 --hash=sha256:00"):
            with self.assertRaises(ValueError, msg=bad):
                pins.pinned(bad)

    def test_audit_covers_the_whole_resolved_graph(self):
        rows = [dict(metadata=dict(name=name, version="1.0")) for name in ("openai", "httpx")]
        self.assertEqual(pins.resolved(dict(install=rows)), "httpx==1.0\nopenai==1.0\n")
        with self.assertRaises(ValueError):
            pins.resolved(dict(install=[]))

    def test_version_only(self):
        flow = ".github/workflows/ci.yml"
        good = [diff("requirements.txt", "-openai==3.67.0", "+openai==3.74.1"),
                diff(flow, f"-      - uses: actions/checkout@{OLD} # v7", f"+      - uses: actions/checkout@{NEW} # v8")]
        self.assertTrue(pins.bumps_only("\n".join(good)))
        for bad in ("", diff("requirements.txt", "+extra==1.0"),
                    diff("requirements.txt", "-openai==3.67.0", "+0penai==3.67.0"),
                    diff("src/a.py", "-a==1", "+a==2"),
                    diff(flow, f"-      - uses: actions/checkout@{OLD}", f"+      - uses: evil/checkout@{NEW}"),
                    diff(flow, f"-      - uses: actions/checkout@{OLD}", "+      - uses: actions/checkout@main"),
                    good[0] + "\n" + diff(flow, "+        run: echo")):
            self.assertFalse(pins.bumps_only(bad), bad)


class Lineage(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name)
        identity = {f"GIT_{who}_{key}": value for who in ("AUTHOR", "COMMITTER")
                    for key, value in (("NAME", "Test"), ("EMAIL", "test@example.org"))}
        self.env = {**os.environ, **identity}
        self.git("init", "-q", "-b", "trunk")
        self.write("one", "requirements.txt", "openai==3.67.0\n")
        self.git("checkout", "-qb", "topic")
        self.own = self.write("own", "requirements.txt", "openai==3.74.1\n")
        self.git("checkout", "-q", "trunk")
        self.main = self.write("main", "other.txt", "main")
        self.git("update-ref", "refs/remotes/origin/main", self.main)
        self.git("checkout", "-q", "topic")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], env=self.env, text=True,
                                       stderr=subprocess.DEVNULL).strip()

    def write(self, message, name, text):
        (self.repo / name).write_text(text)
        self.git("add", ".")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def lineage(self, head):
        with chdir(self.repo):
            return reviews.lineage(head)

    def test_only_a_clean_merge_of_main_carries_a_decision(self):
        self.assertEqual(self.lineage(self.own), [self.own])
        self.git("merge", "-q", "--no-edit", self.main)
        merged = self.git("rev-parse", "HEAD")
        self.assertEqual(self.lineage(merged), [merged, self.own])
        # A merge that also smuggles in an edit is a new change.
        (self.repo / "other.txt").write_text("edited")
        self.git("add", ".")
        self.git("commit", "-q", "--amend", "--no-edit")
        edited = self.git("rev-parse", "HEAD")
        self.assertEqual(self.lineage(edited), [edited])
        # So is a merge of anything that is not on main.
        self.git("reset", "-q", "--hard", self.own)
        self.git("checkout", "-qb", "side", "trunk")
        side = self.write("side", "side.txt", "side")
        self.git("checkout", "-q", "topic")
        self.git("merge", "-q", "--no-edit", side)
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(self.lineage(head), [head])
        self.assertEqual(self.lineage("f" * 40), ["f" * 40])

    @patch("reviews.threads_clear", return_value=True)
    def test_dismissed_review_is_not_revived_by_a_merge(self, clear):
        old, new = "a" * 40, "b" * 40
        state = json.dumps(dict(code_review=dict(commit_sha=old, status="completed", has_unresolved_findings=False)))
        summary = dict(id=1, updated_at="now", html_url="review",
                       user=dict(login=reviews.BOT, type="Bot", id=199175422),
                       body=f"{reviews.SUMMARY}\n<!-- codex-review-state:v1 {state} -->")
        pr = dict(number=7, head=dict(sha=new))
        with patch("reviews.lineage", return_value=[new, old]):
            self.assertEqual(reviews.decision(pr, {}, [summary])[0], "PASS")
            for commit, expected in ((old, "BLOCKED"), (new, "BLOCKED"), ("c" * 40, "PASS")):
                dismissed = {reviews.BOT: dict(state="DISMISSED", commit_id=commit)}
                self.assertEqual(reviews.decision(pr, dismissed, [summary])[0], expected)
        with patch("reviews.lineage", return_value=[new]):
            self.assertEqual(reviews.decision(pr, {}, [summary])[0], "BLOCKED")

    def test_dependabot_versions_need_no_review(self):
        base = self.git("merge-base", "trunk", self.own)
        pr = dict(user=dict(type="Bot", id=reviews.DEPENDABOT), head=dict(sha=self.own))
        commit = dict(sha=self.own, author=dict(id=reviews.DEPENDABOT), commit=dict(verification=dict(verified=True)))

        def check(pr, commits):
            with chdir(self.repo):
                return reviews.version_update(pr, base, commits)

        self.assertTrue(check(pr, [commit]))
        self.assertFalse(check(pr, []))
        self.assertFalse(check(dict(pr, user=dict(type="User", id=1)), [commit]))
        self.assertFalse(check(pr, [commit, dict(commit, sha="c" * 40, author=dict(id=1))]))
        self.assertFalse(check(pr, [dict(commit, commit=dict(verification=dict(verified=False)))]))
        head = self.write("code", "evil.py", "x")
        self.assertFalse(check(dict(pr, head=dict(sha=head)), [commit, dict(commit, sha=head)]))


if __name__ == "__main__":
    unittest.main()
