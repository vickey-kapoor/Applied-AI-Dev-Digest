"""Replay the integrated digest stages locally with versioned fixtures."""

import argparse
import json
import logging
import socket
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from openai import OpenAI

from src import (
    brief_model,
    collect_digest,
    collection_runner,
    editorial_model,
    kv_client,
    source_collection,
)
from src.collection_store import read_revision
from src.daily_snapshot import read_snapshot
from src.delivery_preflight import evaluate_shadow_delivery
from src.preparation_state import read_preparation
from src.preparation_stage import run_preparation

_START = datetime(2026, 12, 15, 10, tzinfo=timezone.utc)
_CUTOFF = _START + timedelta(hours=1)
_PREFLIGHT_AT = _CUTOFF + timedelta(hours=2, minutes=30)
_SCENARIOS = ("ready", "quiet", "outage", "previously-delivered")
_FIXTURE = (
    Path(__file__).resolve().parents[1] / "tests/fixtures/shadow_rehearsal_v1.json"
)
_NAMESPACE = "offline-shadow-rehearsal"
_VERSION = "shadow-v1"


class _MemoryRedis:
    """Implement only the Redis commands that these fixtures exercise."""

    def __init__(self):
        self.values: dict[str, str] = {}

    def request(self, method, path, body):
        if method != "POST" or path != "/":
            raise AssertionError("Unexpected Redis request")
        if body[0] == "GET":
            return {"result": self.values.get(body[1])}
        if body[0] == "SET" and "NX" in body[3:]:
            _, key, value, *_ = body
            if key in self.values:
                return {"result": None}
            self.values[key] = value
            return {"result": "OK"}
        if (
            body[0] == "EVAL"
            and body[1]
            in (kv_client._LUA_COMPARE_AND_SET, kv_client._LUA_COMPARE_AND_SET_KEEP_TTL)
            and body[2] == "1"
        ):
            _, _, _, key, expected, value, *_ = body
            if self.values.get(key) != expected:
                return {"result": None}
            self.values[key] = value
            return {"result": "OK"}
        raise AssertionError("Unexpected Redis command")


def _reply(body: dict) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="stop", message=SimpleNamespace(content=json.dumps(body))
            )
        ]
    )


def _run(scenario: str, source: dict, delivered_event_ids: list[str]) -> dict:
    def fetch_feed(_window_start, _cursor):
        if scenario == "outage":
            raise OSError("Simulated source outage")
        items = (
            (source_collection.SourceItem(source["url"], _START, source["event_id"]),)
            if scenario in {"ready", "previously-delivered"}
            else ()
        )
        return source_collection.SourcePage(items, None)

    def deny_transport(*args, **kwargs):
        raise RuntimeError("Network access is disabled during the offline rehearsal")

    with (
        patch.object(socket, "getaddrinfo", side_effect=deny_transport) as dns,
        patch.object(socket.socket, "connect", side_effect=deny_transport) as connect,
        patch.object(
            socket.socket, "connect_ex", side_effect=deny_transport
        ) as connect_ex,
        patch.object(kv_client, "_kv_request", _MemoryRedis().request),
        patch.object(collection_runner, "_now", return_value=_START),
        patch.object(
            source_collection,
            "fetch_article_with_provenance",
            return_value=(source["text"], "direct"),
        ),
        patch.object(
            editorial_model,
            "call_json",
            return_value=_reply({"assessments": [source["assessment"]]}),
        ) as ranking,
        patch.object(
            brief_model, "call_json", return_value=_reply(source["draft"])
        ) as drafting,
    ):
        collect_digest.collect_digest(
            _NAMESPACE, _START, adapters={"fixture-source": fetch_feed}
        )
        mock_client = Mock(spec=OpenAI)
        outcome = run_preparation(
            _NAMESPACE,
            _CUTOFF,
            collection_slots=[_START],
            expected_sources=["fixture-source"],
            policy_version=_VERSION,
            verifier_version=_VERSION,
            lease_for=timedelta(minutes=10),
            clock=lambda: _CUTOFF,
            assess=partial(editorial_model.assess_editorial_pool, mock_client),
            draft=partial(brief_model.draft_candidate, mock_client),
            read_delivered_identities=lambda _: delivered_event_ids,
        )
        day = _CUTOFF.astimezone(ZoneInfo("America/Chicago")).date()
        snapshot = read_snapshot(_NAMESPACE, day)
        state = read_preparation(_NAMESPACE, day)
        if snapshot is None or state is None:
            raise RuntimeError("Could not read the saved fixture preparation")
        coverage = snapshot["inputs"]["coverage"]

        revisions = {
            revision: read_revision(_NAMESPACE, revision)
            for revision in snapshot["inputs"]["revisions"]
        }
        preflight = evaluate_shadow_delivery(
            _PREFLIGHT_AT,
            verifier_version=_VERSION,
            preparations={day: state},
            snapshots={day: snapshot},
            revisions=revisions,
        )
        if any(transport.called for transport in (dns, connect, connect_ex)):
            raise RuntimeError("A rehearsal stage attempted network access")
        return {
            "source_status": coverage["fixture-source"],
            "preparation": outcome.status,
            "reason": outcome.reason,
            "delivery_refusal": preflight.refusal.value if preflight.refusal else None,
            "mock_model_calls": ranking.call_count + drafting.call_count,
            "candidates": len(revisions),
        }


def run_rehearsal(scenario: str) -> dict:
    """Run one offline fixture and verify its expected metadata-only outcome."""
    if scenario not in _SCENARIOS:
        raise ValueError(f"Unknown rehearsal scenario {scenario!r}")
    fixtures = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    delivered = fixtures["delivered_event_ids"]
    if scenario != "previously-delivered":
        delivered = [
            event for event in delivered if event != fixtures["source"]["event_id"]
        ]
    outcome = _run(scenario, fixtures["source"], delivered)
    if outcome != fixtures["expected"][scenario]:
        raise RuntimeError(f"Unexpected {scenario} rehearsal outcome: {outcome}")
    return outcome


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=_SCENARIOS)
    args = parser.parse_args()
    # Keep the command's stdout usable as JSON even with application logging enabled.
    original = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        scenarios = (args.scenario,) if args.scenario else _SCENARIOS
        print(json.dumps({name: run_rehearsal(name) for name in scenarios}, indent=2))
    finally:
        logging.disable(original)


if __name__ == "__main__":
    main()
