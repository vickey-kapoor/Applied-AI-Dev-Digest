"""Run before editing to surface the checks earlier failures require."""
import json
import sys
from fnmatch import fnmatchcase
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# The owner's list has its own file, so other merge settings can change without them.
POLICY = {**json.loads((ROOT / "policy.json").read_text()), "cost": json.loads((ROOT / "owner_files.json").read_text())}
LESSONS = json.loads((ROOT / "lessons.json").read_text())


def plan(paths):
    def touches(patterns):
        return any(fnmatchcase(path, pattern) for path in paths for pattern in patterns)

    areas = [name for name, patterns in POLICY["areas"].items() if touches(patterns)]
    # All lessons run. Relevance only affects the pre-work checklist.
    # Changed lines can also affect cost. The report checks those from the diff.
    return {"areas": areas, "owner_review": touches(POLICY["cost"]),
            "prior_failures": [row for row in LESSONS if not paths or row["area"] in areas]}


if __name__ == "__main__":
    from history import previous

    checklist = plan(sys.argv[1:])
    records = previous()
    checklist["archive"] = "available" if records is not None else "unavailable"
    checklist["prior_failed_runs"] = [
        {"path": name, "pr": r["pr"], "head": r["head"], "cases": len(r["failed"])}
        for name, r in (records or {}).items() if r["failed"] or "FAIL" in r["gates"].values()
    ]
    print(json.dumps(checklist, indent=2))
