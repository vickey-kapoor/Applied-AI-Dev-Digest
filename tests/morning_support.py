"""In-memory services for the production path. No network, clock or model access."""

import json
import subprocess
from datetime import datetime, timedelta, timezone
from functools import partial
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo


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


SUPPORT = "The runtime stores tool identifiers before replay and skips completed calls."
_ASSESSMENT = {
    "index": 0,
    "domain": "agent-harnesses",
    "exclusion": None,
    "support": SUPPORT,
    "primary_evidence": True,
    "substantive": True,
    "experiment": 2,
    "evidence": 2,
    "project_fit": True,
}
_DRAFT = {
    "what_changed": "The runtime now supports resuming tool calls.",
    "how_it_works": "It stores tool identifiers and skips completed calls.",
    "architecture_mechanism": "The runtime reads saved tool identifiers on restart.",
    "why_it_matters": "Resuming can avoid repeated work.",
    "limitations": "Not stated.",
    "practical_experiment": "Compare duplicate calls with and without identifiers.",
}
OLD_ROW = {
    "date": "2026-12-01",
    "run_at": "2026-12-01T18:00:00+00:00",
    "telegram_sent": True,
    "delivery_status": "delivered",
    "top_paper_id": "0123456789abcdef",
}


def model_reply(value):
    message = SimpleNamespace(content=json.dumps(value), refusal=None)
    choice = SimpleNamespace(finish_reason="stop", message=message)
    return SimpleNamespace(choices=[choice], usage=None)


def telegram_reply(status=200, body=None):
    body = {"ok": True, "result": {"message_id": 1}} if body is None else body
    response = Mock(status_code=status)
    response.json.return_value = body
    return response


class World:
    """One Chicago morning with real stage code around fake outside services."""

    def __init__(self, monkeypatch, tmp_path, day=(2026, 12, 15)):
        from src import (
            collection_runner,
            digest_claim,
            kv_client,
            telegram_sender,
        )
        from src.constants import OPENAI_CHANGELOG_SOURCE, OPENAI_CHANGELOG_URL
        from src.git_digest_archive import DigestArchive, _commit
        from src.source_collection import ChangelogEntry, SourcePage

        self.start = datetime(*day, tzinfo=ZoneInfo("America/Chicago"))
        self.redis = FakeRedis()
        self.switch = "morning"
        self.at(4, 30)
        monkeypatch.setattr(kv_client, "_kv_request", self.redis.request)
        monkeypatch.setattr(digest_claim, "kv_configured", lambda: True)
        monkeypatch.setattr(digest_claim, "now_local", lambda: self.now)
        monkeypatch.setattr(collection_runner, "_now", lambda: self.utc())
        monkeypatch.setattr("src.utils.retry.time.sleep", lambda _: None)
        self.post = Mock(side_effect=lambda *_, **__: telegram_reply())
        monkeypatch.setattr(telegram_sender.requests, "post", self.post)

        self.remote = tmp_path / "remote.git"
        self.remote.mkdir()
        self.git("init", "--bare")
        ledger = json.dumps({"digests": [OLD_ROW]}).encode()
        main = _commit(str(self.remote), "", {"data/digests.json": ledger})
        self.git("update-ref", "refs/heads/main", main)
        self.archive = DigestArchive(self.remote)
        self.archive.migrate(
            expected_main=main, expected_sha256=sha256(ledger).hexdigest()
        )
        self.legacy = tmp_path / "digests.json"
        self.legacy.write_bytes(ledger)

        self.topic = "openai-changelog:2026-12-14:resume"
        self.fetches = Mock()
        self.assessment = dict(_ASSESSMENT)

        def fetch(*_):
            self.fetches()
            entry = ChangelogEntry(
                OPENAI_CHANGELOG_URL,
                self.utc() - timedelta(hours=6),
                self.topic,
                SUPPORT,
            )
            return SourcePage((entry,), None)

        self.sources = {OPENAI_CHANGELOG_SOURCE: fetch}
        self.model = Mock()

        def complete(**kwargs):
            required = kwargs["response_format"]["json_schema"]["schema"]["required"]
            return model_reply(
                {"assessments": [self.assessment]}
                if "assessments" in required
                else _DRAFT
            )

        self.model.chat.completions.create.side_effect = complete

    def at(self, hour, minute=0, *, days=0):
        self.now = self.start.replace(hour=hour, minute=minute) + timedelta(days=days)
        return self

    def utc(self):
        return self.now.astimezone(timezone.utc)

    @property
    def day(self):
        return self.now.date()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.remote), *args]).decode()

    def archived(self, name="digests.json"):
        return self.git("show", f"digest-state:{name}")

    def runtime(self, **changes):
        from src.morning import Runtime
        from src.telegram_sender import send_telegram_message

        return Runtime(
            **{
                "clock": self.utc,
                "read_switch": lambda: self.switch,
                "trusted": True,
                "run_id": "101",
                "archive": self.archive,
                "legacy_ledger": self.legacy,
                "sources": lambda: self.sources,
                "model_client": lambda: self.model,
                "transport": lambda: partial(send_telegram_message, "token", "chat"),
                **changes,
            }
        )

    def run(self, stage, **changes):
        from src.morning import run

        return run(stage, self.runtime(**changes))

    def ready(self):
        """Collect and prepare this day, leaving the clock at 07:30."""
        days = (self.now.date() - self.start.date()).days
        assert self.at(4, 30, days=days).run("collect")["status"] == "confirmed"
        assert self.at(5, 1, days=days).run("prepare")["status"] == "ready"
        return self.at(7, 30, days=days)
