"""Compare real git trees with a frozen harness and two new V2 corpora."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from contextlib import chdir

import measure


class ScopeInputs(unittest.TestCase):
    def test_scope_data_matches_without_replacing_existing_inputs(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            repo = root / "repo"
            repo.mkdir()

            def git(*args):
                return subprocess.check_output(["git", "-C", str(repo), *args])

            def commit(name):
                git("add", ".")
                git("-c", "user.email=test@example.org", "-c", "user.name=Test",
                    "commit", "-qm", name)
                return git("rev-parse", "HEAD").decode().strip()

            git("init", "-q")
            (repo / "evals").mkdir()
            (repo / "tests").mkdir()
            original = repo / "evals/dataset.json"
            original.write_bytes(b"[]")
            base = commit("baseline")
            original.write_bytes(b"[1]")
            names = ("evals/v2_scope_dataset.json", "evals/v2_scope_holdout.json",
                     "tests/test_new.py")
            for name in names:
                (repo / name).write_bytes(b"{}")
            (repo / "evals/new.py").write_bytes(b"untrusted")
            candidate = commit("additions")
            with chdir(repo):
                for revision in (base, candidate):
                    tree = root / revision
                    measure.materialize(tree, base, candidate, revision)
                    self.assertEqual((tree / "evals/dataset.json").read_bytes(), b"[]")
                    for name in names:
                        self.assertEqual((tree / name).read_bytes(), b"{}")
                    self.assertEqual((tree / "evals/new.py").exists(), revision == candidate)
