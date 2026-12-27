"""Redis REST operations for the daily delivery claim."""

import json
import os
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from urllib.error import URLError

from src.logger import get_logger
from src.utils.retry import retry_with_backoff

logger = get_logger(__name__)


def _set_ack(result) -> bool:
    """Only Redis OK confirms a write. Null is an NX/CAS conflict."""
    if result is None:
        return False
    if result != "OK":
        raise ValueError("Unexpected Redis SET response")
    return True


def _get_config():
    """Return KV REST API URL and token from environment."""
    url = os.getenv("KV_REST_API_URL", "").strip()
    token = os.getenv("KV_REST_API_TOKEN", "").strip()
    if not url or not token:
        raise RuntimeError("KV_REST_API_URL and KV_REST_API_TOKEN must be set")

    # Validate URL scheme to prevent SSRF
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http"):
        raise ValueError(f"KV_REST_API_URL must use https (got {parsed.scheme})")
    if not parsed.hostname:
        raise ValueError("KV_REST_API_URL has no hostname")

    return url, token


def kv_configured() -> bool:
    """Both credentials are required before any real delivery."""
    return bool(
        os.getenv("KV_REST_API_URL", "").strip()
        and os.getenv("KV_REST_API_TOKEN", "").strip()
    )


def _kv_request(method, path, body=None):
    """Send a request to the Vercel KV REST API."""
    base_url, token = _get_config()
    # Validate path to prevent injection
    if path and (".." in path or path.count("//") > 1):
        raise ValueError("Invalid KV path")
    url = f"{base_url}{path}"

    data = json.dumps(body).encode() if body is not None else None
    req = Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")

    with urlopen(req, timeout=15) as resp:
        reply = json.loads(resp.read().decode())
        if not isinstance(reply, dict) or "error" in reply or "result" not in reply:
            raise ValueError("Redis request failed or returned an invalid reply")
        return reply


_LUA_COMPARE_AND_SET = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('SET', KEYS[1], ARGV[2], 'EX', tonumber(ARGV[3]))
else
  return nil
end
"""

_LUA_COMPARE_AND_SET_KEEP_TTL = """
local ttl = redis.call('PTTL', KEYS[1])
if ttl > 0 and redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('SET', KEYS[1], ARGV[2], 'KEEPTTL')
end
return nil
"""

_LUA_COMPARE_AND_SET_PERSISTENT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('SET', KEYS[1], ARGV[2])
end
return nil
"""

_LUA_COMPARE_AND_DELETE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
else
  return 0
end
"""


@retry_with_backoff(exceptions=(URLError, OSError))
def kv_get_raw(key) -> str | None:
    """Fetch the exact raw string stored at `key` (Redis GET), or None if absent."""
    result = _kv_request("POST", "/", ["GET", key])
    raw = result.get("result")
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw
    return json.dumps(raw)


@retry_with_backoff(exceptions=(URLError, OSError))
def kv_get(key):
    """Fetch and JSON-decode a key from KV (Redis GET), or return None if absent."""
    raw = kv_get_raw(key)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


@retry_with_backoff(exceptions=(URLError, OSError))
def kv_eval(script: str, keys: list[str], args: list[str]):
    """Execute a Redis Lua script atomically via REST EVAL."""
    command = ["EVAL", script, str(len(keys)), *keys, *args]
    result = _kv_request("POST", "/", command)
    return result.get("result")


@retry_with_backoff(exceptions=(URLError, OSError))
def kv_compare_and_set(key: str, expected_raw: str, value, ttl_seconds: int) -> bool:
    """Atomically replace `key` with JSON-encoded `value` (and TTL) ONLY if current raw value matches."""
    if ttl_seconds < 1:
        raise ValueError("ttl_seconds must be at least 1")
    new_raw = json.dumps(value)
    res = kv_eval(_LUA_COMPARE_AND_SET, [key], [expected_raw, new_raw, str(int(ttl_seconds))])
    updated = _set_ack(res)
    logger.info("KV CAS SET %s → %s", key, "updated" if updated else "conflict")
    return updated


def kv_compare_and_set_keep_ttl(key: str, expected_raw: str, value) -> bool:
    """Replace a matching expiring value without extending its lifetime."""
    result = kv_eval(_LUA_COMPARE_AND_SET_KEEP_TTL, [key], [expected_raw, json.dumps(value)])
    return _set_ack(result)


def kv_compare_and_set_persistent(key: str, expected_raw: str, value) -> bool:
    """Replace a matching record that must never expire.

    The function above refuses a record without a lifetime.
    """
    result = kv_eval(_LUA_COMPARE_AND_SET_PERSISTENT, [key], [expected_raw, json.dumps(value)])
    return _set_ack(result)


@retry_with_backoff(exceptions=(URLError, OSError))
def kv_compare_and_delete(key: str, expected_raw: str) -> bool:
    """Atomically delete `key` ONLY if current raw value matches `expected_raw`."""
    res = kv_eval(_LUA_COMPARE_AND_DELETE, [key], [expected_raw])
    deleted = res == 1
    logger.info("KV CAS DEL %s → %s", key, "deleted" if deleted else "conflict")
    return deleted


@retry_with_backoff(exceptions=(URLError, OSError))
def kv_set(key, value, ttl_seconds=None) -> bool:
    """Set `key` to JSON-encoded `value` (Redis SET), optionally with TTL."""
    command = ["SET", key, json.dumps(value)]
    if ttl_seconds is not None:
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be at least 1")
        command += ["EX", str(int(ttl_seconds))]
    result = _kv_request("POST", "/", command)
    ok = result.get("result") is not None
    logger.info("KV SET %s → %s", key, "ok" if ok else "failed")
    return ok


@retry_with_backoff(exceptions=(URLError, OSError))
def kv_delete(key):
    """Delete a key from KV (Redis DEL)."""
    result = _kv_request("POST", "/", ["DEL", key])
    logger.info("KV DEL %s → %s", key, result.get("result"))
    return result.get("result")


@retry_with_backoff(exceptions=(URLError, OSError))
def kv_set_if_absent(key, value, ttl_seconds=None) -> bool:
    """Set `key` only if it does not exist (Redis SET ... NX), optionally with
    a TTL. Returns True when this caller is the one that set it.

    This is the only KV call whose *return* carries the meaning rather than the
    stored value: two runners racing for the same key both succeed at the HTTP
    level and exactly one gets True. Redis replies "OK" to the winner and null
    to everyone else.
    """
    command = ["SET", key, json.dumps(value), "NX"]
    if ttl_seconds is not None:
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be at least 1")
        command += ["EX", str(int(ttl_seconds))]

    result = _kv_request("POST", "/", command)
    acquired = _set_ack(result["result"])
    logger.info("KV SET %s NX → %s", key, "acquired" if acquired else "already set")
    return acquired
