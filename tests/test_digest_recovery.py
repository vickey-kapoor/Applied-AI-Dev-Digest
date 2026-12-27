"""A failed run is retried only with proof that nothing was sent."""

import importlib.util
import io
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.error import URLError

import pytest

from src import digest_claim
from src.schedule_guard import DIGEST_TIMEZONE

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
DAY = "2026-12-28"
CLAIM = f"digest:claim:{DAY}"
digest_recovery: Any = None
owner_alert: Any = None


@pytest.fixture(autouse=True)
def modules(monkeypatch):
    """Load the new modules here, so the frozen base fails a test, not collection."""
    for name in ("digest_recovery", "owner_alert"):
        assert importlib.util.find_spec(f"src.{name}"), f"src/{name}.py is missing"
        module = importlib.import_module(f"src.{name}")
        monkeypatch.setattr(sys.modules[__name__], name, module)


@pytest.fixture
def world(monkeypatch, tmp_path):
    """An in-memory claim store, a captured chat, and a Monday at 12:10."""

    class Store:
        def __init__(self):
            self.values = {}
            self.alerts = []
            self.down = False
            self.staged = None
            self.state = {"last_daily_date": "2026-12-27"}
            self.now = datetime(2026, 12, 28, 12, 10, tzinfo=DIGEST_TIMEZONE)

        def get(self, key):
            if self.down:
                raise URLError("down")
            return self.values.get(key)

        def put(self, key, value, ttl=None):
            if self.down:
                raise URLError("down")
            self.values[key] = json.dumps(value)
            return True

        def add(self, key, value, ttl=None):
            return key not in self.values and self.put(key, value)

        def claim(self, status, day=DAY):
            self.put(f"digest:claim:{day}", {"status": status, "owner": "x"})

        def assess(self, day=DAY, send="failure"):
            output = tmp_path / "output"
            output.write_text("")
            monkeypatch.setenv("GITHUB_OUTPUT", str(output))
            monkeypatch.setenv("RUN_DAY", day)
            monkeypatch.setenv("SEND_OUTCOME", send)
            digest_recovery.assess()
            return output.read_text() == "retry=true\n"

    store = Store()
    for module in (digest_claim, digest_recovery):
        monkeypatch.setattr(module, "kv_get_raw", store.get)
        monkeypatch.setattr(module, "kv_set_if_absent", store.add)
        monkeypatch.setattr(module, "now_local", lambda: store.now)
    monkeypatch.setattr(digest_recovery, "kv_set", store.put)
    monkeypatch.setattr(digest_recovery, "staged_for", lambda day: store.staged)
    monkeypatch.setattr(digest_recovery, "load_state", lambda: store.state)
    monkeypatch.setattr(digest_recovery, "send_alert", store.alerts.append)
    monkeypatch.setenv("KV_REST_API_URL", "https://kv.invalid")
    monkeypatch.setenv("KV_REST_API_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/digest")
    monkeypatch.setenv("GITHUB_RUN_ID", "41")
    return store


@pytest.mark.parametrize("send", ["failure", "skipped", ""])
def test_a_proven_unsent_failure_is_retried_quietly(world, send):
    assert world.assess(send=send)
    assert world.alerts == []
    assert CLAIM not in world.values


def test_the_second_failure_alerts_once_and_never_retries(world):
    assert world.assess()
    assert not world.assess()
    assert not world.assess()
    (alert,) = world.alerts
    assert "nothing was sent" in alert and "28-Dec-2026" in alert
    assert "https://github.com/example/digest/actions/runs/41" in alert


@pytest.mark.parametrize("status", ["sending", "claimed", "ambiguous_delivery"])
def test_a_possible_send_is_never_retried(world, status):
    world.claim(status)
    assert not world.assess()
    (alert,) = world.alerts
    assert "may or may not have reached you" in alert


def test_a_sent_digest_with_a_lost_record_is_not_retried(world):
    world.claim("delivered")
    assert not world.assess(send="success")
    (alert,) = world.alerts
    assert "was sent" in alert and "won't be sent twice" in alert


def test_a_decided_quiet_day_does_not_pay_for_a_second_ranking(world):
    assert not world.assess(send="success")
    (alert,) = world.alerts
    assert "nothing to send" in alert


def test_an_unreadable_store_is_not_proof(world):
    world.down = True
    assert not world.assess()
    (alert,) = world.alerts
    assert "can't tell whether it was sent" in alert


@pytest.mark.parametrize("raw", ["not json", "[]", "{}", '{"status": "new"}'])
def test_a_malformed_claim_is_not_proof(world, raw):
    world.values[CLAIM] = raw
    assert not world.assess()
    assert "can't tell" in world.alerts[0]


@pytest.mark.parametrize("blocker", ["staged", "previous", "locked"])
def test_nothing_sent_but_blocked_goes_to_the_owner(world, blocker):
    if blocker == "staged":
        world.staged = "digest-stage/40-abc"
    elif blocker == "previous":
        world.claim("sending", "2026-12-27")
    else:
        world.claim("pre_delivery_failed")
    assert not world.assess()
    assert "nothing was sent" in world.alerts[0]


