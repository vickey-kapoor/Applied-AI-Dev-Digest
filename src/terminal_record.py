"""Exit 0 only if this run recorded a delivered or uncertain send.

main.py exits nonzero when a message may be out but something afterwards went
wrong. The workflow asks here whether that outcome is in the ledger, so it can
publish the record before failing the run. This never sends and never touches
the delivery claim. Anything unreadable raises, which also exits nonzero.
"""

import os
import sys

from src.json_exporter import load_json


def recorded(run_id: str) -> bool:
    return bool(run_id) and any(
        entry.get("workflow_run_id") == run_id
        and (
            entry.get("telegram_sent") is True
            or entry.get("delivery_status") in ("delivered", "ambiguous_delivery")
        )
        for entry in load_json("digests.json").get("digests", [])
    )


if __name__ == "__main__":
    sys.exit(0 if recorded(os.getenv("GITHUB_RUN_ID", "")) else 1)
