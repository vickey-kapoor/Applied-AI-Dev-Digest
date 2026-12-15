import unittest
from unittest.mock import patch
from publication import DATA, validate
from enforce import enforce


class PublicationTests(unittest.TestCase):
    state = {"last_daily_at": "2026-12-14T12:00:00-06:00", "last_daily_date": "2026-12-14"}
    receipt = {"workflow_run_id": "42", "telegram_sent": True}

    def test_publication_scope(self):
        for paths in [[], ["main.py"], [*DATA, ".github/workflows/ci.yml"], ["data/unknown"]]:
            with self.assertRaises(ValueError):
                validate(paths, {"digests": [self.receipt]}, self.state, "42")

    def test_publication_receipt(self):
        for sent in [True, False]:
            validate(DATA, {"digests": [dict(self.receipt, telegram_sent=sent)]}, self.state, "42")
        for records in [[], [self.receipt] * 2, [dict(self.receipt, workflow_run_id="99")],
                        [dict(self.receipt, telegram_sent="true")]]:
            with self.assertRaises(ValueError):
                validate(DATA, {"digests": records}, self.state, "42")

    @patch("enforce.send")
    def test_denied_report_is_archived_without_merging(self, send):
        record = dict(pr=4, base="a"*40, head="b"*40, run=1, attempt=1)
        enforce({"decision": "FAIL"}, record, {"conclusion": "success"}, "org/repo", "merge")
        self.assertEqual([c.args[1]["state"] for c in send.call_args_list], ["pending", "failure"])
