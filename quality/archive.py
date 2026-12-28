"""Run only on the default branch. Create a new JSON receipt without extracting files."""
import hashlib
import io
import json
import os
import re
import subprocess
import zipfile
from base64 import b64encode
from pathlib import Path

from correction import check_bundle
from history import receipt
from trusted import api


def check_docs_bundle(report, bundle):
    """Bind both static comparisons and the independent CI test record."""
    from docs_report import validate_inputs

    payloads = []
    for name in ("base.json", "candidate.json", "tests.json"):
        info, = [item for item in bundle.infolist() if item.filename == name]
        if info.file_size > 5_000_000:
            raise ValueError("Oversize documentation measurement")
        raw = bundle.read(info)
        if hashlib.sha256(raw).hexdigest() != report["inputs"].get(name):
            raise ValueError("Documentation input digest mismatch")
        payloads.append(json.loads(raw))
    validate_inputs(report, *payloads)


def load(run, repo):
    """Read and bind one run's evidence. Raises on any identity mismatch."""
    if (run["head_repository"]["full_name"] != repo or run["path"] != ".github/workflows/quality.yml"
            or run["event"] not in ("pull_request", "push", "workflow_dispatch")):
        raise ValueError("Unexpected workflow")
    number, attempt = int(run["id"]), int(run["run_attempt"])
    artifacts = api(f"/actions/runs/{number}/artifacts?per_page=100")["artifacts"]
    artifact, = [a for a in artifacts if re.fullmatch(
        rf"quality-evidence-[a-f0-9]{{40}}-{attempt}", a["name"])]
    if artifact["size_in_bytes"] > 5_000_000:
        raise ValueError("Oversize artifact")
    ident = int(artifact["id"])
    data = subprocess.check_output(["gh", "api", f"repos/{repo}/actions/artifacts/{ident}/zip"])
    with zipfile.ZipFile(io.BytesIO(data)) as bundle:
        info, = [f for f in bundle.infolist() if f.filename == "decision.json"]
        if info.file_size > 1_000_000:
            raise ValueError("Oversize decision")
        report = json.loads(bundle.read(info))
        check_bundle(report, bundle)
        if report.get("path") == "docs":
            if run["event"] != "pull_request":
                raise ValueError("Documentation evidence requires a pull request")
            check_docs_bundle(report, bundle)
    record = receipt(report)
    if (report["repo"] != repo or report["head"] != run["head_sha"]
            or str(report["run"]) != str(number) or int(report["attempt"]) != attempt
            or artifact["name"] != f"quality-evidence-{record['candidate']}-{attempt}"):
        raise ValueError("Artifact identity mismatch")
    if run["event"] == "pull_request":
        if record["pr"] not in [p["number"] for p in run["pull_requests"]]:
            raise ValueError("PR mismatch")
    elif run["event"] == "workflow_dispatch":
        # The PR may have moved on. Keep its receipt anyway. The controller
        # checks the live base, head and merge commit before any success.
        if api(f"/pulls/{record['pr']}")["head"]["ref"] != run["head_branch"]:
            raise ValueError("PR mismatch")
    elif record["pr"] or run["head_branch"] != "main":
        raise ValueError("Unexpected push")
    record.update(run=number, attempt=attempt, artifact=ident, created_at=run["updated_at"])
    return report, record


def main():
    run = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["workflow_run"]
    repo = os.environ["GITHUB_REPOSITORY"]
    report, record = load(run, repo)
    number, attempt = record["run"], record["attempt"]
    payload = json.dumps(record, allow_nan=False, sort_keys=True, indent=2).encode()
    # Omitting an existing file SHA prevents overwriting a previous receipt.
    body = {"branch": "quality-evidence", "message": f"Archive advisory run {number}-{attempt}",
            "content": b64encode(payload).decode()}
    subprocess.run(["gh", "api", "--method", "PUT", "--input", "-",
                    f"repos/{repo}/contents/runs/{number}-{attempt}.json"],
                   input=json.dumps(body).encode(), check=True, stdout=subprocess.DEVNULL)

    if run["event"] == "workflow_dispatch" or run["event"] == "pull_request" and any(
            p["number"] == record["pr"] and p.get("base", {}).get("ref") == "main"
            for p in run["pull_requests"]):
        # Archive every attempt, but never publish over a newer attempt.
        if api(f"/actions/runs/{number}")["run_attempt"] != attempt:
            return
        from enforce import enforce
        mode = "merge" if api("")["allow_auto_merge"] else "check"
        enforce(report, record, run, repo, mode)


if __name__ == "__main__":
    main()