def test_a_failure_before_noon_or_after_a_recorded_day_stays_silent(world):
    world.state = {"last_daily_date": DAY}
    assert not world.assess()
    world.state = {"last_daily_date": "2026-12-27"}
    world.now = world.now.replace(hour=9)
    assert not world.assess()
    assert world.alerts == []
    # The noon run must still have its own retry.
    world.now = world.now.replace(hour=12)
    assert world.assess()


@pytest.mark.parametrize("status", ["delivered", "sending", None])
@pytest.mark.parametrize("recorded", [DAY, "2026-12-29"])
def test_a_later_failure_on_a_published_day_stays_silent(world, status, recorded):
    if status:
        world.claim(status)
    world.state = {"last_daily_date": recorded}
    assert not world.assess(send="")
    assert world.alerts == []


def test_a_failure_that_crossed_midnight_is_reported_but_not_retried(world):
    world.now = datetime(2026, 12, 29, 0, 20, tzinfo=DIGEST_TIMEZONE)
    assert not world.assess()
    assert "28-Dec-2026" in world.alerts[0]


@pytest.mark.parametrize("approved", [True, False])
def test_only_an_approved_retry_is_started_and_never_forced(monkeypatch, approved):
    calls = []

    def api(*args):
        calls.append(args)
        return json.dumps({"artifacts": [{"name": "digest-retry"}] if approved else []})

    monkeypatch.setattr(digest_recovery, "_api", api)
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/digest")
    monkeypatch.setenv("FAILED_RUN_ID", "41")
    digest_recovery.restart()
    assert "/runs/41/artifacts" in calls[0][0]
    starts = [c for c in calls if "POST" in c]
    assert len(starts) == int(approved)
    if approved:
        assert starts[0][2].endswith("/workflows/daily-news.yml/dispatches")
        assert starts[0][3:] == ("-f", "ref=main")


def test_the_command_line_rejects_anything_else(monkeypatch):
    monkeypatch.setattr("sys.argv", ["digest_recovery", "force"])
    assert digest_recovery.main() == 2


class TestAlert:
    @pytest.fixture
    def chat(self, monkeypatch):
        sent = []
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "SECRET")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "7")

        def opened(request, timeout):
            sent.append(json.loads(request.data))
            return io.BytesIO(b'{"ok": true}')

        monkeypatch.setattr(owner_alert, "urlopen", opened)
        return sent

    def test_it_is_labelled_and_plain_text(self, chat):
        owner_alert.send_alert("The run_id [failed]")
        (body,) = chat
        assert body["chat_id"] == "7" and "parse_mode" not in body
        assert body["text"] == owner_alert.HEADER + "\n\nThe run_id [failed]"

    @pytest.mark.parametrize("text", ["", "  ", "x" * 1001])
    def test_it_refuses_an_empty_or_long_text(self, chat, text):
        with pytest.raises(owner_alert.AlertError):
            owner_alert.send_alert(text)
        assert chat == []

    def test_it_needs_credentials(self, chat, monkeypatch):
        monkeypatch.delenv("TELEGRAM_CHAT_ID")
        with pytest.raises(owner_alert.AlertError):
            owner_alert.send_alert("text")
        assert chat == []

    def test_a_failure_never_shows_the_token(self, chat, monkeypatch):
        def refuse(request, timeout):
            raise URLError(request.full_url)

        monkeypatch.setattr(owner_alert, "urlopen", refuse)
        with pytest.raises(owner_alert.AlertError) as caught:
            owner_alert.send_alert("text")
        assert "SECRET" not in str(caught.value)
        assert caught.value.__suppress_context__

    def test_a_refusal_is_an_error(self, chat, monkeypatch):
        monkeypatch.setattr(
            owner_alert, "urlopen", lambda r, timeout: io.BytesIO(b'{"ok": false}')
        )
        with pytest.raises(owner_alert.AlertError):
            owner_alert.send_alert("text")


def test_no_job_holds_both_the_live_secrets_and_the_right_to_start_runs():
    live = (WORKFLOWS / "daily-news.yml").read_text(encoding="utf-8")
    recover = live.split("\n  recover:\n")[1].split("\n  publish:\n")[0]
    assert "secrets.TELEGRAM_BOT_TOKEN" in recover
    assert re.search(r"permissions:\n      contents: read\n    steps:", recover)
    assert (
        "needs.send-news.result == 'failure'" in recover and "!cancelled()" in recover
    )
    assert "OPENAI" not in recover and "main.py" not in recover
    retry = (WORKFLOWS / "retry-digest.yml").read_text(encoding="utf-8")
    assert "${{ secrets" not in retry and "force=" not in retry
    assert (
        re.search(r'workflows: \["(.+)"\]', retry)[1]
        == re.search(r"^name: (.+)$", live, re.MULTILINE)[1]
    )
    assert f"name: {digest_recovery.RETRY_ARTIFACT}\n" in recover
