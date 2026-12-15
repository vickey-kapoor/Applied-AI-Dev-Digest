import importlib.util
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest


SLOT = datetime(2026, 12, 15, 10, tzinfo=timezone.utc)


def entrypoint():
    assert importlib.util.find_spec("src.collect_digest"), (
        "Collection entrypoint is missing"
    )
    from src import collect_digest

    return collect_digest


def test_collection_entrypoint_retries_the_same_slot_with_a_redacted_summary():
    module = entrypoint()
    adapters = {name: Mock() for name in ["feed", "degraded", "missing"]}
    manifest = {
        "observations": {
            "feed": {
                "status": "confirmed",
                "attempted": 1,
                "failed": 0,
                "revision_ids": ["internal"],
            },
            "degraded": {
                "status": "evidence_failed",
                "attempted": 2,
                "failed": 1,
                "url": "private",
            },
        }
    }
    equivalent = SLOT.astimezone(timezone(-timedelta(hours=6)))
    with (
        patch.object(module, "run_collection", return_value=manifest) as run,
        patch.object(
            module, "curated_blog_adapters", return_value=adapters
        ) as registry,
    ):
        first = module.collect_digest("shadow", SLOT)
        retry = module.collect_digest("shadow", equivalent, adapters=adapters)
    registry.assert_called_once_with()
    assert run.call_count == 2
    assert run.call_args_list[0] == run.call_args_list[1]
    assert run.call_args.args == (
        "shadow",
        module.collection_run_id(SLOT),
        SLOT,
        adapters,
    )
    assert (
        first
        == retry
        == {
            "run_id": "blogs:2026-12-15T10:00:00+00:00",
            "scheduled_at": "2026-12-15T10:00:00+00:00",
            "status": "incomplete",
            "sources": {
                "feed": {"status": "confirmed", "attempted": 1, "failed": 0},
                "degraded": {"status": "evidence_failed", "attempted": 2, "failed": 1},
                "missing": {"status": "pending", "attempted": 0, "failed": 0},
            },
        }
    )


def test_collection_entrypoint_rejects_missing_scope_and_invalid_observations():
    module = entrypoint()
    with patch.object(module, "run_collection") as run:
        with pytest.raises(ValueError, match="namespace"):
            module.collect_digest(" ", SLOT, adapters={})
        with pytest.raises(ValueError, match="timezone"):
            module.collect_digest("shadow", SLOT.replace(tzinfo=None), adapters={})
        with pytest.raises(ValueError, match="registry"):
            module.collect_digest("shadow", SLOT, adapters={})
        run.assert_not_called()
        run.return_value = {
            "observations": {
                "feed": {"status": "confirmed", "attempted": 0, "failed": 1}
            }
        }
        with pytest.raises(ValueError, match="observation"):
            module.collect_digest("shadow", SLOT, adapters={"feed": Mock()})


@pytest.mark.parametrize(
    ("status", "code"), [("confirmed", 0), ("incomplete", 1), ("raise", 1)]
)
def test_collection_cli_reports_success_or_failure_without_leaking_exception(
    capsys, status, code
):
    module = entrypoint()
    args = [
        "collect_digest",
        "--namespace",
        "shadow",
        "--scheduled-for",
        SLOT.isoformat(),
    ]
    with patch("sys.argv", args), patch.object(module, "collect_digest") as collect:
        collect.return_value = {"status": status}
        if status == "raise":
            collect.side_effect = OSError("raw credentials and cursor")
        assert module.main() == code
        collect.assert_called_once_with("shadow", SLOT)
    data = json.loads(capsys.readouterr().out)
    if status == "raise":
        assert data == {"status": "failed", "reason": "collection_run_unavailable"}
    else:
        assert data == {"status": status}


def test_collection_cli_rejects_a_naive_slot_without_entering_workflow(capsys):
    module = entrypoint()
    args = [
        "collect_digest",
        "--namespace",
        "shadow",
        "--scheduled-for",
        "2026-12-15T10:00:00",
    ]
    with patch("sys.argv", args), patch.object(module, "collect_digest") as collect:
        with pytest.raises(SystemExit) as error:
            module.main()
        assert error.value.code == 2
        collect.assert_not_called()
    assert "timestamp with an offset" in capsys.readouterr().err
