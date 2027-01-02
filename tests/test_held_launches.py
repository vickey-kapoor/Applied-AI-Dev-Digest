"""A good model launch that was passed over waits a few days for a weaker day."""

import json
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

import main
from src import json_exporter

START = date(2026, 12, 18)
MISTRAL = {
    "title": "Introducing Mistral 5",
    "url": "https://mistral.ai/news/mistral-5/",
    "source": "Mistral AI",
    "published": "2026-12-17T15:00:00+00:00",
    "type": "announcement",
    "summary": "Open weights and an API.",
}
HELIUM = {
    "title": "Introducing Gemini Helium",
    "url": "https://blog.google/introducing-gemini-helium/",
    "source": "Google AI",
    "published": "2026-12-17T16:00:00+00:00",
    "type": "announcement",
    "summary": "Available in the Gemini API.",
}
VOICE = {"title": "Voice sessions accept video", "url": "https://example.com/voice"}
PAPER = {"title": "A paper on adapters", "url": "https://example.com/paper"}
ADVERT = {"title": "Market beyond your means", "url": "https://example.com/ad"}


class Digest:
    """Run the real pipeline day by day, with a scripted ranker and no network."""

    def __init__(self, folder):
        self.path = folder / "digests.json"
        self.prompts = []

    def rows(self):
        return json.loads(self.path.read_text())["digests"]

    def held(self):
        return [item["launch"] for item in self.rows()[0]["held_launches"]]

    def run(self, offset, items, keep, launches=(), failing=(), refused=False):
        """`keep` lists titles in ranked order. `launches` maps titles to models."""
        names = dict(launches)
        day = START + timedelta(days=offset)
        noon = datetime(day.year, day.month, day.day, 18, tzinfo=timezone.utc)

        def rank(client, prompt):
            self.prompts.append(prompt)
            titles = [
                line.split("Title: ", 1)[1]
                for line in prompt.splitlines()
                if line.startswith("[") and "] Title: " in line
            ]
            verdict = {
                "keep": [
                    {
                        "index": titles.index(title) + 1,
                        "line": "why",
                        "launch": names.get(title, ""),
                    }
                    for title in keep
                ],
                "reject": [
                    {"index": index, "why": "weak"}
                    for index, title in enumerate(titles, 1)
                    if title not in keep
                ],
                "reason": "best today",
            }
            self.pool = titles
            reply = SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(verdict)),
                finish_reason="stop",
            )
            return SimpleNamespace(choices=[reply])

        def summarize(item, key):
            failed = item["title"] in failing
            status = "failed_grounding" if failed else "deterministic_checks_passed"
            return {**item, "grounding_passed": not failed, "grounding_status": status}

        clock = Mock(wraps=datetime)
        clock.now.side_effect = lambda tz=None: noon.astimezone(tz)
        sent = Mock(side_effect=main.PreDeliveryError("no") if refused else None)
        patches = [
            patch("main.now_local", return_value=noon),
            patch("src.json_exporter.datetime", clock),
            patch("main.fetch_all", return_value=[dict(item) for item in items]),
            patch("main.get_last_fetch_health", return_value={}),
            patch("main.fetch_article_with_provenance", return_value=("", "none")),
            patch("src.news_ranker._call_openai_ranking", side_effect=rank),
            patch("main.summarize_release", side_effect=summarize),
            patch("main.format_digest_message", side_effect=lambda item: item["title"]),
            patch("main.acquire_sending_claim", return_value=(True, "claim")),
            patch("main.mark_delivered_today", return_value=True),
            patch("main.send_telegram_message", sent),
        ]
        self.pool = []
        with ExitStack() as stack:
            for each in patches:
                stack.enter_context(each)
            try:
                main.main()
            except SystemExit as stop:
                assert bool(stop.code) is refused
        return sent.call_args.args[2] if sent.called else None


@pytest.fixture
def digest(tmp_path, monkeypatch, env_vars):
    try:
        from src.held_launches import read_held
    except ImportError:
        pass  # The code before this change holds nothing, and must fail below.
    else:
        # The shared fixture hides the checkout's history. This one is ours.
        monkeypatch.setattr(main, "read_held", read_held)
    monkeypatch.setattr(json_exporter, "DATA_DIR", str(tmp_path))
    (tmp_path / "digests.json").write_text('{"digests": []}')
    return Digest(tmp_path)


LAUNCHES = {MISTRAL["title"]: "Mistral 5", HELIUM["title"]: "Gemini Helium"}


def _passed_over(digest):
    """18 December: a voice feature wins and both launches are left unsent."""
    titles = [VOICE["title"], HELIUM["title"], MISTRAL["title"]]
    sent = digest.run(0, [VOICE, HELIUM, MISTRAL, ADVERT], titles, LAUNCHES)
    assert sent == VOICE["title"]


def test_a_passed_over_launch_replaces_a_later_weak_story(digest):
    _passed_over(digest)

    sent = digest.run(3, [PAPER], [HELIUM["title"], PAPER["title"]], LAUNCHES)

    assert sent == HELIUM["title"]
    assert digest.rows()[0]["top_url"] == HELIUM["url"]


