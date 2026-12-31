"""A failed stage says what went wrong and where, without private content."""

import importlib.util
import json
from unittest.mock import Mock

import pytest

from tests.morning_support import World

SECRET = "https://user:token@example.com/private"


def found(err):
    lines = err.splitlines()
    return [line[7:] for line in lines if line.startswith("Cause: ")]


def causes(report):
    return " | ".join(report["causes"])


@pytest.fixture
def stage(monkeypatch, tmp_path, capsys):
    from src import morning

    world = World(monkeypatch, tmp_path)

    def run(name, **changes):
        runtime = world.runtime(**changes)
        monkeypatch.setattr(morning, "from_environment", lambda _: runtime)
        code = morning.main([name], {})
        out, err = capsys.readouterr()
        assert SECRET not in out + err and "token" not in out + err
        return code, {**json.loads(out), "causes": found(err)}

    return world, run


def test_a_failed_model_call_names_its_error(stage):
    world, run = stage
    run("collect")
    world.at(5).model.chat.completions.create.side_effect = TimeoutError(SECRET)
    code, report = run("prepare")
    assert code == 1 and report["reason"] == "assessment_failed"
    assert "TimeoutError at " in causes(report)
    assert "editorial_model.assess_editorial_pool:" in causes(report)


def test_unavailable_storage_names_its_error(stage):
    world, run = stage
    world.ready().redis.fail = lambda _: True
    code, report = run("deliver")
    assert code == 1
    assert "Error" in causes(report) and "kv_client." in causes(report)


def test_an_unreadable_archive_names_its_error(stage, tmp_path):
    from src.git_digest_archive import DigestArchive

    world, run = stage
    world.ready()
    world.run("deliver")
    world.at(5, days=1)
    code, report = run("prepare", archive=DigestArchive(tmp_path / "missing.git"))
    assert code == 1 and report["reason"] == "archive_unsettled"
    assert "CalledProcessError at " in causes(report)


def test_an_unclear_send_names_its_error(stage):
    world, run = stage
    world.ready().post.side_effect = OSError(SECRET)
    _, report = run("deliver")
    assert report["status"] != "delivered"
    assert "Error" in causes(report)


def test_a_failed_source_is_named_with_its_status(stage):
    import requests

    world, run = stage
    (source,) = world.sources
    refused = requests.HTTPError(SECRET, response=Mock(status_code=403))
    world.sources = {source: Mock(side_effect=refused)}
    _, report = run("collect")
    assert f"{source}: HTTPError 403" in causes(report)


def test_a_healthy_stage_reports_no_errors(stage):
    world, run = stage
    assert run("collect")[1]["causes"] == []
    world.at(5)
    code, report = run("prepare")
    assert code == 0 and report["causes"] == []
    world.at(7, 30)
    code, report = run("deliver")
    assert code == 0 and report["causes"] == []


def test_a_trial_says_why_it_failed(monkeypatch, capsys):
    from src import morning_trial

    def broken(_):
        raise ValueError(SECRET)

    monkeypatch.setattr(morning_trial, "from_environment", broken)
    assert morning_trial.main(["prepare"], {}) == 1
    (cause,) = found(capsys.readouterr().err) or [""]
    assert cause.startswith("ValueError at morning_trial.main:")


def test_a_note_keeps_types_and_places_only():
    assert importlib.util.find_spec("src.failure_notes"), "Failure notes are required"
    from src import failure_notes
    from src.url_guard import check_url_shape

    failure_notes.drain()
    try:
        try:
            check_url_shape("file:///private")
        except ValueError as error:
            raise RuntimeError(SECRET) from error
    except RuntimeError as error:
        failure_notes.note(error)
        failure_notes.note(error)
    (text,) = failure_notes.drain()
    assert text == "RuntimeError, caused by UnsafeUrlError"
    assert failure_notes.drain() == []
