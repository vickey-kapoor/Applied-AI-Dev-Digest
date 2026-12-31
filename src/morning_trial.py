"""Trial mornings: collect and prepare a real brief that nobody receives.

Runs while the noon sender is still selected, to show what the 07:30 digest would
have been. The Morning trial workflow gives it the rehearsal database, so it cannot
reach the live delivery claims, and no Telegram or repository write credential. It
never records a day in the archive.

It is off unless DIGEST_MORNING_TRIAL is `on` and the morning sender is not
selected. Preparation makes paid model calls under the same daily cap. Its spending
record is in the rehearsal database, so src/trial_share.py splits the monthly limit
between trials and the live digest.
"""

import argparse
import json
import logging
import os
from collections.abc import Mapping
from dataclasses import replace
from typing import NoReturn

from src.failure_notes import drain, note, show
from src.kv_client import kv_get_raw
from src.morning import _NEEDED, SWITCH, from_environment, healthy
from src.morning_prepare import collect, prepare, recover
from src.morning_runtime import ACTIVE, TRIAL_NAMESPACE, Runtime, today
from src.preparation_state import read_preparation
from src.shadow_redis_readiness import SHADOW_IDENTITY_KEY
from src.trial_share import apply_monthly_share, trial_month

TRIAL_SWITCH = "DIGEST_MORNING_TRIAL"
IDENTITY = "SHADOW_REDIS_EXPECTED_IDENTITY"
STAGES = {"collect": collect, "prepare": prepare, "recover": recover}


def _never_sends() -> NoReturn:
    raise RuntimeError("A trial morning cannot send")


def _is_rehearsal_store(expected: str) -> bool:
    """The marker exists only in the rehearsal database."""
    return bool(expected) and kv_get_raw(SHADOW_IDENTITY_KEY) == expected


def _brief(runtime: Runtime) -> dict:
    """Return the message of a ready day for review, and what the day cost."""
    prepared = read_preparation(runtime.namespace, today(runtime.now()))
    if prepared is None:
        return {}
    shown = {"usage": prepared.get("usage")}
    if prepared["status"] == "ready":
        shown["brief"] = prepared["payload"]
    return shown


def run(stage: str, runtime: Runtime, env: Mapping[str, str]) -> dict:
    """Refuse before any storage, network or model access unless switched on."""
    if env.get(TRIAL_SWITCH) != "on" or env.get(SWITCH) == ACTIVE:
        return {"stage": stage, "status": "trial_inactive"}
    if not trial_month(runtime.now()):
        # Later months belong to the live digest alone. See src/trial_share.py.
        return {"stage": stage, "status": "trial_month_closed"}
    if runtime.trusted is not True:
        return {"stage": stage, "status": "untrusted_invocation"}
    unexpected = sorted(runtime.credentials - _NEEDED[stage])
    if unexpected:
        return {"stage": stage, "status": "unexpected_credentials", "names": unexpected}
    if not _is_rehearsal_store(env.get(IDENTITY, "").strip()):
        return {"stage": stage, "status": "not_the_rehearsal_store"}
    runtime = replace(runtime, namespace=TRIAL_NAMESPACE, transport=_never_sends)
    report = {"stage": stage, **STAGES[stage](runtime)}
    return report if stage == "collect" else {**report, **_brief(runtime)}


def main(argv: list[str] | None = None, env: Mapping[str, str] = os.environ) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=STAGES)
    stage = parser.parse_args(argv).stage
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    drain()
    try:
        runtime = from_environment(env)
        apply_monthly_share(runtime.now(), trial=True)
        report = run(stage, runtime, env)
    except Exception as error:
        note(error)
        report = {
            "stage": stage,
            "status": "unavailable",
            "error": type(error).__name__,
        }
    finally:
        logging.disable(previous)
    show()
    brief = report.pop("brief", None)
    print(json.dumps(report, sort_keys=True))
    if brief is not None:
        print(f"\n--- The brief this morning would have sent ---\n{brief}")
    return 0 if healthy(report) else 1


if __name__ == "__main__":
    raise SystemExit(main())
