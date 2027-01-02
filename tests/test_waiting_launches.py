"""The morning digest also holds a good model launch that was passed over."""

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from src import json_exporter
from tests.morning_support import _ASSESSMENT, _DRAFT, World, model_reply

LAUNCH = "Mistral 5 open weights and an API endpoint are available to developers today."
STRONG = "The runtime stores tool identifiers before replay and skips completed calls."
WEAK = "The tracing library records tool identifiers for each of the completed calls."
OTHER = (
    "Our next open model ships open weights and an API endpoint for developers today."
)


class Mornings(World):
    """Run whole mornings with chosen articles and a scripted assessment."""

    def __init__(self, monkeypatch, tmp_path):
        super().__init__(monkeypatch, tmp_path)
        monkeypatch.setattr(json_exporter, "DATA_DIR", str(tmp_path))
        self.entries, self.scores, self.names = {}, {}, {LAUNCH: "Mistral 5"}
        self.unsupported = set()
        (self.source,) = self.sources

        def fetch(*_):
            from src.constants import OPENAI_CHANGELOG_URL
            from src.source_collection import ChangelogEntry, SourcePage

            items = [
                ChangelogEntry(
                    OPENAI_CHANGELOG_URL, at, f"openai-changelog:{key}", text
                )
                for text, (key, at) in self.entries.items()
            ]
            return SourcePage(tuple(items), None)

        self.sources = {self.source: fetch}

        def complete(**request):
            prompt = request["messages"][-1]["content"]
            required = request["response_format"]["json_schema"]["schema"]["required"]
            if "assessments" not in required:
                draft = dict(_DRAFT)
                if any(text in prompt for text in self.unsupported):
                    draft["what_changed"] = "It now scores 97.3% on SWE-bench."
                return model_reply(draft)
            line = next(
                row for row in prompt.splitlines() if row.startswith('[{"index"')
            )
            self.seen = [row["excerpt"] for row in json.loads(line)]
            return model_reply(
                {
                    "assessments": [
                        {
                            **_ASSESSMENT,
                            "index": index,
                            "support": text,
                            "launch": self.names.get(text, ""),
                            **dict(zip(("experiment", "evidence"), self.scores[text])),
                            "project_fit": False,
                        }
                        for index, text in enumerate(self.seen)
                    ]
                }
            )

        self.model.chat.completions.create.side_effect = complete

    def publish(self, text, offset, scores):
        at = self.start + timedelta(days=offset)
        self.entries[text] = (
            f"{at.date()}:{len(self.entries)}",
            at.astimezone(timezone.utc),
        )
        self.scores[text] = scores

    def morning(self, offset, send=True):
        """Return the text that was chosen, after sending it, or None."""
        from src.collection_store import read_revision
        from src.constants import MORNING_NAMESPACE
        from src.preparation_state import read_preparation

        self.seen = []
        self.at(4, 30, days=offset).run("collect")
        report = self.at(5, 1, days=offset).run("prepare")
        if report["status"] != "ready":
            return None
        if send:
            sent = self.at(7, 30, days=offset).run("deliver")
            assert sent["status"] in {"delivered", "archived"}, sent
        state = read_preparation(MORNING_NAMESPACE, self.day)
        record = read_revision(MORNING_NAMESPACE, state["evidence_revision"])
        return record["evidence"]


@pytest.fixture
def mornings(monkeypatch, tmp_path):
    return Mornings(monkeypatch, tmp_path)


def _passed_over(mornings):
    mornings.publish(LAUNCH, 0, (1, 1))
    mornings.publish(STRONG, 0, (2, 2))
    assert mornings.morning(0) == STRONG


def test_a_launch_past_its_window_replaces_a_weak_story(mornings):
    _passed_over(mornings)
    mornings.publish(WEAK, 4, (1, 1))

    assert mornings.morning(4) == LAUNCH
    assert sorted(mornings.seen) == sorted([LAUNCH, WEAK])


def test_a_strong_story_still_goes_first_and_the_launch_keeps_waiting(mornings):
    _passed_over(mornings)
    mornings.publish(WEAK, 4, (2, 2))
    assert mornings.morning(4) == WEAK
    # Passed over again. Its wait still counts from the first morning.
    assert mornings.morning(5) == LAUNCH


def test_a_held_launch_is_sent_once(mornings):
    _passed_over(mornings)
    assert mornings.morning(4) == LAUNCH
    assert mornings.morning(5) is None
    assert mornings.seen == []


def test_the_wait_ends_after_five_days(mornings):
    _passed_over(mornings)
    mornings.publish(WEAK, 6, (1, 1))
    assert mornings.morning(6) == WEAK
    assert mornings.seen == [WEAK]


def test_a_launch_sent_from_another_page_is_not_repeated(mornings):
    _passed_over(mornings)
    mornings.publish(OTHER, 4, (2, 2))
    mornings.names[OTHER] = "Mistral 5"
    assert mornings.morning(4) == OTHER
    assert mornings.morning(5) is None
    assert mornings.seen == []


def test_a_launch_the_noon_digest_sent_is_not_repeated(mornings, tmp_path):
    _passed_over(mornings)
    row = {"telegram_sent": True, "top_title": "Mistral 5 is out"}
    (tmp_path / "digests.json").write_text(json.dumps({"digests": [row]}))
    assert mornings.morning(4) is None


def test_a_launch_that_fails_the_fact_check_is_let_go(mornings):
    _passed_over(mornings)
    mornings.publish(WEAK, 4, (1, 1))
    mornings.unsupported.add(LAUNCH)
    assert mornings.morning(4) == WEAK
    mornings.publish(OTHER, 5, (1, 1))
    assert mornings.morning(5) == OTHER
    assert LAUNCH not in mornings.seen


def test_only_launches_are_held(mornings):
    mornings.names = {}
    _passed_over(mornings)
    assert mornings.morning(4) is None
    assert mornings.seen == []


def test_unreadable_earlier_records_hold_nothing(mornings, monkeypatch):
    _passed_over(mornings)
    monkeypatch.setattr(
        "src.waiting_launches.read_preparation",
        lambda *_: {"editorial": {"launches": {"chosen": None, "waiting": 7}}},
    )
    mornings.publish(WEAK, 4, (1, 1))
    assert mornings.morning(4) == WEAK


def test_an_expired_page_is_skipped(mornings, monkeypatch):
    from src import waiting_launches

    _passed_over(mornings)
    monkeypatch.setattr(
        waiting_launches,
        "read_revision",
        lambda *_: (_ for _ in ()).throw(ValueError()),
    )
    assert not waiting_launches.read_waiting(
        "digest-production-v1", date(2026, 12, 19)
    ).held


def test_held_launches_are_always_assessed():
    from src.editorial_shortlist import shortlist
    from src.prepare_snapshot import PreparationEvidence

    at = datetime(2026, 12, 15, tzinfo=timezone.utc)
    pool = {
        key: PreparationEvidence(key, f"https://example.com/{key}", at, text, key)
        for key, text in {"a": STRONG * 3, "b": "Short text"}.items()
    }
    assert list(shortlist(pool, 1, {"b"}).selected) == ["b"]


@pytest.mark.parametrize("launch", [None, 5])
def test_a_launch_name_that_is_not_text_is_refused(mornings, launch):
    mornings.publish(LAUNCH, 0, (1, 1))
    mornings.names[LAUNCH] = launch
    assert mornings.morning(0) is None
