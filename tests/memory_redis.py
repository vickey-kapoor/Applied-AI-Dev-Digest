"""In-memory Redis for delivery tests. It never opens a connection."""

import json


class FakeRedis:
    """Run the exact commands and scripts used by the claim, fence and archive."""

    def __init__(self):
        self.values = {}
        self.fail = lambda command: False

    def request(self, method, path, command):
        assert (method, path) == ("POST", "/")
        if self.fail(command):
            raise ValueError("Redis unavailable")
        return {"result": self._run(command)}

    def _run(self, command):
        from src import delivery_intent, kv_client, pending_archive

        op, *args = command
        if op == "GET":
            return self.values.get(args[0])
        if op == "SET":
            key, value, *options = args
            assert "NX" in options
            if key in self.values:
                return None
            self.values[key] = value
            return "OK"
        assert op == "EVAL"
        # Only closing a missed day takes two keys.
        if args[1] == "2":
            _, _, claim, key, expected, record, _ = args
            if (self.values.get(claim) or "") != expected or key in self.values:
                return 0
            self.values[key] = record
            return 1
        script, _, key, expected, *update = args
        same = self.values.get(key) == expected
        if script in (
            kv_client._LUA_COMPARE_AND_SET,
            kv_client._LUA_COMPARE_AND_SET_KEEP_TTL,
        ):
            if same:
                self.values[key] = update[0]
            return "OK" if same else None
        if script == kv_client._LUA_COMPARE_AND_DELETE:
            if same:
                del self.values[key]
            return int(same)
        assert script in (pending_archive._REPLACE, delivery_intent._CONFIRM)
        if same:
            self.values[key] = update[0]
        return int(same)

    def claim(self, day):
        raw = self.values.get(f"digest:claim:{day}")
        return None if raw is None else json.loads(raw)


def writes(prefix):
    """Match writes under one key family."""
    return lambda command: (
        command[0] != "GET"
        and any(str(part).startswith(prefix) for part in command[1:4])
    )
