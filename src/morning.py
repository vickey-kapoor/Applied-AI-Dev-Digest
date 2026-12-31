"""Production morning path: collect, prepare, recover, deliver and archive.

Disabled unless DIGEST_ACTIVE_SENDER is exactly "morning". Only the archive stage
runs with any switch value, because it cannot send and a rollback still has to
finish earlier records. The Morning digest workflow runs it. Stage data has its own
namespace, while the daily claim is the same Redis record the current sender
uses, so both can never send on one day.

Only preparation can pay for model calls. It needs OPENAI_API_KEY and the approved
DIGEST_DAILY_MODEL_BUDGET_USD and DIGEST_MONTHLY_MODEL_BUDGET_USD. There are no
defaults: without both amounts nothing is spent and the stage reports
budget_refused. The recover stage can repeat a failed preparation, so it gets the
same key and amounts and shares the same spending record. No other stage does.

GitHub fixes the switch when a job starts, so changing it never stops a running
job. To roll back, pause every sender, drain running jobs, settle the archive, and
only then select the noon sender.

Change the source roster only between days. A repeated collection slot refuses a
source set that differs from the one it started with.
"""

import argparse
import json
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timezone
from functools import partial
from typing import NoReturn

from openai import OpenAI

from src.failure_notes import drain, note, show
from src.fetchers.expanded_registry import morning_adapters
from src.git_digest_archive import DigestArchive
from src.morning_archive import (
    LEGACY_LEDGER,
)
from src.morning_deliver import archive, deliver
from src.morning_prepare import MODEL_TIMEOUT_SECONDS, collect, prepare, recover
from src.morning_runtime import NAMESPACE as NAMESPACE
from src.morning_runtime import Runtime
from src.telegram_sender import send_telegram_message
from src.trial_share import apply_monthly_share

SWITCH = "DIGEST_ACTIVE_SENDER"
REPOSITORY = "vickey-kapoor/Applied-AI-Dev-Digest"

_HEALTHY = {
    "confirmed",
    "ready",
    "skipped",
    "existing",
    "busy",
    "no_action",
    "completed",
    "delivered",
    "already_delivered",
    "archived",
}


STAGES: dict[str, Callable[[Runtime], dict]] = {
    "collect": collect,
    "prepare": prepare,
    "recover": recover,
    "deliver": deliver,
    "archive": archive,
}


_MODEL = {"OPENAI_API_KEY"}
_TELEGRAM = {"TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"}
_RELEASES = {"DIGEST_GITHUB_RELEASES_TOKEN", "SHADOW_GITHUB_RELEASES_TOKEN"}
# Redis credentials are left out, because every stage needs them.
_NEEDED: dict[str, set[str]] = {
    "collect": _RELEASES,
    "prepare": _MODEL,
    "recover": _MODEL,
    "deliver": _TELEGRAM,
    "archive": set(),
}
_PAID_STAGES = {"prepare", "recover"}


def _not_for_repair() -> NoReturn:
    raise RuntimeError("Archive repair cannot fetch, call a model or send")


def _not_paid() -> NoReturn:
    raise RuntimeError("Only preparation can call a model")


def run(stage: str, runtime: Runtime) -> dict:
    """Refuse before any storage, network or model access unless switched on."""
    if stage == "archive":
        # Take away every factory that could send or spend, whatever the switch.
        runtime = replace(
            runtime,
            transport=_not_for_repair,
            model_client=_not_for_repair,
            sources=_not_for_repair,
        )
    elif not runtime.active():
        return {"stage": stage, "status": "sender_inactive"}
    elif stage not in _PAID_STAGES:
        runtime = replace(runtime, model_client=_not_paid)
    if runtime.trusted is not True:
        return {"stage": stage, "status": "untrusted_invocation"}
    unexpected = sorted(runtime.credentials - _NEEDED[stage])
    if unexpected:
        return {"stage": stage, "status": "unexpected_credentials", "names": unexpected}
    return {"stage": stage, **STAGES[stage](runtime)}


def healthy(report: Mapping) -> bool:
    return (
        report["status"] in _HEALTHY
        and report.get("archive_settled", True) is True
        and report.get("claim_update_confirmed", True) is True
    )


def _trusted(env: Mapping[str, str]) -> bool:
    return (
        env.get("GITHUB_REPOSITORY") == REPOSITORY
        and env.get("GITHUB_REF") == "refs/heads/main"
        and env.get("GITHUB_EVENT_NAME") in ("schedule", "workflow_dispatch")
        and bool(env.get("GITHUB_RUN_ID"))
    )


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "")
    if not value.strip():
        raise KeyError(name)
    return value


def from_environment(env: Mapping[str, str]) -> Runtime:
    """Read each credential only when the stage that owns it needs it."""
    return Runtime(
        clock=lambda: datetime.now(timezone.utc),
        read_switch=lambda: env.get(SWITCH),
        trusted=_trusted(env),
        run_id=env.get("GITHUB_RUN_ID", ""),
        credentials=frozenset(
            name for name in _MODEL | _TELEGRAM | _RELEASES if env.get(name)
        ),
        archive=DigestArchive(f"https://github.com/{REPOSITORY}"),
        legacy_ledger=LEGACY_LEDGER,
        sources=morning_adapters,
        model_client=lambda: OpenAI(
            api_key=_required(env, "OPENAI_API_KEY"),
            max_retries=0,
            timeout=MODEL_TIMEOUT_SECONDS,
        ),
        transport=lambda: partial(
            send_telegram_message,
            _required(env, "TELEGRAM_BOT_TOKEN"),
            _required(env, "TELEGRAM_CHAT_ID"),
        ),
    )


def main(argv: list[str] | None = None, env: Mapping[str, str] = os.environ) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=STAGES)
    stage = parser.parse_args(argv).stage
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    drain()
    try:
        runtime = from_environment(env)
        apply_monthly_share(runtime.now(), trial=False)
        report = run(stage, runtime)
    except Exception as error:
        note(error)
        report = {"stage": stage, "status": "unavailable"}
    finally:
        logging.disable(previous)
    show()
    print(json.dumps(report, sort_keys=True))
    if "GITHUB_OUTPUT" in env:
        # A later step names this outcome in an alert to the owner.
        with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print(f"status={report['status']}", file=output)
    return 0 if healthy(report) else 1


if __name__ == "__main__":
    raise SystemExit(main())
