"""Prepare a main ledger that knows what the morning path delivered.

The current sender reads only data/digests.json. Before it is selected again,
copy the morning path's deliveries from digest-state into a new file, and put
that file on main through a reviewed pull request. This command works on the
local clone. It uses no network or credential and never edits the ledger itself.

Drain running morning jobs, because a new switch value does not stop them. Finish
earlier records (`python -m src.morning archive`) before changing the switch: the
workflow's archive job needs it to be `morning`. Then:

    git fetch origin main digest-state:refs/remotes/origin/digest-state
    python -m src.rollback_ledger --ledger data/digests.json
    python -m src.rollback_ledger --ledger data/digests.json --output merged.json

Exit codes: 0 complete, 1 refused, 2 complete but a person must check a day.
"""

import argparse
import json
import os
import subprocess
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from src.digest_archive import AUDIT, LEDGER, REQUIRED, _lines, ledger, sent_ids
from src.json_exporter import _entry_local_date
from src.ledger_merge import merge_rows

STATE_REF = "refs/remotes/origin/digest-state"


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        # Fail instead of fetching a missing object.
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        capture_output=True,
        timeout=60,
        check=True,
    ).stdout


def read_state(repo: Path, ref: str) -> tuple[str, dict[str, bytes]]:
    commit = _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
    return commit, {
        name: _git(repo, "cat-file", "blob", f"{commit}:{name}") for name in REQUIRED
    }


def _legacy_row(row: dict) -> dict:
    """Return the row exactly as the current sender's own export writes it.

    That sender knows an uncertain send by ``ambiguous_delivery`` and never
    offers the story again. Fields that only the archive uses stay behind.
    """
    day = _entry_local_date(row)
    run_at = datetime.fromisoformat(row["run_at"]).astimezone(timezone.utc)
    return {
        "date": day,
        "local_date": day,
        "run_at": run_at.isoformat().replace("+00:00", "Z"),
        "top_paper_id": row["top_paper_id"],
        "papers_fetched": row["papers_fetched"],
        "telegram_sent": row["telegram_sent"],
        "workflow_run_id": row["workflow_run_id"],
        "delivery_status": row["delivery_status"],
    }


def _morning_rows(files: dict[str, bytes]) -> list[dict]:
    """Return rows that may have reached the reader, checked against the audit."""
    sent_ids(files)  # Refuses a confirmed delivery that is missing from the ledger.
    rows = [
        row
        for row in ledger(files[LEDGER])
        if "canonical_event_id" in row
        and (row["telegram_sent"] or row.get("delivery_status") == "ambiguous_delivery")
    ]
    known = {(_entry_local_date(row), row["canonical_event_id"]) for row in rows}
    for event in _lines(files[AUDIT]):
        if (
            event["event_type"] == "ambiguous_delivery"
            and (event["day"], event.get("canonical_event_id")) not in known
        ):
            raise ValueError("Uncertain audit delivery missing from digest ledger")
    if any(not row.get("top_paper_id") for row in rows):
        raise ValueError("A morning delivery has no item identity")
    return [_legacy_row(row) for row in rows]


def build(current: bytes, files: dict[str, bytes]) -> tuple[bytes, dict]:
    """Return the merged ledger in the current sender's format, and a report."""
    data = json.loads(current)
    existing = ledger(current)
    morning = _morning_rows(files)
    rows, days = merge_rows(existing, morning)
    merged = (
        json.dumps({**data, "digests": rows}, indent=2, ensure_ascii=False).encode()
        if days["added"] or days["upgraded"]
        else current
    )
    result = ledger(merged)
    delivered = {row["top_paper_id"] for row in result if row["telegram_sent"]}
    required = {row["top_paper_id"] for row in morning if row["telegram_sent"]}
    if not required <= delivered:
        raise ValueError("The merged ledger would omit a morning delivery")
    return merged, {
        "ledger_sha256": sha256(current).hexdigest(),
        "output_sha256": sha256(merged).hexdigest(),
        "records": len(result),
        "added": days["added"],
        "upgraded": days["upgraded"],
        "already_present": sorted(days["unchanged"] + days["kept_existing"]),
        # Main must hold the change that makes the current sender skip these
        # stories. A person also checks Telegram for each day.
        "uncertain_days": sorted(
            _entry_local_date(row)
            for row in result
            if row.get("delivery_status") == "ambiguous_delivery"
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--state-ref", default=STATE_REF)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--output", type=Path, help="new file; omit for a preview")
    args = parser.parse_args(argv)
    try:
        commit, files = read_state(args.repo, args.state_ref)
        merged, report = build(args.ledger.read_bytes(), files)
        if args.output is not None:
            # Exclusive creation also protects the ledger from being overwritten.
            with args.output.open("xb") as target:
                target.write(merged)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as e:
        reason = str(e) if isinstance(e, ValueError) else type(e).__name__
        print(json.dumps({"status": "refused", "reason": reason}))
        return 1
    status = "preview" if args.output is None else "written"
    print(json.dumps({"status": status, "state_commit": commit, **report}, indent=2))
    return 2 if report["uncertain_days"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
