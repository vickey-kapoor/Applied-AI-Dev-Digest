"""One event at two URLs is assessed once. Different events never merge."""

from datetime import datetime, timezone

import pytest

from src.prepare_snapshot import PreparationEvidence, prepare_evidence

NOW = datetime(2026, 12, 16, tzinfo=timezone.utc)
TITLE = "Advancing frontier cyber defense with Gemini Titanium"
BODY = "The harness isolates each tool call and records its trace."
LAB = "https://deepmind.google/blog/titanium"
COPY = "https://blog.google/technology/ai/titanium"


def source(number, url, text, canonical=None):
    return PreparationEvidence(f"{number:064x}", url, NOW, text, canonical or url)


def assessed(sources, delivered=()):
    """Return the revisions sent for assessment and the recorded decisions."""
    seen = []

    def stop(pool):
        seen.extend(item.revision for item in pool)
        raise ValueError("Only the assessed pool matters here")

    result = prepare_evidence(
        "offline",
        "snapshot",
        {item.revision: item for item in sources},
        collection_complete=True,
        assess=stop,
        draft=stop,
        v2=True,
        read_delivered_identities=lambda _: set(delivered),
    )
    return seen, result


def test_cross_posted_event_is_assessed_once():
    first = source(1, LAB, f"{TITLE}\nDec 16, 2026\n{BODY} More detail follows.")
    second = source(2, COPY, f"{TITLE}\nDec 16, 2026\n{BODY}")
    assert assessed([first, second])[0] == [first.revision]


def test_delivery_blocks_the_copy_at_another_url():
    first = source(1, LAB, f"{TITLE}\n{BODY}")
    second = source(2, COPY, f"{TITLE}\n{BODY} More.")
    seen, result = assessed([first, second], delivered=[LAB])
    assert seen == [] and result.reason == "previously_delivered"
    assert set(result.editorial["decisions"].values()) == {"previously-delivered"}
    assert result.editorial["event_matches"][second.revision] == first.revision


def test_publisher_is_preferred_over_a_longer_republished_copy():
    lab = source(1, LAB, f"{TITLE}\n{BODY}")
    host = source(
        2, "https://www.together.ai/blog/x", f"{TITLE}\n{BODY} " + "Our API. " * 50
    )
    assert assessed([host, lab])[0] == [lab.revision]


def test_one_paper_on_two_sites_matches_by_its_identifier():
    abstract = source(1, "https://arxiv.org/abs/2612.00001", "Title: A\nAbstract text")
    listing = source(2, "https://huggingface.co/papers/2612.00001", "Another layout")
    revised = source(3, "https://arxiv.org/abs/2612.00001v2", "Title: A\nNew results")
    seen, _ = assessed([abstract, listing, revised])
    assert set(seen) == {abstract.revision, revised.revision}


@pytest.mark.parametrize(
    "first, second",
    [
        (
            "Introducing the Atlas 4.1 agent runtime",
            "Introducing the Atlas 4.2 agent runtime",
        ),
        (
            "Introducing the Atlas agent runtime today",
            "Introducing the Atlas agent runtime outage",
        ),
        (
            "Atlas agent runtime for long tasks",
            "Atlas agent runtime for long tasks postmortem",
        ),
        (
            "Atlas agent runtime for long tasks",
            "Atlas agent runtime for long tasks pricing",
        ),
        (
            "Atlas agent runtime for long tasks",
            "Atlas agent runtime for long tasks update",
        ),
        ("Atlas agent runtime for long tasks", "Lower latency for remote sandboxes"),
        ("Release notes", "Release notes"),
    ],
)
def test_versions_incidents_prices_and_followups_stay_separate(first, second):
    a = source(1, LAB, f"{first}\nOne body of text for this page.")
    b = source(2, COPY, f"{second}\nAnother body with its own text.")
    assert len(assessed([a, b])[0]) == 2


def test_a_later_incident_in_the_opening_lines_blocks_the_match():
    a = source(1, LAB, f"{TITLE}\nThe runtime now isolates every tool call.")
    b = source(2, COPY, f"{TITLE}\nAn outage affected the runtime for two hours.")
    assert len(assessed([a, b])[0]) == 2


def test_similar_headlines_on_one_site_or_page_stay_separate():
    page = "https://platform.example.org/changelog"
    a = source(1, page, f"{TITLE}\nEntry one.", "changelog:one")
    b = source(2, page, f"{TITLE}\nEntry two.", "changelog:two")
    c = source(3, LAB, "Faster sandbox startup for the Alpha cluster\nFirst.")
    d = source(4, LAB + "-2", "Faster sandbox startup for the Delta cluster\nSecond.")
    assert len(assessed([a, b])[0]) == 2 and len(assessed([c, d])[0]) == 2


def test_identical_article_matches_but_an_identical_stub_does_not():
    article = " ".join(f"word{n}" for n in range(60))
    one = "https://lab.example.org/a"
    two = "https://lab.example.org/b"
    assert len(assessed([source(1, one, article), source(2, two, article)])[0]) == 1
    assert len(assessed([source(1, one, "stub"), source(2, two, "stub")])[0]) == 2


@pytest.mark.parametrize(
    "shared",
    [
        "The source code is available on GitHub.",
        "Today we are sharing an update from our research team",
        "We are excited to share our latest work with the developer community.",
    ],
)
def test_shared_opening_paragraph_does_not_merge_unrelated_stories(shared):
    a = source(
        1, LAB, f"Faster sandbox startup for remote agents\n{shared}\nWarm pools help."
    )
    b = source(
        2, COPY, f"Measuring retrieval quality at scale\n{shared}\nNew judges agree."
    )
    assert len(assessed([a, b])[0]) == 2
    # Delivering one must not suppress the other.
    seen, result = assessed([a, b], delivered=[LAB])
    assert seen == [b.revision]


def test_page_without_a_title_does_not_match_on_its_first_paragraph():
    shared = "Large models need careful evaluation before they reach production"
    a = source(1, LAB, f"{shared}\nOur cache halves prompt latency for long sessions.")
    b = source(2, COPY, f"{shared}\nReviewers disagreed about tracing failed tool use.")
    assert len(assessed([a, b])[0]) == 2


def test_only_titled_copies_with_shared_detail_match():
    """The copy is found, and neither a shared opening nor a stock title is one."""
    opening = "Today we are sharing an update from our research team"
    lab = source(1, LAB, f"{TITLE}\n{opening}\n{BODY}")
    copy = source(2, COPY, f"{TITLE}\n{opening}\n{BODY} More.")
    other = source(3, COPY, f"Measuring retrieval at scale\n{opening}\nJudges agree.")
    stock = source(4, COPY, f"{TITLE}\nReviewers disagreed about failed retrievals.")
    assert len(assessed([lab, copy])[0]) == 1
    assert len(assessed([lab, other])[0]) == 2
    assert len(assessed([lab, stock])[0]) == 2


def test_delivery_suppresses_only_the_matching_release_in_the_opening():
    """A shared headline cannot turn a later version into a delivered copy."""
    opening = "The latest agent runtime version {} ships with improved tracing."
    original = source(1, LAB, f"{TITLE}\n{opening.format('2.1')}\n{BODY}")
    copy = source(2, COPY, f"{TITLE}\n{opening.format('2.1')}\n{BODY} More detail.")
    update = source(3, COPY + "-new", f"{TITLE}\n{opening.format('2.2')}\n{BODY}")

    seen, _ = assessed([original, copy, update], delivered=[LAB])
    assert seen == [update.revision]
