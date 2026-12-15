import hashlib
import importlib.util
import json
import sys
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

DAY = date(2026, 12, 15)
PREP = datetime.fromisoformat("2026-12-15T06:30:00-06:00")
START = PREP - timedelta(hours=1)
END = PREP + timedelta(hours=1)
NAMESPACE = "digest-shadow-v1"


@pytest.fixture
def dispatch():
    if importlib.util.find_spec("src.shadow_recovery_dispatch") is None:
        return None
    from src import shadow_recovery_dispatch

    return shadow_recovery_dispatch


@pytest.fixture
def sandbox(dispatch, tmp_path, monkeypatch):
    if dispatch is None:
        return None

    from src import recovery_lease

    history = tmp_path / "history.json"
    fixture = tmp_path / "fixture.json"
    history.write_text(
        json.dumps(
            {
                "namespace": NAMESPACE,
                "day": DAY.isoformat(),
                "delivery": "pending",
                "delivered_identities": ["old-event"],
            }
        )
    )
    fixture.write_text("{}")
    redis = {}

    def nx(key, value, ttl):
        if key in redis:
            return False
        redis[key] = json.dumps(value)
        return True

    def cas(key, before, update, ttl):
        if redis.get(key) != before:
            return False
        redis[key] = json.dumps(update)
        return True

    monkeypatch.setattr(recovery_lease, "kv_get_raw", redis.get)
    monkeypatch.setattr(recovery_lease, "kv_set_if_absent", nx)
    monkeypatch.setattr(recovery_lease, "kv_compare_and_set", cas)
    for name, value in (
        ("_shadow_redis", Mock(side_effect=nullcontext)),
        ("read_delivery_intent", Mock(return_value=None)),
        ("pending_archive_events", Mock(return_value=[])),
        ("read_preparation", Mock(return_value=None)),
        ("read_snapshot", Mock(return_value=None)),
        ("read_run", Mock(return_value=None)),
        ("collect_digest", Mock(return_value={"status": "confirmed"})),
        ("run_preparation", Mock(return_value=SimpleNamespace(status="ready"))),
    ):
        monkeypatch.setattr(dispatch, name, value)

    options = {
        "window_start": START,
        "prepare_cutoff": PREP,
        "delivery_cutoff": END,
        "fixture_file": fixture,
        "history_file": history,
        "history_sha256": hashlib.sha256(history.read_bytes()).hexdigest(),
        "clock": lambda: PREP,
        "sources": {"fixture-source": Mock()},
    }
    return options, redis


def test_shadow_dispatch_keeps_collection_and_preparation_cutoffs_distinct(
    dispatch, sandbox
):
    assert dispatch is not None
    options, ledger = sandbox
    before = dict(options, clock=lambda: PREP - timedelta(minutes=1))
    result = dispatch.run_shadow_recovery_dispatch(**before)
    assert (result["action"], result["outcome"]) == ("collect", "completed")
    assert dispatch.collect_digest.call_args.args[0] == NAMESPACE
    assert dispatch.run_shadow_recovery_dispatch(**before)["outcome"] == "not_acquired"

    result = dispatch.run_shadow_recovery_dispatch(**options)
    assert (result["action"], result["outcome"]) == ("prepare", "completed")
    assert dispatch.run_shadow_recovery_dispatch(**options)["outcome"] == "not_acquired"
    assert dispatch.run_preparation.call_args.args[0] == NAMESPACE
    read_history = dispatch.run_preparation.call_args.kwargs[
        "read_delivered_identities"
    ]
    assert read_history(NAMESPACE) == {"old-event"}
    assert (
        dispatch.collect_digest.call_count == dispatch.run_preparation.call_count == 1
    )
    assert all(
        secret not in repr(result)
        for secret in ("old-event", str(options["fixture_file"]))
    )
    record = json.loads(next(iter(ledger.values())))
    assert record["collection_retries"] == record["preparation_retries"] == 1


def test_shadow_dispatch_holds_unresolved_archived_or_corrupt_state(dispatch, sandbox):
    assert dispatch is not None
    options, ledger = sandbox
    for proof, events, expected in (
        (None, [], "hold"),
        (
            SimpleNamespace(outcome=dispatch.TerminalOutcome.DELIVERED),
            [],
            "none",
        ),
        (None, ["pending-event"], "reconcile_archive"),
    ):
        dispatch.read_delivery_intent.return_value = (object(), proof)
        dispatch.pending_archive_events.return_value = events
        report = dispatch.run_shadow_recovery_dispatch(**options)
        assert (report["action"], report["outcome"]) == (expected, "observed")
    dispatch.read_delivery_intent.side_effect = OSError("private host")
    report = dispatch.run_shadow_recovery_dispatch(**options)
    assert report["outcome"] == "state_unavailable"
    assert "private" not in repr(report)
    assert not ledger
    dispatch.collect_digest.assert_not_called()
    dispatch.run_preparation.assert_not_called()


