"""Delivery proves the stored brief again before it takes the claim."""

import importlib.util
import json
from hashlib import sha256

import pytest

from tests.morning_support import World


@pytest.fixture
def world(monkeypatch, tmp_path):
    assert importlib.util.find_spec("src.morning_deliver"), "Delivery is required"
    return World(monkeypatch, tmp_path)


def record_key(world):
    (key,) = [
        key
        for key, raw in world.redis.values.items()
        if '"ready"' in raw and '"payload_sha256"' in raw
    ]
    return key


def change_payload(record):
    record["payload"] = record["payload"].replace("tool", "fool", 1)
    record["payload_sha256"] = sha256(record["payload"].encode()).hexdigest()


def change_brief_and_payload(record):
    """A consistent edit that adds a number the source does not contain."""
    from src.editorial_scope import BRIEF_NAMES
    from src.prepared_brief import render_brief

    brief = record["editorial"]["brief"]
    name = BRIEF_NAMES["what_changed"]
    brief[name] = "The runtime is now 97% faster at resuming tool calls."
    record["payload"] = render_brief(
        {short: brief[long] for short, long in BRIEF_NAMES.items()}
    )
    record["payload_sha256"] = sha256(record["payload"].encode()).hexdigest()


def fail_grounding(record):
    record["editorial"]["grounding_report"]["deterministic_checks_passed"] = False


def edit(path, value):
    def change(record):
        target = record
        for part in path[:-1]:
            target = target[part]
        if value is None:
            del target[path[-1]]
        else:
            target[path[-1]] = value

    return change


@pytest.mark.parametrize(
    "change",
    [
        change_payload,
        change_brief_and_payload,
        fail_grounding,
        edit(["editorial"], None),
        edit(["editorial", "decisions"], None),
        edit(["editorial", "brief"], None),
        edit(["editorial", "focus_area"], "unknown"),
        edit(["editorial", "policy_version"], "other"),
        edit(["editorial", "grounding_report"], None),
    ],
    ids=lambda change: change.__name__,
)
def test_altered_record_is_refused_and_does_not_block_later_mornings(world, change):
    world.ready()
    key = record_key(world)
    record = json.loads(world.redis.values[key])
    change(record)
    world.redis.values[key] = json.dumps(record)
    report = world.run("deliver")
    assert report["status"] == "invalid_record"
    assert world.redis.claim(world.day) is None
    world.post.assert_not_called()

    world.at(8).run("deliver")
    row = json.loads(world.archived())["digests"][0]
    assert row["delivery_status"] == "missed"
    world.topic += "-next"
    world.at(4, 30, days=1).ready()
    assert world.run("deliver")["status"] == "delivered"


def test_untouched_record_is_delivered(world):
    assert world.ready().run("deliver")["status"] == "delivered"
