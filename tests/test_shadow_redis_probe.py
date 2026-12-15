import importlib.util
import json
import os
from unittest.mock import Mock, patch

import pytest


def probe():
    assert importlib.util.find_spec("src.shadow_redis_probe"), (
        "Shadow Redis probe is missing"
    )
    from src import shadow_redis_probe

    return shadow_redis_probe


def commands(module):
    nonce = "a" * 32
    return (
        f"{module.SHADOW_NAMESPACE}:readiness:probe:{nonce}",
        f"{nonce}:initial",
        f"{nonce}:replacement",
    )


def test_transport_allows_only_exact_probe_operations():
    module = probe()
    key, initial, replacement = commands(module)
    assert all(
        module._allowed(args)
        for args in (
            ["GET", module.SHADOW_IDENTITY_KEY],
            ["INFO", "memory"],
            ["INFO", "persistence"],
            ["SET", key, initial, "NX", "EX", "30"],
            ["SET", key, replacement, "NX", "EX", "30"],
            ["GET", key],
            ["PTTL", key],
            [
                "EVAL",
                module._LUA_COMPARE_AND_SET_KEEP_TTL,
                "1",
                key,
                initial,
                replacement,
            ],
            [
                "EVAL",
                module._LUA_COMPARE_AND_SET_KEEP_TTL,
                "1",
                key,
                replacement,
                initial,
            ],
            ["EVAL", module._DELETE_OWN_PROBE, "1", key, initial, replacement],
        )
    )
    assert not any(
        module._allowed(args)
        for args in (
            [],
            ["GET", "live-key"],
            ["CONFIG", "GET"],
            ["GET", key, "other"],
            ["SET", module.SHADOW_IDENTITY_KEY, initial, "NX", "EX", "30"],
            ["SET", key, "any-value", "NX", "EX", "30"],
            ["SET", key, initial, "NX", "EX", "300000"],
            ["EVAL", "arbitrary", "1", key, initial, replacement],
            ["EVAL", module._DELETE_OWN_PROBE, "2", key, initial, replacement],
            ["EVAL", module._DELETE_OWN_PROBE, "1", "live-key", initial, replacement],
            ["EVAL", module._DELETE_OWN_PROBE, "1", key, replacement, initial],
        )
    )


def test_transport_rejects_redirects_proxies_invalid_replies_and_unscoped_commands():
    module = probe()
    config = module.ShadowRedisConfig(
        "https://shadow.example.org", "fixture-auth", "fixture-identity", 512
    )
    response = Mock()
    context = Mock(
        __enter__=Mock(return_value=response), __exit__=Mock(return_value=False)
    )
    opener = Mock()
    opener.open.return_value = context
    with patch.object(module, "build_opener", return_value=opener) as build:
        transport = module._ShadowHTTPS()
        proxy, redirect = build.call_args.args
        assert proxy.proxies == {}
        assert (
            redirect.redirect_request(
                None, None, 302, None, None, "https://other.example.org"
            )
            is None
        )
        with pytest.raises(ValueError, match="outside"):
            transport(config, ["GET", "live-key"])
        opener.open.assert_not_called()
        response.read.return_value = b'{"result":"fixture-identity"}'
        assert (
            transport(config, ["GET", module.SHADOW_IDENTITY_KEY]) == "fixture-identity"
        )
        request = opener.open.call_args.args[0]
        assert request.full_url == config.endpoint
        assert request.get_header("Authorization") == "Bearer fixture-auth"
        assert request.method == "POST"
        assert json.loads(request.data) == ["GET", module.SHADOW_IDENTITY_KEY]
        response.read.return_value = b"x" * (module._MAX_REPLY_BYTES + 1)
        with pytest.raises(ValueError, match="reply exceeds"):
            transport(config, ["INFO", "memory"])
        response.read.return_value = b'{"error":"unavailable"}'
        with pytest.raises(ValueError, match="Invalid shadow Redis reply"):
            transport(config, ["INFO", "memory"])


@pytest.mark.parametrize(
    ("checks", "status", "exit_code"),
    [
        ({"headroom": "unverified"}, "unverified", 1),
        ({"headroom": "unsafe"}, "unsafe", 1),
        ({"headroom": "verified"}, "observations_verified", 0),
    ],
)
def test_probe_cli_is_inert_and_reports_redacted_outcomes(
    capsys, checks, status, exit_code
):
    module = probe()
    with (
        patch.dict(os.environ, {"KV_REST_API_TOKEN": "fixture-live-only"}, clear=True),
        patch("sys.argv", ["probe", "--required-free-bytes", "512"]),
        patch.object(module, "_ShadowHTTPS") as transport,
        patch.object(module, "probe_shadow_redis", return_value=checks) as verify,
    ):
        assert module.main() == 0
        assert json.loads(capsys.readouterr().out) == {"status": "disabled"}
        transport.assert_not_called()
        os.environ["SHADOW_REDIS_PROBE_ENABLED"] = "true"
        assert module.main() == 1
        assert json.loads(capsys.readouterr().out) == {
            "status": "unverified",
            "reason": "probe_setup_unavailable",
        }
        transport.assert_not_called()
        os.environ.update(
            SHADOW_KV_REST_API_URL="https://shadow.example.org",
            SHADOW_KV_REST_API_TOKEN="fixture-shadow",
            SHADOW_REDIS_EXPECTED_IDENTITY="fixture-isolated",
        )
        assert module.main() == exit_code
        assert json.loads(capsys.readouterr().out) == {
            "status": status,
            "checks": checks,
        }
        cfg, injected = verify.call_args.args
        assert cfg.token == "fixture-shadow"
        assert cfg.required_free_bytes == 512 and injected is transport.return_value
