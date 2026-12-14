"""Tests for src/digest_claim.py — the one-send-per-day claim.

The duplicate these guard against: two runs that overlap, where the loser's
committed state file predates the winner's send. See the module docstring.
"""

import logging
import sys
from unittest.mock import patch

import pytest

from src import digest_claim


@pytest.fixture(autouse=True)
def restore_log_streams():
    """The CLI re-points the app logger at stderr, which is global state.

    Left in place it outlives the test: pytest closes its captured stderr at
    teardown and the next flush raises on a closed file.
    """
    app = logging.getLogger("ai_research_digest")
    original = list(app.handlers)
    yield
    for handler in list(app.handlers):
        if handler not in original:
            # Assigned rather than closed: the handler holds capsys's stderr,
            # which capsys closes, and any flush of it raises.
            handler.stream = sys.__stderr__
            app.removeHandler(handler)
    app.handlers = original


@pytest.fixture(autouse=True)
def kv_env(monkeypatch):
    monkeypatch.setenv("KV_REST_API_URL", "https://kv.example.com")
    monkeypatch.setenv("KV_REST_API_TOKEN", "test-token")


class TestClaimToday:
    def test_winner_may_send(self):
        with patch("src.digest_claim.kv_set_if_absent", return_value=True) as nx:
            assert digest_claim.claim_today() is True
        assert nx.call_args[0][0].startswith("digest:claim:")

    def test_loser_may_not_send(self):
        with patch("src.digest_claim.kv_set_if_absent", return_value=False):
            assert digest_claim.claim_today() is False

    def test_only_one_of_two_concurrent_runs_wins(self):
        """What the real bug looked like: both runs read the day as unsent."""
        store: dict[str, object] = {}

        def fake_nx(key, value, ttl_seconds=None):
            if key in store:
                return False
            store[key] = value
            return True

        with patch("src.digest_claim.kv_set_if_absent", side_effect=fake_nx):
            first = digest_claim.claim_today()
            second = digest_claim.claim_today()

        assert [first, second] == [True, False]

    def test_the_key_is_dated_so_tomorrow_is_a_new_day(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        chicago = ZoneInfo("America/Chicago")
        with patch("src.digest_claim.kv_set_if_absent", return_value=True) as nx:
            with patch(
                "src.digest_claim.now_local",
                return_value=datetime(2026, 10, 20, 12, 1, tzinfo=chicago),
            ):
                digest_claim.claim_today()
            with patch(
                "src.digest_claim.now_local",
                return_value=datetime(2026, 10, 21, 12, 1, tzinfo=chicago),
            ):
                digest_claim.claim_today()

        assert nx.call_args_list[0][0][0] == "digest:claim:2026-10-20"
        assert nx.call_args_list[1][0][0] == "digest:claim:2026-10-21"

    def test_the_claim_carries_a_ttl(self):
        """A run killed mid-send must not claim the day forever."""
        with patch("src.digest_claim.kv_set_if_absent", return_value=True) as nx:
            digest_claim.claim_today()
        ttl = nx.call_args[0][2] if len(nx.call_args[0]) > 2 else nx.call_args[1]["ttl_seconds"]
        assert ttl == digest_claim.CLAIM_TTL_SECONDS
        assert ttl > 86400, "the TTL must outlast a day's run, not cut it short"

    def test_force_never_deletes_or_bypasses_existing_claim(self):
        with patch("src.digest_claim.kv_set_if_absent", return_value=False):
            assert digest_claim.claim_today(force=True) is False

    def test_an_unconfigured_kv_fails_closed_by_default_even_locally(self, monkeypatch):
        monkeypatch.delenv("KV_REST_API_URL", raising=False)
        monkeypatch.delenv("KV_REST_API_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        monkeypatch.delenv("REQUIRE_DURABLE_CLAIM", raising=False)
        monkeypatch.delenv("ALLOW_UNCLAIMED_LOCAL_SEND", raising=False)
        with patch("src.digest_claim.kv_set_if_absent") as nx:
            assert digest_claim.claim_today() is False
        assert not nx.called


class TestReleaseToday:
    def test_release_deletes_only_owned_pre_delivery_failed_claim(self):
        raw = '{"owner": "run-1", "status": "pre_delivery_failed"}'
        with patch("src.digest_claim.kv_get_raw", return_value=raw), \
                patch("src.digest_claim.kv_compare_and_delete", return_value=True) as cas_del:
            assert digest_claim.release_today(owner="run-1") is True
        assert cas_del.call_args[0][0].startswith("digest:claim:")
        assert cas_del.call_args[0][1] == raw

    def test_release_refuses_to_delete_sending_claimed_ambiguous_delivered_or_malformed(self):
        for raw in (
            '{"owner": "run-1", "status": "sending"}',
            '{"owner": "run-1", "status": "claimed"}',
            '{"owner": "run-1", "status": "ambiguous_delivery"}',
            '{"owner": "run-1", "status": "delivered"}',
            '{"owner": "run-1"}',
            'not-json',
            None,
        ):
            with patch("src.digest_claim.kv_get_raw", return_value=raw), \
                    patch("src.digest_claim.kv_compare_and_delete") as cas_del:
                assert digest_claim.release_today(owner="run-1") is False
            assert not cas_del.called

    def test_release_refuses_wrong_owner(self):
        raw = '{"owner": "run-1", "status": "pre_delivery_failed"}'
        with patch("src.digest_claim.kv_get_raw", return_value=raw), \
                patch("src.digest_claim.kv_compare_and_delete") as cas_del:
            assert digest_claim.release_today(owner="run-2") is False
        assert not cas_del.called

    def test_release_fails_closed_when_status_unreadable(self):
        with patch("src.digest_claim.kv_get_raw", side_effect=OSError("kv unreachable")), \
                patch("src.digest_claim.kv_compare_and_delete") as cas_del:
            assert digest_claim.release_today(owner="run-1") is False
        assert not cas_del.called

    def test_release_is_a_no_op_without_kv(self, monkeypatch):
        monkeypatch.delenv("KV_REST_API_URL", raising=False)
        monkeypatch.delenv("KV_REST_API_TOKEN", raising=False)
        with patch("src.digest_claim.kv_compare_and_delete") as cas_del:
            assert digest_claim.release_today() is False
        assert not cas_del.called


class TestCli:
    """The workflow captures stdout into $GITHUB_OUTPUT, so stdout is a
    contract: the decision and nothing else."""

    def test_claim_prints_only_the_decision(self, capsys, monkeypatch):
        monkeypatch.setattr("sys.argv", ["digest_claim", "claim"])
        with patch("src.digest_claim.kv_set_if_absent", return_value=True):
            assert digest_claim.main() == 0
        assert capsys.readouterr().out == "true\n"

    def test_a_declined_claim_still_exits_zero(self, capsys, monkeypatch):
        """A non-zero exit would read as a broken step rather than a decision."""
        monkeypatch.setattr("sys.argv", ["digest_claim", "claim"])
        with patch("src.digest_claim.kv_set_if_absent", return_value=False):
            assert digest_claim.main() == 0
        assert capsys.readouterr().out == "false\n"

    def test_kv_logging_does_not_reach_stdout(self, capsys, monkeypatch):
        """kv_client logs to stdout by default, which would corrupt the output."""
        monkeypatch.setattr("sys.argv", ["digest_claim", "claim"])

        def log_and_win(*args, **kwargs):
            logging.getLogger("ai_research_digest.kv_client").info("KV SET x NX")
            return True

        with patch("src.digest_claim.kv_set_if_absent", side_effect=log_and_win):
            digest_claim.main()
        assert capsys.readouterr().out == "true\n"

    def test_force_flag_cannot_override_claimed_day(self, capsys, monkeypatch):
        monkeypatch.setattr("sys.argv", ["digest_claim", "claim", "--force"])
        with patch("src.digest_claim.kv_set_if_absent", return_value=False):
            assert digest_claim.main() == 0
        assert capsys.readouterr().out == "false\n"

    def test_release_prints_nothing(self, capsys, monkeypatch):
        monkeypatch.setattr("sys.argv", ["digest_claim", "release", "--owner", "run-1"])
        raw = '{"owner": "run-1", "status": "pre_delivery_failed"}'
        with patch("src.digest_claim.kv_get_raw", return_value=raw), \
                patch("src.digest_claim.kv_compare_and_delete", return_value=True):
            assert digest_claim.main() == 0
        assert capsys.readouterr().out == ""

    def test_an_unknown_command_is_a_usage_error(self, monkeypatch):
        monkeypatch.setattr("sys.argv", ["digest_claim", "nonsense"])
        assert digest_claim.main() == 2
