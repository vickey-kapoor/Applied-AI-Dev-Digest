import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import archive


class ArchiveTests(unittest.TestCase):
    def test_only_bound_summary_reaches_archive(self):
        sha = "a" * 40
        repo = "sample/example"
        run = dict(id=1001, run_attempt=1, head_repository={"full_name": repo}, head_sha=sha,
                   path=".github/workflows/quality.yml", event="pull_request",
                   pull_requests=[{"number": 9}], updated_at="2026-12-15T00:00:00Z")
        report = dict.fromkeys(["base", "candidate", "tree", "head"], sha)
        report.update(repo=repo, run=1001, attempt=1, pr=9, policy=1, counts=[], coverage=[],
                      hashes={}, inputs={}, failed=["secret"], red_to_green=[], metrics={},
                      gates={f"G0{i}": "BLOCKED" for i in range(1, 9)})
        artifact = dict(id=101, size_in_bytes=500, name=f"quality-evidence-{sha}-1")
        with tempfile.TemporaryDirectory() as tmp, patch.object(archive, "api", return_value={
                "artifacts": [artifact]}), patch("subprocess.run") as write, patch(
                "subprocess.check_output") as download:
            event = Path(tmp) / "event.json"
            event.write_text(json.dumps({"workflow_run": run}))
            for pr in (9, 10):
                stream = io.BytesIO()
                with zipfile.ZipFile(stream, "w") as z:
                    z.writestr("decision.json", json.dumps(dict(report, pr=pr)))
                    z.writestr("../../ignored", "never extract")
                download.return_value = stream.getvalue()
                with patch.dict(os.environ, GITHUB_EVENT_PATH=str(event), GITHUB_REPOSITORY=repo):
                    if pr == 9:
                        archive.main()
                    else:
                        with self.assertRaises(ValueError):
                            archive.main()
            write.assert_called_once()
            self.assertTrue(write.call_args.args[0][-1].endswith("/runs/1001-1.json"))
            body = json.loads(write.call_args.kwargs["input"])
            self.assertEqual(body["branch"], "quality-evidence")
            self.assertNotIn("sha", body)

    def test_dispatched_receipt_survives_a_later_push(self):
        sha, repo = "a" * 40, "sample/example"
        run = dict(id=1001, run_attempt=1, head_repository={"full_name": repo}, head_sha=sha,
                   path=".github/workflows/quality.yml", event="workflow_dispatch", head_branch="topic",
                   pull_requests=[], updated_at="2026-12-15T00:00:00Z")
        report = dict.fromkeys(["base", "candidate", "tree", "head"], sha)
        report.update(repo=repo, run=1001, attempt=1, pr=9, policy=1, counts=[], coverage=[],
                      hashes={}, inputs={}, failed=["case"], red_to_green=[], metrics={},
                      gates={f"G0{i}": "FAIL" for i in range(1, 9)})
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as z:
            z.writestr("decision.json", json.dumps(report))
        artifact = dict(id=101, size_in_bytes=500, name=f"quality-evidence-{sha}-1")
        for branch, accepted in (("topic", True), ("other", False)):
            pull = dict(head=dict(sha="b" * 40, ref=branch))
            with patch.object(archive, "api", side_effect=[{"artifacts": [artifact]}, pull]), patch(
                    "subprocess.check_output", return_value=stream.getvalue()):
                if accepted:
                    self.assertEqual(archive.load(run, repo)[1]["head"], sha)
                else:
                    with self.assertRaises(ValueError):
                        archive.load(run, repo)