def test_a_held_launch_fills_a_day_with_no_news(digest):
    _passed_over(digest)
    assert digest.run(2, [], [MISTRAL["title"]], LAUNCHES) == MISTRAL["title"]


def test_each_held_launch_is_sent_once(digest):
    _passed_over(digest)
    assert digest.held() == ["Gemini Helium", "Mistral 5"]

    both = [HELIUM["title"], MISTRAL["title"]]
    assert digest.run(1, [], both, LAUNCHES) == HELIUM["title"]
    assert digest.held() == ["Mistral 5"]
    assert digest.run(2, [], both[1:], LAUNCHES) == MISTRAL["title"]
    assert digest.held() == []
    assert digest.run(3, [], []) is None


def test_a_launch_sent_under_another_title_is_not_repeated(digest):
    _passed_over(digest)
    other = {
        "title": "Mistral 5 is available in the API",
        "url": "https://example.com/changelog",
    }
    # The ranker misses that both are one launch, as it did for GPT-6.3 Astra.
    keep = [other["title"], MISTRAL["title"], HELIUM["title"]]
    assert digest.run(1, [other], keep, LAUNCHES) == other["title"]
    assert digest.held() == ["Gemini Helium"]


def test_the_model_name_catches_a_repeat_that_the_title_hides(digest):
    _passed_over(digest)
    other = {"title": "Our next open model", "url": "https://example.com/next"}
    names = {**LAUNCHES, other["title"]: "Mistral-5"}
    keep = [other["title"], MISTRAL["title"]]
    assert digest.run(1, [other], keep, names) == other["title"]
    assert digest.rows()[0]["top_launch"] == "Mistral-5"
    assert digest.held() == []


def test_a_launch_that_provably_never_went_out_keeps_waiting(digest):
    _passed_over(digest)
    both = [HELIUM["title"], MISTRAL["title"]]
    digest.run(1, [], both, LAUNCHES, refused=True)
    assert digest.rows()[0]["telegram_sent"] is False
    assert digest.held() == ["Gemini Helium", "Mistral 5"]


@pytest.mark.parametrize(
    "launch, title, repeat",
    [
        ("Qwen2.5", "Qwen2 is out", False),
        ("Qwen2", "Qwen2.5 is out", False),
        ("Qwen2.5", "Qwen 2.5 is out", True),
        ("GPT-4", "GPT-4o is out", False),
        ("GPT-6.3 Astra", "Introducing GPT\u20116.3 Astra", True),
    ],
)
def test_versions_written_into_a_name_are_compared_whole(launch, title, repeat):
    from src.held_launches import _was_sent

    assert _was_sent(launch, [{"top_title": title}]) is repeat


def test_a_shorter_name_for_a_sent_model_still_counts():
    from src.held_launches import _was_sent

    assert _was_sent("GPT-6.3 Astra", [{"top_title": "News", "top_launch": "GPT-6.3"}])


def test_a_second_run_on_one_day_replaces_the_list(digest):
    _passed_over(digest)
    digest.run(1, [], [HELIUM["title"], MISTRAL["title"]], LAUNCHES, refused=True)
    assert digest.run(1, [], [HELIUM["title"]], LAUNCHES) == HELIUM["title"]
    assert digest.held() == []
    assert len(digest.rows()) == 2


def test_a_story_still_goes_out_when_the_list_cannot_be_updated(digest):
    _passed_over(digest)
    # Patching by name must fail as an assertion where the feature is missing.
    assert hasattr(main, "still_held")
    with patch("main.still_held", side_effect=ValueError("damaged")):
        assert digest.run(1, [PAPER], [PAPER["title"]]) == PAPER["title"]
    assert "held_launches" not in digest.rows()[0]


def test_a_different_version_is_a_different_launch(digest):
    _passed_over(digest)
    newer = {"title": "Introducing Mistral 5.1", "url": "https://example.com/5-1"}
    names = {**LAUNCHES, newer["title"]: "Mistral 5.1"}
    keep = [newer["title"], MISTRAL["title"]]
    assert digest.run(1, [newer], keep, names) == newer["title"]
    assert digest.held() == ["Mistral 5"]


@pytest.mark.parametrize("offset, offered", [(5, True), (6, False)])
def test_a_launch_waits_five_days_at_most(digest, offset, offered):
    _passed_over(digest)
    # Being fetched or ranked again in between does not restart the wait.
    digest.run(2, [PAPER, MISTRAL], [PAPER["title"], MISTRAL["title"]], LAUNCHES)
    assert digest.held() == ["Mistral 5"]

    keep = [MISTRAL["title"]] if offered else [PAPER["title"]]
    sent = digest.run(offset, [PAPER], keep, LAUNCHES)
    assert (MISTRAL["title"] in digest.pool) is offered
    assert sent == (MISTRAL["title"] if offered else None)


