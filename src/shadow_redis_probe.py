"""Run the isolated Redis readiness probe through a restricted HTTPS transport."""

import argparse
import json
import os
import re
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from src.kv_client import _LUA_COMPARE_AND_SET_KEEP_TTL
from src.shadow_collection import SHADOW_NAMESPACE
from src.shadow_redis_readiness import (
    SHADOW_IDENTITY_KEY,
    _DELETE_OWN_PROBE,
    _TTL_SECONDS,
    ShadowRedisConfig,
    probe_shadow_redis,
)

_PROBE_KEY = re.compile(
    re.escape(f"{SHADOW_NAMESPACE}:readiness:probe:") + r"([0-9a-f]{32})"
)
_MAX_REPLY_BYTES = 256 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _allowed(args: list[str]) -> bool:
    if args in (
        ["GET", SHADOW_IDENTITY_KEY],
        ["INFO", "memory"],
        ["INFO", "persistence"],
    ):
        return True
    if len(args) < 2:
        return False
    if args[0] == "EVAL":
        if len(args) != 6 or args[2] != "1":
            return False
        match = _PROBE_KEY.fullmatch(args[3])
        if match is None:
            return False
        nonce = match[1]
        initial, replacement = f"{nonce}:initial", f"{nonce}:replacement"
        if args[1] == _LUA_COMPARE_AND_SET_KEEP_TTL:
            return args[4:] in ([initial, replacement], [replacement, initial])
        return args[1] == _DELETE_OWN_PROBE and args[4:] == [initial, replacement]

    match = _PROBE_KEY.fullmatch(args[1])
    if match is None:
        return False
    if len(args) == 2:
        return args[0] in {"GET", "PTTL"}
    return (
        len(args) == 6
        and args[0] == "SET"
        and args[2] in {f"{match[1]}:initial", f"{match[1]}:replacement"}
        and args[3:] == ["NX", "EX", str(_TTL_SECONDS)]
    )


class _ShadowHTTPS:
    def __init__(self) -> None:
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def __call__(self, config: ShadowRedisConfig, args: list[str]) -> object:
        if not _allowed(args):
            raise ValueError("Command is outside the shadow readiness probe")
        request = Request(
            config.endpoint,
            data=json.dumps(args).encode(),
            headers={
                "Authorization": f"Bearer {config.token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with self._opener.open(request, timeout=15) as response:
            body = response.read(_MAX_REPLY_BYTES + 1)
        if len(body) > _MAX_REPLY_BYTES:
            raise ValueError("Shadow Redis reply exceeds the probe limit")
        reply = json.loads(body)
        if not isinstance(reply, dict) or "error" in reply or "result" not in reply:
            raise ValueError("Invalid shadow Redis reply")
        return reply["result"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--required-free-bytes", required=True)
    args = parser.parse_args()
    if os.environ.get("SHADOW_REDIS_PROBE_ENABLED") != "true":
        print(json.dumps({"status": "disabled"}))
        return 0
    try:
        config = ShadowRedisConfig.from_environment(
            os.environ, required_free_bytes=int(args.required_free_bytes)
        )
        checks = probe_shadow_redis(config, _ShadowHTTPS())
    except (TypeError, ValueError, OSError):
        print(json.dumps({"status": "unverified", "reason": "probe_setup_unavailable"}))
        return 1
    if "unsafe" in checks.values():
        status = "unsafe"
    elif set(checks.values()) == {"verified"}:
        status = "observations_verified"
    else:
        status = "unverified"
    print(json.dumps({"status": status, "checks": checks}, sort_keys=True))
    return 0 if status == "observations_verified" else 1


if __name__ == "__main__":
    raise SystemExit(main())
