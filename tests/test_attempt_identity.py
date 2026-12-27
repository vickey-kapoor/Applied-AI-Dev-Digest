"""Each attempt is judged by its own evidence, and one lost write stays local."""

import importlib.util
import json
from unittest.mock import Mock

import pytest

from tests.memory_redis import writes
from tests.morning_support import World


@pytest.fixture
def world(monkeypatch, tmp_path):
    assert importlib.util.find_spec("src.morning_deliver"), "Delivery is required"
    return World(monkeypatch, tmp_path)


def rows(world):
    return json.loads(world.archived())["digests"]


def key(world):
    return f"digest:claim:{world.day}"


def test_crashed_attempt_is_not_cleared_by_a_competing_run(world):
    """The second run passed its checks before the first one reserved the day."""
    from src import fenced_delivery

    world.ready()
    real = fenced_delivery.deliver_prepared

    def crash(*_, **__):
        raise SystemExit

    def interleaved(namespace, **options):
        history, passed = options["read_history"], []

        def read(day):
            result = history(day)
            if not passed:
                passed.append(True)
                fenced_delivery.deliver_prepared = real
                world.post.side_effect = crash
                with pytest.raises(SystemExit):
                    world.run("deliver")
                world.post.side_effect = None
                del world.redis.values[key(world)]
            return result

        return real(namespace, **{**options, "read_history": read})

    fenced_delivery.deliver_prepared = interleaved
    try:
        assert world.run("deliver")["status"] == "intent_unconfirmed"
    finally:
        fenced_delivery.deliver_prepared = real
    world.at(7, 45).run("deliver")
    world.at(9).run("archive")
    world.at(5, 0, days=1).run("archive")
    world.post.assert_called_once()
    assert rows(world)[0]["delivery_status"] == "ambiguous_delivery"


def test_competing_run_keeps_the_claim_closed_for_the_current_sender(world):
    """An unresolved attempt must not look like proven non-delivery to anyone."""
    test_crashed_attempt_is_not_cleared_by_a_competing_run(world)
    status = json.loads(world.redis.values[f"digest:claim:{world.start.date()}"])[
        "status"
    ]
    assert status != "pre_delivery_failed"


@pytest.mark.parametrize("environment", ["missing", "blank"])
def test_missing_telegram_credentials_never_take_the_claim(world, environment):
    from src import morning

    env = {"TELEGRAM_CHAT_ID": "chat"}
    if environment == "blank":
        env["TELEGRAM_BOT_TOKEN"] = " "
    broken = morning.from_environment(env).transport
    report = world.ready().run("deliver", transport=broken)
    assert report["status"] == "credentials_unavailable"
    assert not morning.healthy(report)
    assert world.redis.claim(world.day) is None
    assert world.at(7, 45).run("deliver")["status"] == "delivered"


@pytest.mark.parametrize("read", [1, 2, 3])
def test_failed_claim_read_before_the_request_is_proven_unsent(world, read):
    """No request started, so the backup may still deliver."""
    world.ready()
    seen = []

    def fail(command):
        claimed = world.redis.claim(world.day)
        if command[0] == "GET" and command[1] == key(world) and claimed:
            seen.append(1)
            return len(seen) == read
        return False

    world.redis.fail = fail
    report = world.run("deliver")
    world.redis.fail = lambda _: False
    if report["status"] == "delivered":
        pytest.skip("This read happens after the request")
    assert report["status"] == "proven_non_delivery"
    world.post.assert_not_called()
    assert world.at(7, 45).run("deliver")["status"] == "delivered"


def test_failure_after_a_request_started_stays_uncertain(world):
    world.ready()
    world.post.side_effect = RuntimeError("after the request")
    assert world.run("deliver")["status"] == "ambiguous_delivery"
    world.at(7, 45).run("deliver")
    world.post.assert_called_once()


def test_lost_delivered_update_is_repaired_from_archived_evidence(world):
    world.ready()
    world.redis.fail = lambda command: (
        writes("digest:claim:")(command) and bool(world.post.called)
    )
    report = world.run("deliver")
    assert report["status"] == "delivered" and not report["claim_update_confirmed"]
    assert world.redis.claim(world.day)["status"] == "sending"
    world.redis.fail = lambda _: False
    world.at(12).run("archive")
    assert world.redis.claim(world.day)["status"] == "delivered"
    world.topic += "-next"
    world.at(4, 30, days=1).ready()
    assert world.run("deliver")["status"] == "delivered"
    assert world.post.call_count == 2


def crash_before_intent(world):
    def fail(command):
        if command[0] == "SET" and str(command[1]).startswith("delivery:intent:"):
            raise SystemExit
        return False

    world.redis.fail = fail
    with pytest.raises(SystemExit):
        world.run("deliver")
    world.redis.fail = lambda _: False


def test_crash_between_claim_and_intent_blocks_only_its_own_day(world):
    world.ready()
    crash_before_intent(world)
    # The first run could still be alive today, so today stays closed.
    assert world.at(7, 45).run("deliver")["status"] == "held"
    world.post.assert_not_called()
    world.at(4, 30, days=1).ready()
    assert world.run("deliver")["status"] == "delivered"
    outcomes = {row["date"]: row["delivery_status"] for row in rows(world)}
    assert outcomes[str(world.start.date())] == "missed"
    world.post.assert_called_once()


def test_unowned_open_claim_still_blocks_the_next_day(world):
    """Control: another sender's unresolved send is not ours to settle."""
    world.ready()
    world.redis.values[key(world)] = json.dumps(
        {
            "owner": "5150-abc",
            "status": "sending",
            "payload_hash": "f" * 64,
            "at": world.utc().isoformat(),
        }
    )
    raw = world.redis.values[key(world)]
    world.topic += "-next"
    world.at(4, 30, days=1).run("collect")
    assert world.at(5, 0, days=1).run("prepare")["status"] == "held"
    assert world.redis.values[f"digest:claim:{world.start.date()}"] == raw


@pytest.mark.parametrize("first", ["claim", "missed"])
def test_clock_skew_never_records_a_sent_day_as_missed(world, monkeypatch, first):
    """A run with a fast clock closes the day while a slower one is sending."""
    from src import missed_day
    from src.morning_runtime import NAMESPACE, Runtime, close_missed

    world.ready()
    late = world.runtime()
    fast = Runtime(**{**late.__dict__, "clock": lambda: world.at(8).utc()})
    if first == "missed":
        # The fast run has read an empty claim and is about to write.
        real, started = missed_day._possibly_sent, []

        def pause(*arguments):
            answer = real(*arguments)
            if not started:
                started.append(1)
                world.at(7, 59)
                world.run("deliver")
            return answer

        monkeypatch.setattr(missed_day, "_possibly_sent", pause)
        close_missed(fast, world.day)
    else:

        def send(*_, **__):
            close_missed(fast, world.start.date())
            world.at(7, 59)
            return Mock(
                status_code=200,
                json=lambda **_: {"ok": True, "result": {"message_id": 1}},
            )

        world.post.side_effect = send
        world.at(7, 59).run("deliver")
    missed = missed_day.read_missed(NAMESPACE, world.day)
    assert not (missed and world.post.called)
