"""An uncertain delivery may have arrived, so its event is not selected again."""

import json

import pytest

from src.digest_archive import bootstrap, delivered_identities
from src.json_exporter import _paper_id_for_item

URL = "https://example.org/paper"


@pytest.mark.parametrize(
    ("status", "excluded"),
    [
        ("ambiguous_delivery", {"event", "same-page"}),
        ("skipped", set()),
        ("failed", set()),
    ],
)
def test_only_a_possible_delivery_excludes_its_event(status, excluded):
    row = {
        "date": "2026-12-14",
        "run_at": "2026-12-14T13:30:00+00:00",
        "telegram_sent": False,
        "delivery_status": status,
        "top_paper_id": _paper_id_for_item({"url": URL}),
    }
    if status == "ambiguous_delivery":
        row["canonical_event_id"] = "event"
    files = bootstrap(json.dumps({"digests": [row]}).encode())
    pool = {"same-page": {"url": URL}, "new": {"url": "https://example.org/new"}}
    assert delivered_identities(files, pool) == excluded
