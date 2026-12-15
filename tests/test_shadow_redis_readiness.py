import importlib.util
import json

import pytest


def readiness():
    assert importlib.util.find_spec("src.shadow_redis_readiness"), (
        "Shadow Redis readiness is missing"
    )
    from src import shadow_redis_readiness

    return shadow_redis_readiness


class FakeRedis:
    def __init__(
        self,
        module,
        *,
        identity="separate-shadow-fixture",
        memory="maxmemory_policy:noeviction\nused_memory:100\nmaxmemory:1000",
        persistence="aof_enabled:1\naof_last_write_status:ok",
        fail=None,
        collision=False,
        malicious_ttl=False,
    ):
        self.module = module
        self.identity = identity
        self.memory = memory
        self.persistence = persistence
        self.fail = fail
        self.collision = collision
        self.malicious_ttl = malicious_ttl
        self.values = {}
        self.commands = []
        self.configs = []

    def __call__(self, config, args):
        self.commands.append(args)
        self.configs.append(config)
        if args == ["GET", self.module.SHADOW_IDENTITY_KEY]:
            if self.fail == "identity":
                raise OSError("private shadow details")
            return self.identity
        if args[0] == "INFO":
            if self.fail == "info":
                raise PermissionError("private provider details")
            return self.memory if args[1] == "memory" else self.persistence
        if args[0] == "SET":
            assert args[3:] == ["NX", "EX", "30"]
            if self.collision:
                return None
            if args[1] in self.values:
                return "OK" if self.fail == "nx" else None
            self.values[args[1]] = args[2]
            if self.fail == "ack":
                raise OSError("the write may have happened")
            return "OK"
        if args[0] == "PTTL":
            return -1 if self.malicious_ttl else 29_000
        if args[0] == "GET":
            return self.values.get(args[1])
        operation, script, keys, key, expected, replacement = args
        assert operation == "EVAL" and keys == "1"
        if script == self.module._DELETE_OWN_PROBE:
            if self.fail == "cleanup":
                raise OSError("private cleanup details")
            if self.values.get(key) in {expected, replacement}:
                del self.values[key]
                return 1
            return 0
        assert script == self.module._LUA_COMPARE_AND_SET_KEEP_TTL
        if self.values.get(key) != expected:
            return "OK" if self.fail == "cas_conflict" else None
        if self.fail == "cas_owned":
            return None
        if self.fail != "cas_readback":
            self.values[key] = replacement
        return "OK"


def config(module, **overrides):
    values = {
        "SHADOW_REDIS_PROBE_ENABLED": "true",
        "SHADOW_KV_REST_API_URL": "https://shadow.example.org",
        "SHADOW_KV_REST_API_TOKEN": "fixture-secret-token",
        "SHADOW_REDIS_EXPECTED_IDENTITY": "separate-shadow-fixture",
        "KV_REST_API_URL": "https://live.example.org",
        "KV_REST_API_TOKEN": "fixture-live-token",
        **overrides,
    }
    return module.ShadowRedisConfig.from_environment(values, required_free_bytes=400)


def test_probe_checks_shadow_identity_and_only_touches_its_own_bounded_key():
    module = readiness()
    cfg = config(module)
    redis = FakeRedis(module)
    report = module.probe_shadow_redis(cfg, redis)
    assert set(report.values()) == {"verified"}
    assert all(active is cfg for active in redis.configs)
    assert cfg.endpoint == "https://shadow.example.org"
    assert cfg.token == "fixture-secret-token"
    assert all(
        secret not in repr(cfg) + json.dumps(report)
        for secret in (
            cfg.endpoint,
            cfg.token,
            cfg.expected_identity,
        )
    )
    probes = [args[1] for args in redis.commands if args[0] == "SET"]
    assert len(probes) == 2 and len(set(probes)) == 1
    assert probes[0].startswith("digest-shadow-v1:readiness:probe:")
    assert probes[0] not in json.dumps(report) and not redis.values
    assert len(redis.commands) <= 12


