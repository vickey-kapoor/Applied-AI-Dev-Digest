"""Prepare with reviewed V2 replies. Never construct a live model client."""

from collections.abc import Mapping
from datetime import datetime, time, timedelta
from types import SimpleNamespace
import json

from src.collection_runner import SourceAdapter
from src.collection_schedule import expected_collection_slots
from src.daily_snapshot import _LOOKBACK
from src.editorial_scope import VERSION, VERIFIER_VERSION
from src.editorial_model import assess_editorial_pool
from src.brief_model import draft_candidate
from src.fetchers.blog_adapter import curated_blog_adapters
from src.phase4_schedule import instant, TIMES, CT
from src.preparation_stage import run_preparation
from src.recovery_decision import Preparation, Delivery
from src.recovery_lease import claim_recovery, release_recovery
from src.shadow_collection import SHADOW_NAMESPACE as NS
from src.shadow_recovery import ShadowRecoveryAdapters, run_shadow_recovery
from src.shadow_recovery_dispatch import _state


def _client(response):
    message = SimpleNamespace(
        content=json.dumps(response, allow_nan=False), refusal=None
    )
    reply = SimpleNamespace(
        choices=[SimpleNamespace(finish_reason="stop", message=message)], usage=None
    )
    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: reply))
    )


def recorded_adapters(rows: dict):
    def assess(pool):
        items = [
            dict(rows[item.revision]["assessment"], index=i)
            for i, item in enumerate(pool)
        ]
        return assess_editorial_pool(_client({"assessments": items}), pool, v2=True)

    def draft(source):
        return draft_candidate(_client(rows[source.revision]["draft"]), source, v2=True)

    return assess, draft


def prepare(
    stage: str,
    cutoff: datetime,
    rows: dict,
    history: frozenset[str],
    clock,
    *,
    adapters: Mapping[str, SourceAdapter] | None = None,
) -> dict:
    day = cutoff.astimezone(CT).date()
    slots = expected_collection_slots(cutoff - _LOOKBACK, cutoff, TIMES["collect"])
    sources = curated_blog_adapters() if adapters is None else adapters
    if not sources:
        raise ValueError("Collection source registry is empty")

    def state(namespace, current_day):
        return _state(
            namespace,
            current_day,
            delivery=Delivery.PENDING,
            slot=slots[-1],
            prepare_cutoff=cutoff,
            sources=sources,
            now=clock(),
        )

    assess, draft = recorded_adapters(rows)

    def run(duration):
        return run_preparation(
            NS,
            cutoff,
            collection_slots=slots,
            expected_sources=tuple(sources),
            policy_version=VERSION,
            verifier_version=VERIFIER_VERSION,
            lease_for=duration,
            clock=clock,
            read_delivered_identities=lambda _: history,
            assess=assess,
            draft=draft,
        )

    current = state(NS, day)
    if current.archive_pending or current.delivery not in (
        Delivery.PENDING,
        Delivery.SKIPPED,
    ):
        return {"status": "held"}
    if current.preparation == Preparation.READY:
        return {"status": "existing"}
    if stage == "process":
        result = run(timedelta(minutes=10))
        return {"status": result.status, "reason": result.reason}

    def retry(namespace, current_day, lease):
        remaining = lease.expires_at - clock()
        return remaining > timedelta(0) and run(remaining).status in (
            "ready",
            "skipped",
        )

    # A new fetch after 05:00 cannot repair the immutable evidence window.
    report = run_shadow_recovery(
        NS,
        window_start=instant(day, time(6, 30)),
        cutoff=instant(day, time(7, 30)),
        lease_for=timedelta(minutes=5),
        adapters=ShadowRecoveryAdapters(
            state, claim_recovery, release_recovery, lambda *_: False, retry, clock
        ),
    )
    return {"status": report.outcome, "action": report.action}