def test_shadow_dispatch_validates_operator_inputs_before_redis(dispatch, sandbox):
    assert dispatch is not None
    options, _ = sandbox
    for field, invalid, reason in (
        ("window_start", PREP.replace(tzinfo=None), "Chicago"),
        ("window_start", END + timedelta(minutes=1), "share one"),
        ("clock", lambda: PREP + timedelta(days=1), "Chicago date"),
        ("history_sha256", "wrong", "hash mismatch"),
        ("sources", {}, "adapters"),
        ("fixture_file", Path("missing-fixture"), None),
    ):
        with pytest.raises((ValueError, OSError), match=reason):
            dispatch.run_shadow_recovery_dispatch(**dict(options, **{field: invalid}))
    history = options["history_file"]
    for content, reason in (
        ({"namespace": "production"}, "scope mismatch"),
        (
            {
                "namespace": NAMESPACE,
                "day": DAY.isoformat(),
                "delivery": "claimed",
                "delivered_identities": [],
            },
            "Incomplete",
        ),
    ):
        history.write_text(json.dumps(content))
        with pytest.raises(ValueError, match=reason):
            dispatch.run_shadow_recovery_dispatch(
                **dict(
                    options,
                    history_sha256=hashlib.sha256(history.read_bytes()).hexdigest(),
                )
            )
    dispatch._shadow_redis.assert_not_called()


def test_shadow_dispatch_checks_preparation_and_collection_records(dispatch, sandbox):
    assert dispatch is not None
    options, ledger = sandbox
    for status, expected in (
        ("ready", (dispatch.Preparation.READY, False)),
        ("skipped", (dispatch.Preparation.READY, True)),
        ("failed", (dispatch.Preparation.FAILED, False)),
        ("processing", (dispatch.Preparation.RUNNING, False)),
    ):
        dispatch.read_preparation.return_value = {
            "status": status,
            "expires_at": (PREP + timedelta(minutes=1)).isoformat(),
        }
        assert dispatch._preparation(NAMESPACE, DAY, PREP) == expected
    assert dispatch._preparation(NAMESPACE, DAY, PREP + timedelta(minutes=1)) == (
        dispatch.Preparation.FAILED,
        False,
    )
    dispatch.read_preparation.return_value = {"status": "invalid"}
    with pytest.raises(ValueError, match="preparation state"):
        dispatch._preparation(NAMESPACE, DAY, PREP)
    dispatch.read_preparation.return_value = {
        "status": "processing",
        "expires_at": "2026-12-15",
    }
    with pytest.raises(ValueError, match="preparation expiry"):
        dispatch._preparation(NAMESPACE, DAY, PREP)

    source = "fixture-source"
    slot = PREP - timedelta(hours=1)
    dispatch.read_run.return_value = {
        "run": {"started_at": slot.isoformat(), "sources": [source]},
        "observations": {
            source: {"status": "confirmed", "observed_at": PREP.isoformat()}
        },
    }
    assert dispatch._collection_confirmed(NAMESPACE, slot, PREP, options["sources"])
    observation = dispatch.read_run.return_value["observations"][source]
    observation["observed_at"] = END.isoformat()
    assert not dispatch._collection_confirmed(NAMESPACE, slot, PREP, options["sources"])
    observation["observed_at"] = "2026-12-15"
    with pytest.raises(ValueError, match="Invalid shadow collection observation"):
        dispatch._collection_confirmed(NAMESPACE, slot, PREP, options["sources"])
    observation["status"] = "pending"
    assert not dispatch._collection_confirmed(NAMESPACE, slot, PREP, options["sources"])
    dispatch.read_run.return_value["run"]["sources"] = []
    with pytest.raises(ValueError, match="Invalid shadow collection run"):
        dispatch._collection_confirmed(NAMESPACE, slot, PREP, options["sources"])
    assert not ledger


def test_shadow_dispatch_cli_requires_opt_in_and_redacts_config_failures(
    dispatch, monkeypatch, capsys
):
    assert dispatch is not None
    argv = [
        "recovery",
        "--prepare-cutoff",
        PREP.isoformat(),
        "--window-start",
        START.isoformat(),
        "--delivery-cutoff",
        END.isoformat(),
        "--fixtures",
        "fixture",
        "--history",
        "history",
        "--history-sha256",
        "sha",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    stub = Mock(side_effect=ValueError("private settings"))
    monkeypatch.setattr(dispatch, "run_shadow_recovery_dispatch", stub)
    monkeypatch.delenv("SHADOW_RECOVERY_ENABLED", raising=False)
    assert dispatch.main() == 0
    stub.assert_not_called()
    assert json.loads(capsys.readouterr().out) == {"outcome": "disabled"}
    monkeypatch.setenv("SHADOW_RECOVERY_ENABLED", "true")
    assert dispatch.main() == 1
    assert json.loads(capsys.readouterr().out) == {"outcome": "recovery_unavailable"}
    stub.side_effect = None
    stub.return_value = {"outcome": "completed"}
    assert dispatch.main() == 0
    assert json.loads(capsys.readouterr().out) == {"outcome": "completed"}
