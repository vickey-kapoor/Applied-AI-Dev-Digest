import importlib.util
from dataclasses import replace
from datetime import date, datetime, timezone
from unittest.mock import Mock, patch

import pytest

from src.delivery_audit import DeliveryAuditEvent, reconcile_delivery_audit

DAY = date(2026, 12, 15)
NOW = datetime(2026, 12, 15, 13, 30, tzinfo=timezone.utc)
EVENT = DeliveryAuditEvent(DAY, "a" * 32, "delivered", NOW)
CLAIM = replace(EVENT, event_type="claimed")


@pytest.fixture
def archive_replay():
    # The measured base has the queue and audit schema but no replay service.
    if importlib.util.find_spec("src.archive_replay") is None:
        return None
    from src import archive_replay

    return archive_replay


def test_archive_replay_rereads_conflicts_and_confirms_exact_events(archive_replay):
    assert archive_replay is not None
    service = archive_replay
    concurrent = reconcile_delivery_audit("", [CLAIM])
    final = reconcile_delivery_audit(concurrent, [EVENT])
    read = Mock(
        side_effect=[
            service.AuditRevision("1" * 40, ""),
            service.AuditRevision("2" * 40, concurrent),
            service.AuditRevision("3" * 40, final),
        ]
    )
    write = Mock(side_effect=[False, True])
    with (
        patch.object(
            service, "pending_archive_events", return_value=[EVENT]
        ) as pending,
        patch.object(service, "confirm_archived_event", return_value=True) as confirm,
    ):
        assert service.replay_delivery_audit("shadow", DAY, read, write) == "3" * 40
    pending.assert_called_once_with("shadow", DAY)
    assert [call.args for call in write.call_args_list] == [
        ("1" * 40, reconcile_delivery_audit("", [EVENT])),
        ("2" * 40, final),
    ]
    confirm.assert_called_once_with("shadow", EVENT, "3" * 40)


def test_archive_replay_is_idempotent_after_booking_failure(archive_replay):
    assert archive_replay is not None
    service = archive_replay
    final = reconcile_delivery_audit("", [CLAIM, EVENT])
    read = Mock(
        side_effect=[
            service.AuditRevision("1" * 40, ""),
            service.AuditRevision("2" * 40, final),
            service.AuditRevision("2" * 40, final),
        ]
    )
    write = Mock(return_value=True)
    with (
        patch.object(
            service, "pending_archive_events", side_effect=[[CLAIM, EVENT], [EVENT], []]
        ),
        patch.object(
            service, "confirm_archived_event", side_effect=[True, OSError, True]
        ) as confirm,
    ):
        with pytest.raises(OSError):
            service.replay_delivery_audit("shadow", DAY, read, write)
        assert service.replay_delivery_audit("shadow", DAY, read, write) == "2" * 40
        assert service.replay_delivery_audit("shadow", DAY, read, write) is None
    write.assert_called_once_with("1" * 40, final)
    assert [call.args[1] for call in confirm.call_args_list] == [CLAIM, EVENT, EVENT]


def test_archive_replay_fails_closed_on_unconfirmed_or_bad_history(archive_replay):
    assert archive_replay is not None
    service = archive_replay
    initial = service.AuditRevision("1" * 40, "")
    with (
        patch.object(service, "pending_archive_events", return_value=[EVENT]),
        patch.object(service, "confirm_archived_event") as confirm,
    ):
        for read, write, error in (
            (Mock(return_value=initial), Mock(return_value=False), "retry limit"),
            (Mock(return_value=initial), Mock(return_value=True), "did not confirm"),
            (
                Mock(side_effect=[initial, service.AuditRevision("2" * 40, "")]),
                Mock(return_value=True),
                "did not confirm",
            ),
            (
                Mock(
                    side_effect=[
                        service.AuditRevision(
                            "1" * 40, reconcile_delivery_audit("", [CLAIM])
                        ),
                        service.AuditRevision(
                            "2" * 40, reconcile_delivery_audit("", [EVENT])
                        ),
                    ]
                ),
                Mock(return_value=True),
                "did not confirm",
            ),
            (
                Mock(return_value=initial),
                Mock(return_value=None),
                "write acknowledgement",
            ),
            (
                Mock(return_value=service.AuditRevision("bad", "")),
                Mock(),
                "durable audit revision",
            ),
            (
                Mock(return_value=service.AuditRevision("1" * 40, "{}")),
                Mock(),
                "Invalid archived",
            ),
        ):
            with pytest.raises((ValueError, RuntimeError), match=error):
                service.replay_delivery_audit("shadow", DAY, read, write)
            if error == "retry limit":
                assert write.call_count == 3 and read.call_count == 4
        with pytest.raises(OSError):
            service.replay_delivery_audit(
                "shadow", DAY, Mock(return_value=initial), Mock(side_effect=OSError)
            )
        conflicting = reconcile_delivery_audit(
            "", [replace(EVENT, occurred_at=NOW.replace(hour=14))]
        )
        with pytest.raises(ValueError, match="Conflicting"):
            service.replay_delivery_audit(
                "shadow",
                DAY,
                Mock(return_value=service.AuditRevision("2" * 40, conflicting)),
                Mock(),
            )
        confirm.assert_not_called()

        confirm.return_value = False
        final = reconcile_delivery_audit("", [EVENT])
        with pytest.raises(RuntimeError, match="disappeared"):
            service.replay_delivery_audit(
                "shadow",
                DAY,
                Mock(return_value=service.AuditRevision("3" * 40, final)),
                Mock(),
            )
