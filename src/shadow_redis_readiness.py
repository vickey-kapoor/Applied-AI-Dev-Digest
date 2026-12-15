"""Check a provisioned shadow Redis instance through an injected transport."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from hmac import compare_digest
from urllib.parse import urlsplit
from uuid import uuid4

from src.kv_client import _LUA_COMPARE_AND_SET_KEEP_TTL
from src.shadow_collection import SHADOW_NAMESPACE

SHADOW_IDENTITY_KEY = f"{SHADOW_NAMESPACE}:readiness:identity"
_TTL_SECONDS = 30
_DELETE_OWN_PROBE = """
local value = redis.call('GET', KEYS[1])
if value == ARGV[1] or value == ARGV[2] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


@dataclass(frozen=True)
class ShadowRedisConfig:
    endpoint: str = field(repr=False)
    token: str = field(repr=False)
    expected_identity: str = field(repr=False)
    required_free_bytes: int

    def __post_init__(self) -> None:
        try:
            url = urlsplit(self.endpoint)
            endpoint_ok = (
                url.scheme == "https"
                and url.hostname
                and url.username is None
                and url.password is None
                and not url.query
                and not url.fragment
            )
        except ValueError:
            endpoint_ok = False
        if (
            not endpoint_ok
            or not self.token.strip()
            or not self.expected_identity.strip()
            or type(self.required_free_bytes) is not int
            or self.required_free_bytes < 1
        ):
            raise ValueError("Explicit shadow Redis configuration is required")

    @classmethod
    def from_environment(
        cls, variables: Mapping[str, str], *, required_free_bytes: int
    ) -> "ShadowRedisConfig":
        """Read only explicit shadow settings. A probe must be enabled deliberately."""
        if variables.get("SHADOW_REDIS_PROBE_ENABLED") != "true":
            raise ValueError("Shadow Redis probe is disabled")
        return cls(
            variables.get("SHADOW_KV_REST_API_URL", "").strip(),
            variables.get("SHADOW_KV_REST_API_TOKEN", "").strip(),
            variables.get("SHADOW_REDIS_EXPECTED_IDENTITY", "").strip(),
            required_free_bytes,
        )


ShadowCommand = Callable[[ShadowRedisConfig, list[str]], object]
_Command = Callable[[list[str]], object]


def _probe_key(call: _Command, report: dict[str, str]) -> None:
    nonce = uuid4().hex
    key = f"{SHADOW_NAMESPACE}:readiness:probe:{nonce}"
    initial, replacement = f"{nonce}:initial", f"{nonce}:replacement"
    cleanup = True  # A transport error can leave an acknowledged write ambiguous.
    try:
        created = call(["SET", key, initial, "NX", "EX", str(_TTL_SECONDS)])
        if created is None:
            cleanup = False  # This key already belonged to someone else.
        if created != "OK":
            raise ValueError("Probe key was not acquired")
        if call(["SET", key, replacement, "NX", "EX", str(_TTL_SECONDS)]) is not None:
            raise ValueError("Probe accepted a competing NX write")
        before = call(["PTTL", key])
        compare = ["EVAL", _LUA_COMPARE_AND_SET_KEEP_TTL, "1", key]
        if call([*compare, replacement, initial]) is not None:
            raise ValueError("Probe accepted a stale compare-and-set")
        if call([*compare, initial, replacement]) != "OK":
            raise ValueError("Probe rejected an owned compare-and-set")
        if call(["GET", key]) != replacement:
            raise ValueError("Probe replacement value could not be verified")
        report["nx_cas"] = "verified"
        after = call(["PTTL", key])
        if type(before) is int and type(after) is int:
            report["short_ttl"] = (
                "verified" if 0 < after <= before <= _TTL_SECONDS * 1000 else "unsafe"
            )
    except Exception:
        # Transport exceptions can include endpoint and authorization diagnostics.
        pass
    finally:
        if cleanup:
            try:
                deleted = call(
                    ["EVAL", _DELETE_OWN_PROBE, "1", key, initial, replacement]
                )
                if type(deleted) is int and deleted == 1:
                    report["cleanup"] = "verified"
            except Exception:
                pass


def _info(call: _Command, section: str) -> dict[str, str]:
    try:
        text = call(["INFO", section])
    except Exception:
        return {}
    if not isinstance(text, str):
        return {}
    return dict(
        line.split(":", 1)
        for line in text.splitlines()
        if line and not line.startswith("#") and ":" in line
    )


def _provider_observations(
    call: _Command, required_free_bytes: int, report: dict[str, str]
) -> None:
    memory = _info(call, "memory")
    policy = memory.get("maxmemory_policy")
    if policy == "noeviction":
        report["eviction_policy"] = "verified"
    elif policy in {
        "allkeys-lru",
        "allkeys-lfu",
        "allkeys-random",
        "volatile-lru",
        "volatile-lfu",
        "volatile-random",
        "volatile-ttl",
    }:
        report["eviction_policy"] = "unsafe"

    used = memory.get("used_memory", "")
    limit = memory.get("maxmemory", "")
    if all(
        1 <= len(value) <= 20 and value.isascii() and value.isdecimal()
        for value in (used, limit)
    ):
        # A zero Redis maxmemory tells us nothing about a managed provider's plan.
        maximum = int(limit)
        if maximum > 0:
            report["memory_headroom"] = (
                "verified" if maximum - int(used) >= required_free_bytes else "unsafe"
            )

    persistence = _info(call, "persistence")
    if persistence.get("aof_enabled") == "1":
        last_write = persistence.get("aof_last_write_status")
        if last_write in {"ok", "err"}:
            report["aof_write_status"] = "verified" if last_write == "ok" else "unsafe"


def probe_shadow_redis(
    config: ShadowRedisConfig, command: ShadowCommand
) -> dict[str, str]:
    """Verify a separately provisioned shadow identity before touching one probe key.

    The injected transport must use the supplied endpoint and token and avoid
    redirects. This function has no default transport. The returned statuses
    omit addresses, identifiers, values, provider output and exceptions.
    Short TTL and INFO observations do not establish long-term durability,
    managed plan limits, or that the endpoint is a separately billed instance.
    """
    report = dict.fromkeys(
        (
            "shadow_identity",
            "nx_cas",
            "short_ttl",
            "cleanup",
            "eviction_policy",
            "memory_headroom",
            "aof_write_status",
        ),
        "unverified",
    )
    call: _Command = partial(command, config)
    try:
        identity = call(["GET", SHADOW_IDENTITY_KEY])
    except Exception:
        return report
    if not isinstance(identity, str) or not compare_digest(
        identity.encode(), config.expected_identity.encode()
    ):
        return report
    report["shadow_identity"] = "verified"
    _probe_key(call, report)
    _provider_observations(call, config.required_free_bytes, report)
    return report