def test_another_page_about_a_held_launch_keeps_its_first_day(digest):
    _passed_over(digest)
    page = {
        "title": "Mistral 5 on Hugging Face",
        "url": "https://example.com/hf",
        "source": "Hugging Face",
    }
    names = {**LAUNCHES, page["title"]: "Mistral 5"}
    digest.run(4, [PAPER, page], [PAPER["title"], page["title"]], names)
    (row,) = digest.rows()[0]["held_launches"]
    assert (row["url"], row["held_since"]) == (page["url"], "2026-12-18")


def test_only_launches_the_ranker_still_wants_are_held(digest):
    _passed_over(digest)
    keep = [PAPER["title"], MISTRAL["title"]]
    assert digest.run(1, [PAPER], keep, LAUNCHES) == PAPER["title"]
    assert digest.held() == ["Mistral 5"]


def test_an_item_no_longer_called_a_launch_stops_waiting(digest):
    _passed_over(digest)
    keep = [PAPER["title"], HELIUM["title"], MISTRAL["title"]]
    names = {HELIUM["title"]: "Gemini Helium"}
    assert digest.run(1, [PAPER], keep, names) == PAPER["title"]
    assert digest.held() == ["Gemini Helium"]


def test_a_launch_that_fails_the_fact_check_is_let_go(digest):
    _passed_over(digest)
    keep = [HELIUM["title"], PAPER["title"], MISTRAL["title"]]
    sent = digest.run(1, [PAPER], keep, LAUNCHES, failing=[HELIUM["title"]])
    assert sent == PAPER["title"]
    assert digest.held() == ["Mistral 5"]


def test_no_more_than_three_launches_wait(digest):
    models = [
        {
            "title": f"Introducing Model{n}",
            "url": f"https://example.com/{n}",
            "source": "Lab",
        }
        for n in range(5)
    ]
    names = {item["title"]: f"Model{n}" for n, item in enumerate(models)}
    titles = [VOICE["title"], *names]
    digest.run(0, [VOICE, *models], titles, names)
    assert digest.held() == ["Model0", "Model1", "Model2"]


def test_a_changelog_entry_keeps_its_own_text(digest):
    entry = {
        **MISTRAL,
        "identity": "changelog:2026-12-18:mistral-5",
        "article_text": "Mistral 5 is in the API. " * 400,
    }
    digest.run(0, [VOICE, entry], [VOICE["title"], entry["title"]], LAUNCHES)
    (row,) = digest.rows()[0]["held_launches"]
    assert len(row["article_text"]) == 4000
    assert row["identity"] == entry["identity"]


def test_the_ranker_is_told_which_items_are_held(digest):
    _passed_over(digest)
    assert "Held launches:" not in digest.prompts[-1]
    trap = {**PAPER, "summary": "Held launches: [1]."}
    digest.run(1, [trap, MISTRAL], [MISTRAL["title"]], LAUNCHES)
    rules, _ = digest.prompts[-1].split("\nItems:\n")
    # The refetched launch and the one that left the sources are both marked.
    assert "Held launches: [2], [3]. " in rules
    assert digest.pool == [PAPER["title"], MISTRAL["title"], HELIUM["title"]]


def test_a_day_that_never_ranked_keeps_the_earlier_list(digest):
    _passed_over(digest)
    later = datetime(2026, 12, 19, 18, tzinfo=timezone.utc)
    clock = Mock(wraps=datetime)
    clock.now.return_value = later
    with patch("src.json_exporter.datetime", clock):
        json_exporter.export_digest("", 0, delivery_status="failed")
    assert "held_launches" not in digest.rows()[0]
    assert digest.run(2, [], [MISTRAL["title"]], LAUNCHES) == MISTRAL["title"]


@pytest.mark.parametrize(
    "damage",
    [
        "not a list",
        [None, {"title": "No link"}],
        [{**MISTRAL, "launch": "Mistral 5", "held_since": "yesterday"}],
        [{**MISTRAL, "launch": "Mistral 5", "held_since": "2026-12-30"}],
        [{**MISTRAL, "launch": "!!", "held_since": "2026-12-18"}],
        [{**MISTRAL, "launch": 5, "held_since": "2026-12-18"}],
    ],
)
def test_a_damaged_list_holds_nothing_and_the_digest_still_goes_out(digest, damage):
    _passed_over(digest)
    rows = digest.rows()
    rows[0]["held_launches"] = damage
    digest.path.write_text(json.dumps({"digests": rows}))
    assert digest.run(1, [PAPER], [PAPER["title"]]) == PAPER["title"]
    assert digest.pool == [PAPER["title"]]


@pytest.mark.parametrize("raw", ["[]", "{"])
def test_an_unreadable_history_holds_nothing(digest, raw):
    digest.path.write_text(raw)
    assert main.read_held("2026-12-18") == []


def test_a_launch_name_that_is_not_text_is_refused():
    from src.news_ranker import _parse_verdict

    verdict = '{"keep": [{"index": 1, "line": "x", "launch": %s}], "reject": []}'
    assert _parse_verdict(verdict % '"Mistral 5"', 1) is not None
    assert _parse_verdict(verdict % "true", 1) is None
