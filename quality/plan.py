"""Run before editing to surface the checks earlier failures require."""
import json
import sys
from fnmatch import fnmatchcase
from pathlib import Path

ROOT = Path(__file__).resolve().parent
POLICY = json.loads((ROOT / "policy.json").read_text())
LESSONS = json.loads((ROOT / "lessons.json").read_text())


def plan(paths):
    def touches(patterns):
        return any(fnmatchcase(path, pattern) for path in paths for pattern in patterns)

    areas = [name for name, patterns in POLICY["areas"].items() if touches(patterns)]
    # All lessons run. Relevance only affects the pre-work checklist.
    return {"areas": areas, "owner_review": touches(POLICY["protected"]) or not areas,
            "prior_failures": [row for row in LESSONS if not paths or row["area"] in areas]}


if __name__ == "__main__":
    print(json.dumps(plan(sys.argv[1:]), indent=2))
