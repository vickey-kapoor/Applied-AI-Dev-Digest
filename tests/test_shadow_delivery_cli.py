import importlib.util
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import ProxyHandler

import pytest

SLOT = "2026-12-15T07:30:00-06:00"
NOW = datetime(2026, 12, 15, 13, 32, tzinfo=timezone.utc)
ENDPOINT = "https://shadow.example.org/redis"
TOKEN = "redacted-test-token"


@pytest.fixture
def cli(monkeypatch):
    if importlib.util.find_spec("src.shadow_delivery_cli") is None:
        return None
    from src import shadow_delivery_cli

    monkeypatch.setattr(shadow_delivery_cli, "_clock", lambda: NOW)
    monkeypatch.setattr("sys.argv", ["shadow-delivery", "--expected-at", SLOT])
    monkeypatch.setenv("SHADOW_DELIVERY_OBSERVATION_ENABLED", "true")
    monkeypatch.setenv("SHADOW_KV_REST_API_URL", ENDPOINT)
    monkeypatch.setenv("SHADOW_KV_REST_READ_ONLY_TOKEN", TOKEN)
    monkeypatch.setenv("KV_REST_API_URL", "https://production.example.org")
    monkeypatch.setenv("KV_REST_API_TOKEN", "production-test-token")
    monkeypatch.setenv("SHADOW_KV_REST_API_TOKEN", "shadow-write-token")
    return shadow_delivery_cli


def test_dispatch_cli_reads_fixed_namespace_and_redacts_payload(
    cli, monkeypatch, capsys
):
    assert cli is not None, "Shadow observation dispatch is missing"
    from src.collection_store import Candidate, _hash, _revision_key
    from src.daily_snapshot import _key as snapshot_key
    from src.digest_claim import payload_hash
    from src.preparation_state import _key as preparation_key

    namespace, day = "digest-shadow-v1", NOW.date()
    source = "https://example.org/paper"
    evidence = Candidate("event-1", source, NOW, "direct", "Raw evidence").record()
    revision = _hash(json.dumps(evidence, sort_keys=True))
    inputs = {"revisions": [revision]}
    snapshot_id = _hash(json.dumps(inputs, sort_keys=True))
    payload = "Private content\n\n*Primary source*\n" + source
    records = {
        preparation_key(namespace, day): {
            "day": day.isoformat(),
            "status": "ready",
            "version": 2,
            "attempts": 1,
            "verifier_version": "shadow-fixture-v1",
            "snapshot_id": snapshot_id,
            "evidence_revision": revision,
            "payload": payload,
            "payload_sha256": payload_hash(payload),
        },
        snapshot_key(namespace, day): {
            "id": snapshot_id,
            "day": day.isoformat(),
            "inputs": inputs,
        },
        _revision_key(namespace, revision): evidence,
    }

    requested = []

    def open_request(request, timeout):
        assert request.full_url == ENDPOINT and timeout == 15
        assert request.get_header("Authorization") == f"Bearer {TOKEN}"
        op, key = json.loads(request.data)
        assert op == "GET" and key in records
        requested.append(key)
        return io.BytesIO(json.dumps({"result": json.dumps(records[key])}).encode())

    opener = Mock()
    opener.open.side_effect = open_request

    def build(proxy, redirect):
        assert isinstance(proxy, ProxyHandler) and proxy.proxies == {}
        assert (
            redirect.redirect_request(
                None, None, 302, "", {}, "https://other.example.org"
            )
            is None
        )
        return opener

    monkeypatch.setattr(cli, "build_opener", build)
    assert cli.main() == 0
    assert capsys.readouterr().out.strip() == json.dumps(
        {
            "expected_at": SLOT,
            "observed_at": "2026-12-15T07:32:00-06:00",
            "reason": None,
            "status": "eligible",
        },
        sort_keys=True,
    )
    assert set(requested) == set(records)


def test_dispatch_disabled_or_unconfigured_never_reads_storage(
    cli, monkeypatch, capsys
):
    assert cli is not None, "Shadow observation dispatch is missing"
    opener = Mock()
    monkeypatch.setattr(cli, "build_opener", opener)
    monkeypatch.delenv("SHADOW_DELIVERY_OBSERVATION_ENABLED")
    assert cli.main() == 0
    assert json.loads(capsys.readouterr().out) == {"status": "disabled"}

    monkeypatch.setenv("SHADOW_DELIVERY_OBSERVATION_ENABLED", "true")
    monkeypatch.delenv("SHADOW_KV_REST_READ_ONLY_TOKEN")
    assert cli.main() == 1
    assert json.loads(capsys.readouterr().out) == {
        "status": "refused",
        "reason": "invalid_observation_setup",
    }
    opener.assert_not_called()


def test_dispatch_refuses_invalid_slot_or_unavailable_shadow_redis(
    cli, monkeypatch, capsys
):
    assert cli is not None, "Shadow observation dispatch is missing"
    opener = Mock()
    opener.open.side_effect = HTTPError(
        "https://private.invalid", 302, "Redirect", {}, None
    )
    monkeypatch.setattr(cli, "build_opener", lambda *args: opener)

    monkeypatch.setattr(
        "sys.argv", ["shadow-delivery", "--expected-at", "2026-12-15T07:30:00"]
    )
    assert cli.main() == 1
    output = json.loads(capsys.readouterr().out)
    assert output["reason"] == "invalid_observation_setup"
    opener.open.assert_not_called()

    monkeypatch.setattr("sys.argv", ["shadow-delivery", "--expected-at", SLOT])
    assert cli.main() == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["reason"] == "storage_unavailable"
    assert "private.invalid" not in captured.out + captured.err
    opener.open.assert_called_once()


def test_workflow_is_opt_in_manual_main_only_with_shadow_secrets(cli):
    assert cli is not None, "Shadow observation dispatch is missing"
    workflow = (
        Path(__file__).parents[1] / ".github/workflows/shadow-delivery-observation.yml"
    ).read_text()
    assert "workflow_dispatch:" in workflow and "schedule:" not in workflow
    assert "github.ref == 'refs/heads/main'" in workflow
    assert "vars.SHADOW_DELIVERY_OBSERVATION_ENABLED == 'true'" in workflow
    assert "environment: digest-shadow-readonly" in workflow
    assert workflow.count("secrets.") == 2
    assert "secrets.SHADOW_KV_REST_API_URL" in workflow
    assert "secrets.SHADOW_KV_REST_READ_ONLY_TOKEN" in workflow
    assert '--expected-at "$EXPECTED_CHICAGO_AT"' in workflow
    assert "path: shadow-delivery-observation.json" in workflow
