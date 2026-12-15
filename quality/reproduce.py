"""Replay a trusted regression file across known historical revisions, offline."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from measure import cases, digest, git, snapshot
from plan import ROOT


def reproduce(revision):
    sha = git("rev-parse", "--verify", revision + "^{commit}")
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        snapshot(work, sha, "src")
        (work / "test_memory.py").write_bytes((ROOT / "replay.py").read_bytes())
        cmd = ["-m", "pytest", "-q", "--junitxml=cases.xml", "test_memory.py"]
        proc = subprocess.run([sys.executable, *cmd], cwd=tmp, capture_output=True, timeout=60,
                              env={"PATH": os.environ["PATH"], "HOME": tmp})
        rows = cases(work / "cases.xml")
        if not rows or proc.returncode not in (0, 1) or set(rows.values()) - {"passed", "failure"}:
            raise RuntimeError("Historical reproduction unavailable")
        return {"sha": sha, "cases": rows, "command": cmd, "test_sha256": digest(ROOT / "replay.py")}


if __name__ == "__main__":
    print(json.dumps([reproduce(rev) for rev in sys.argv[1:]], indent=2))
