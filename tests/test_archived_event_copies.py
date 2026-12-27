"""An archived delivery reveals its copies after its text is gone."""

import subprocess
from datetime import date, datetime, timezone

import pytest

from src import digest_archive, event_match
from src.delivery_audit import DeliveryAuditEvent
from src.digest_archive import append_day, bootstrap
from src.event_match import same_event
from src.git_digest_archive import DigestArchive
from src.prepare_snapshot import PreparationEvidence, prepare_evidence
from tests.test_digest_archive import BATCH, CANDIDATE, DAY, ENTRY, RAW, URL, WHEN

NOW = datetime(2026, 12, 16, tzinfo=timezone.utc)
COPY = "https://blogs.nvidia.com/blog/copied-article"
TITLE = "Resumable checkpoints for long agent runs"
SHORT = "The runtime saves each finished step and resumes after a crash."


def words(stem, count):
    """Return distinct words without digits, which the opening lines compare."""
    letters = str.maketrans("0123456789", "abcdefghij")
    return [f"{stem}{number:04d}".translate(letters) for number in range(count)]


# The opening lines stay fixed, so only the words below them differ.
LONG = f"{SHORT}\nIt works on every cluster.\n" + " ".join(words("detail", 1500))
SINCE = "2026-10-01"


def article(body, title=TITLE):
    return f"{title}\n{body}"


def item(text, url=COPY, canonical=None):
    return PreparationEvidence("d" * 64, url, NOW, text, canonical or url)


def batch(text, **changes):
    row = dict(CANDIDATE, event_fingerprint=event_match.archive_print(text))
    return {**BATCH, "candidates": [row], **changes}


def uncertain(text):
    event = DeliveryAuditEvent(
        DAY, "a" * 32, "ambiguous_delivery", WHEN, "b" * 64, "event"
    )
    entry = dict(ENTRY, delivery_status="ambiguous_delivery", telegram_sent=False)
    return batch(text, entry=entry, detail=None, events=(event,))


@pytest.fixture
def archive(tmp_path):
    """A real state branch in a temporary repository."""
    from src.git_digest_archive import _BRANCH, _commit, _git

    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    commit = _commit(str(remote), "", bootstrap(RAW))
    _git(str(remote), "update-ref", f"refs/heads/{_BRANCH}", commit)
    return DigestArchive(remote)


@pytest.mark.parametrize("build", [batch, uncertain])
@pytest.mark.parametrize("body", [SHORT, LONG])
def test_copy_at_another_site_is_excluded_before_any_paid_call(archive, build, body):
    archive.record_day(**build(article(body)))
    copy = item(article(body + " Republished with a short introduction."))
    other = item(article(body, "Lower latency for remote sandboxes"), COPY + "-2")
    copies = archive.read_delivered_copies([copy, other], SINCE)
    assert copies == {COPY}

    def never(_):
        raise AssertionError("A delivered story reached a paid step")

    result = prepare_evidence(
        "offline",
        "snapshot",
        {copy.revision: copy},
        collection_complete=True,
        assess=never,
        draft=never,
        v2=True,
        read_delivered_identities=lambda _: copies,
    )
    assert result.reason == "previously_delivered"


@pytest.mark.parametrize(
    "text",
    [
        article("An outage affected the runtime. " + SHORT),
        article("Version 4.2 is out. " + SHORT),
        article(SHORT, "Postmortem: " + TITLE),
        article("Prices, regions and quotas changed for every hosted cluster plan."),
        article(LONG.replace("detail", "other")),
    ],
)
def test_followups_and_shared_titles_stay_eligible(archive, text):
    archive.record_day(**batch(article(LONG)))
    assert archive.read_delivered_copies([item(text)], SINCE) == frozenset()


@pytest.mark.parametrize("shared, matches", [(1500, True), (1250, True), (850, False)])
def test_sampled_words_give_the_same_answer_as_the_full_text(archive, shared, matches):
    body = " ".join(words("detail", shared) + words("unrelated", 1500 - shared))
    delivered, copy = (
        article(LONG),
        item(article(LONG.rsplit("\n", 1)[0] + "\n" + body)),
    )
    archive.record_day(**batch(delivered))
    assert same_event(item(delivered, URL), copy) is matches
    assert bool(archive.read_delivered_copies([copy], SINCE)) is matches


def test_identical_text_without_a_headline_matches(archive):
    text = " ".join(f"word{number}" for number in range(60))
    archive.record_day(**batch(text))
    assert archive.read_delivered_copies([item(text)], SINCE) == {COPY}
    assert archive.read_delivered_copies([item("word1 word2")], SINCE) == frozenset()


def test_window_and_rows_without_a_fingerprint_reveal_nothing():
    files = append_day(bootstrap(RAW), **batch(article(SHORT)))
    assert [
        event.canonical_id for event in digest_archive.delivered_events(files, str(DAY))
    ] == ["event"]
    assert digest_archive.delivered_events(files, str(date(2026, 11, 2))) == ()
    assert (
        digest_archive.delivered_events(append_day(bootstrap(RAW), **BATCH), SINCE)
        == ()
    )


def test_fingerprint_is_small_and_holds_no_article_text():
    record = event_match.archive_print(article(LONG))
    assert len(record["body"]) == 192 * 8 and record["body_size"] > 1500
    assert "detail" not in str(record)
    assert (
        event_match.archive_print(article(SHORT, " ".join(["x" * 80] * 5)))["title"]
        == ""
    )


@pytest.mark.parametrize(
    "change",
    [
        {"title": None},
        {"title": "x" * 301},
        {"opening": "z"},
        {"text": "z"},
        {"body_size": True},
        {"body_size": 1},
        {"body": "zz"},
        {"body": "0" * 16, "body_size": 2},
        {"extra": 1},
    ],
)
def test_damaged_fingerprint_stops_archiving_and_reading(change):
    broken = {**event_match.archive_print(article(SHORT)), **change}
    with pytest.raises(ValueError, match="fingerprint"):
        event_match.read_archive_print(broken)
    row = dict(CANDIDATE, event_fingerprint=broken)
    with pytest.raises(ValueError, match="fingerprint"):
        append_day(bootstrap(RAW), **{**BATCH, "candidates": [row]})


def test_only_the_delivered_candidate_carries_a_fingerprint():
    mark = {"event_fingerprint": event_match.archive_print(article(SHORT))}
    loser = dict(CANDIDATE, id="e" * 64, **mark)
    skipped = dict(
        ENTRY,
        delivery_status="skipped",
        telegram_sent=False,
        top_paper_id="",
        abstention_reason="empty",
    )
    del skipped["canonical_event_id"]
    for change in (
        {"candidates": [CANDIDATE, loser]},
        {"candidates": [dict(CANDIDATE, **mark), loser]},
        {"entry": skipped, "detail": None, "events": ()},
    ):
        with pytest.raises(ValueError, match="Only the delivered candidate"):
            append_day(bootstrap(RAW), **{**batch(article(SHORT)), **change})