def test_shadow_probe_never_falls_back_to_live_credentials_or_unscoped_url():
    module = readiness()
    with pytest.raises(ValueError, match="disabled"):
        config(module, SHADOW_REDIS_PROBE_ENABLED="")
    with pytest.raises(ValueError, match="shadow Redis"):
        config(module, SHADOW_KV_REST_API_TOKEN="")
    with pytest.raises(ValueError, match="shadow Redis"):
        config(module, SHADOW_KV_REST_API_URL="http://shadow.example.org")
    with pytest.raises(ValueError, match="shadow Redis"):
        config(
            module, SHADOW_KV_REST_API_URL="https://shadow.example.org?token=private"
        )
    with pytest.raises(ValueError, match="shadow Redis"):
        config(module, SHADOW_KV_REST_API_URL="https://[malformed")


@pytest.mark.parametrize(
    "kwargs",
    [{"identity": "other-namespace"}, {"identity": None}, {"fail": "identity"}],
)
def test_shadow_probe_never_writes_before_identity_confirmation(kwargs):
    module = readiness()
    redis = FakeRedis(module, **kwargs)
    assert set(module.probe_shadow_redis(config(module), redis).values()) == {
        "unverified"
    }
    assert redis.commands == [["GET", module.SHADOW_IDENTITY_KEY]]


def test_shadow_probe_fails_closed_on_collision_and_cleans_an_uncertain_owned_write():
    module = readiness()
    cfg = config(module)
    collision = FakeRedis(module, collision=True)
    report = module.probe_shadow_redis(cfg, collision)
    assert report["nx_cas"] == report["cleanup"] == "unverified"
    assert not any(args[0] == "EVAL" for args in collision.commands)

    ambiguous = FakeRedis(module, fail="ack")
    report = module.probe_shadow_redis(cfg, ambiguous)
    assert report["nx_cas"] == "unverified"
    assert report["cleanup"] == "verified" and not ambiguous.values

    cleanup_failure = FakeRedis(module, fail="cleanup")
    assert module.probe_shadow_redis(cfg, cleanup_failure)["cleanup"] == "unverified"


def test_probe_reports_unsafe_ttl_and_unsafe_provider_observations():
    module = readiness()
    redis = FakeRedis(
        module,
        memory="maxmemory_policy:allkeys-lru\nused_memory:900\nmaxmemory:1000",
        persistence="aof_enabled:1\naof_last_write_status:err",
        malicious_ttl=True,
    )
    result = module.probe_shadow_redis(config(module), redis)
    assert result["nx_cas"] == "verified"
    for key in ("short_ttl", "memory_headroom", "eviction_policy", "aof_write_status"):
        assert result[key] == "unsafe"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"fail": "info"},
        {"memory": None, "persistence": "aof_enabled:0\nrdb_last_bgsave_status:ok"},
        {"memory": "used_memory:123\nmaxmemory:0", "persistence": "aof_enabled:1"},
    ],
)
def test_protected_or_unreported_provider_facts_stay_unverified(kwargs):
    module = readiness()
    redis = FakeRedis(module, **kwargs)
    report = module.probe_shadow_redis(config(module), redis)
    assert report["short_ttl"] == "verified"
    for key in ("memory_headroom", "eviction_policy", "aof_write_status"):
        assert report[key] == "unverified"


@pytest.mark.parametrize("failure", ["nx", "cas_conflict", "cas_owned", "cas_readback"])
def test_shadow_probe_rejects_inconsistent_nx_or_cas_acknowledgements(failure):
    module = readiness()
    redis = FakeRedis(module, fail=failure)
    report = module.probe_shadow_redis(config(module), redis)
    assert report["nx_cas"] == report["short_ttl"] == "unverified"
    assert report["cleanup"] == "verified"
    assert not redis.values
