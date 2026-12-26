"""Exercise safe CLI diagnostics without changing the legacy error contract."""

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "phase4_test_support", Path(__file__).with_name("test_phase4.py")
)
assert _spec is not None and _spec.loader is not None
_test_support = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_test_support)
START, api, inputs, setup_run = (
    _test_support.START,
    _test_support.api,
    _test_support.inputs,
    _test_support.setup_run,
)


def test_main_redacts_reviewed_history_scope_failure(monkeypatch, capsys):
    app = api()
    run, _ = setup_run(monkeypatch)
    run("collect", "04:30", START)
    inputs(START - timedelta(days=1), [])
    created = datetime(2026, 3, 6, 11, tzinfo=UTC)
    real_run = app._run

    def run_with_fixed_clock(stage, created_at, _clock):
        return real_run(stage, created_at, lambda: created)

    monkeypatch.setattr(app, "_run", run_with_fixed_clock)
    monkeypatch.setattr(sys, "argv", ["app", "process", created.isoformat()])
    assert app.main() == 1
    report = json.loads(capsys.readouterr().out)
    assert report == {
        "status": "unavailable",
        "error": "reviewed_history_scope_mismatch",
    }
    assert "Shadow history scope mismatch" not in json.dumps(report)


@pytest.mark.parametrize(
    ("exception", "expected"),
    [
        (json.JSONDecodeError("secret", "secret", 0), "malformed_json"),
        (KeyError("secret"), "missing_required_field"),
        (ValueError("Missing frozen snapshot"), "snapshot_missing"),
        (ValueError("user supplied text"), None),
        (ValueError({"secret": "value"}), None),
        (ValueError("one", "two"), None),
    ],
)
def test_main_reports_fixed_categories_and_preserves_generic_contract(
    monkeypatch, capsys, exception, expected
):
    app = api()
    monkeypatch.setattr(sys, "argv", ["app", "process", "2026-03-06T10:00:00+00:00"])

    def fail(*_):
        raise exception

    monkeypatch.setattr(app, "_run", fail)
    assert app.main() == 1
    report = json.loads(capsys.readouterr().out)
    expected_report = {"status": "unavailable"}
    if expected is not None:
        expected_report["error"] = expected
    assert report == expected_report
    assert "secret" not in json.dumps(report)


def test_main_does_not_stringify_unexpected_exceptions(monkeypatch, capsys):
    app = api()
    monkeypatch.setattr(sys, "argv", ["app", "process", "2026-03-06T10:00:00+00:00"])

    class UnprintableError(RuntimeError):
        def __str__(self):
            raise AssertionError("exception text must not be requested")

    def fail(*_):
        raise UnprintableError("secret value")

    monkeypatch.setattr(app, "_run", fail)
    assert app.main() == 1
    output = capsys.readouterr().out
    assert json.loads(output) == {"status": "unavailable"}
    assert "secret" not in output


def test_main_keeps_unrelated_os_errors_redacted(monkeypatch, capsys):
    app = api()
    monkeypatch.setattr(sys, "argv", ["app", "process", "2026-03-06T10:00:00+00:00"])

    def fail(*_):
        raise OSError("sensitive filesystem detail")

    monkeypatch.setattr(app, "_run", fail)
    assert app.main() == 1
    output = capsys.readouterr().out
    assert json.loads(output) == {"status": "unavailable"}
    assert "sensitive filesystem detail" not in output


def test_successful_main_output_is_unchanged(monkeypatch, capsys):
    app = api()
    monkeypatch.setattr(sys, "argv", ["app", "process", "2026-03-06T10:00:00+00:00"])
    monkeypatch.setattr(app, "_run", lambda *_: {"status": "inactive"})
    assert app.main() == 0
    assert json.loads(capsys.readouterr().out) == {"status": "inactive"}
