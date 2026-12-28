"""A stage refuses to run while it holds a credential it does not need."""

import importlib.util
import json

import pytest

BASE = {
    "GITHUB_REPOSITORY": "vickey-kapoor/Applied-AI-Dev-Digest",
    "GITHUB_REF": "refs/heads/main",
    "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_RUN_ID": "1",
    "DIGEST_ACTIVE_SENDER": "morning",
}
MODEL = "OPENAI_API_KEY"
TELEGRAM = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")
RELEASES = ("DIGEST_GITHUB_RELEASES_TOKEN", "SHADOW_GITHUB_RELEASES_TOKEN")
REFUSED = [
    *(("collect", name) for name in (MODEL, *TELEGRAM)),
    *(("prepare", name) for name in (*TELEGRAM, *RELEASES)),
    *(("recover", name) for name in (*TELEGRAM, *RELEASES)),
    *(("deliver", name) for name in (MODEL, *RELEASES)),
    *(("archive", name) for name in (MODEL, *TELEGRAM, *RELEASES)),
]


def command(monkeypatch, capsys, stage, **credentials):
    assert importlib.util.find_spec("src.morning_deliver"), "Delivery is required"
    from src import morning

    started = []
    monkeypatch.setitem(
        morning.STAGES, stage, lambda _: started.append(1) or {"status": "archived"}
    )
    code = morning.main([stage], {**BASE, **credentials})
    return code, json.loads(capsys.readouterr().out), started


@pytest.mark.parametrize(("stage", "name"), REFUSED)
def test_unneeded_credential_stops_the_stage(monkeypatch, capsys, stage, name):
    code, report, started = command(monkeypatch, capsys, stage, **{name: "hidden"})
    assert code == 1 and not started
    assert report["status"] == "unexpected_credentials"
    assert report["names"] == [name] and "hidden" not in json.dumps(report)


@pytest.mark.parametrize(
    ("stage", "names"),
    [
        ("collect", RELEASES),
        ("prepare", (MODEL,)),
        ("recover", (MODEL,)),
        ("deliver", TELEGRAM),
        ("archive", ()),
    ],
)
def test_needed_credentials_are_accepted(monkeypatch, capsys, stage, names):
    code, _, started = command(monkeypatch, capsys, stage, **dict.fromkeys(names, "x"))
    assert code == 0 and started


@pytest.mark.parametrize("name", RELEASES)
def test_releases_token_has_a_production_name_and_a_fallback(monkeypatch, name):
    from src.fetchers import expanded_registry

    assert hasattr(expanded_registry, "_releases_token"), "One token reader is required"
    for each in RELEASES:
        monkeypatch.delenv(each, raising=False)
    assert expanded_registry._releases_token() == ""
    monkeypatch.setenv(RELEASES[1], "old")
    monkeypatch.setenv(name, "chosen")
    assert expanded_registry._releases_token() == "chosen"
