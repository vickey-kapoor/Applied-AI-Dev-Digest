"""Rules for live sending that hold without anyone reviewing the change.

The base copy of this file runs against every PR. Moving the live digest to
another sender therefore takes one PR for this rule and a second for the move.
"""

import json
import re
from datetime import date, datetime, timezone
from pathlib import Path

from src import constants

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.y*ml"))
LIVE = "daily-news.yml"


def _text(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def _jobs(text):
    parts = re.split(r"^  ([\w-]+):$", text.partition("\njobs:\n")[2], flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


def _alert_only(body):
    """A job that can reach the chat only through the labelled owner alert.

    It holds the bot's two secrets and no other, checks out main, and runs one
    fixed command. src/owner_alert.py cannot send a digest.
    """
    secrets = re.findall(r"secrets\b[.\w\[]*", body)
    return (
        set(secrets) == {"secrets.TELEGRAM_BOT_TOKEN", "secrets.TELEGRAM_CHAT_ID"}
        and re.findall(r"\brun\b.*", body) == ["run: python3 -m src.owner_alert"]
        and re.findall(r"\buses\b.*?@", body) == ["uses: actions/checkout@"]
        and re.findall(r"\bref\b.*", body) == ["ref: refs/heads/main"]
        and not re.search(r"\bshell\b|\brepository\b|PYTHON|\bPATH\b", body)
    )


def _unsafe_senders(texts):
    """Jobs that could send beside the live one.

    Another sender may exist only behind the DIGEST_ACTIVE_SENDER switch, so a
    single variable value selects one of them, and only with the same claim
    store, because the shared daily claim is what prevents a second message.
    An alert to the owner is not a digest, so it needs neither.
    """
    problems, chosen = [], []
    others = False
    for name, text in texts.items():
        if name == LIVE:
            continue
        for job, body in _jobs(text).items():
            sends = "secrets.TELEGRAM_" in body
            if not sends and not re.search(r"secrets\.KV_REST_", body):
                continue
            if _alert_only(body):
                continue
            others = True
            gate = re.search(r"^    if: (.+)$", body, re.M)
            value = gate and re.fullmatch(
                r"(?:\$\{\{ )?vars\.DIGEST_ACTIVE_SENDER == '(\w+)'(?: && [^|]+)?", gate[1].removesuffix(" }}")
            )
            if not value or value[1] == "legacy":
                problems.append(f"{name}:{job} is not behind the sender switch")
            elif sends:
                chosen.append(value[1])
            if sends and not all(f"secrets.KV_REST_API_{key}" in body for key in ("URL", "TOKEN")):
                problems.append(f"{name}:{job} does not share the daily claim")
        outside = text.partition("\njobs:\n")[0]
        if re.search(r"secrets\.(?:TELEGRAM_|KV_REST_)", outside):
            problems.append(f"{name} exposes live secrets to every job")
    if len(chosen) != len(set(chosen)):
        problems.append("two senders answer to one switch value")
    if others and "vars.DIGEST_ACTIVE_SENDER == 'legacy'" not in texts[LIVE]:
        problems.append(f"{LIVE} ignores the sender switch")
    return problems


def test_only_one_sender_can_be_active():
    texts = {path.name: _text(path) for path in WORKFLOWS}
    assert re.search(r"secrets\.TELEGRAM_", texts[LIVE])
    assert _unsafe_senders(texts) == []


def test_second_sender_needs_the_switch_and_the_shared_claim():
    live = "name: a\njobs:\n  send:\n    if: vars.DIGEST_ACTIVE_SENDER == '' || vars.DIGEST_ACTIVE_SENDER == 'legacy'\n"
    store = "      A: ${{ secrets.KV_REST_API_URL }}\n      B: ${{ secrets.KV_REST_API_TOKEN }}\n"
    bot = "      C: ${{ secrets.TELEGRAM_BOT_TOKEN }}\n"
    gate = "    if: vars.DIGEST_ACTIVE_SENDER == 'morning'\n"
    head = "name: b\njobs:\n  send:\n"
    good = head + gate + store + bot
    assert _unsafe_senders({LIVE: live, "b.yml": good}) == []
    for texts in (
        {LIVE: "name: a\njobs:\n  send:\n", "b.yml": good},
        {LIVE: live, "b.yml": head + store + bot},
        {LIVE: live, "b.yml": head + store},
        {LIVE: live, "b.yml": head + gate + bot},
        {LIVE: live, "b.yml": good.replace("morning", "legacy")},
        {LIVE: live, "b.yml": good.replace("'morning'", "'morning' || true")},
        {LIVE: live, "b.yml": good, "c.yml": good},
        {LIVE: live, "b.yml": "env:\n" + bot + "\njobs:\n"},
    ):
        assert _unsafe_senders(texts), texts


def test_an_alert_job_can_send_nothing_but_the_alert():
    alert = (
        "name: b\njobs:\n  alert:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - uses: actions/checkout@abc\n        with:\n          ref: refs/heads/main\n"
        "      - run: python3 -m src.owner_alert\n        env:\n"
        "          A: ${{ secrets.TELEGRAM_BOT_TOKEN }}\n          B: ${{ secrets.TELEGRAM_CHAT_ID }}\n"
    )
    live = "name: a\njobs:\n  send:\n"
    assert _unsafe_senders({LIVE: live, "b.yml": alert}) == []
    for changed in (
        alert.replace("src.owner_alert", "src.telegram_sender"),
        alert.replace("src.owner_alert", "src.owner_alert && python3 main.py"),
        alert.replace("run: python3 -m src.owner_alert", "run: |\n          python3 -m src.owner_alert"),
        alert + "      - run: python3 main.py\n",
        alert + "      - uses: other/action@abc\n",
        alert + "          C: ${{ secrets.OPENAI_API_KEY }}\n",
        alert + "          C: ${{ secrets.KV_REST_API_URL }}\n",
        alert + "          C: ${{ secrets['OPENAI_API_KEY'] }}\n",
        alert + "          PYTHONPATH: other\n",
        alert.replace("refs/heads/main", "${{ inputs.ref }}"),
        alert.replace("          ref: refs/heads/main\n", ""),
    ):
        assert _unsafe_senders({LIVE: live, "b.yml": changed}), changed


def test_no_workflow_hands_over_all_secrets():
    for path in WORKFLOWS:
        assert not re.search(r"secrets:\s*inherit|toJSON\(\s*secrets", _text(path), re.I), path.name


def test_live_runs_never_overlap_or_cancel():
    text = _text(ROOT / ".github/workflows" / LIVE)
    assert re.search(r"^concurrency:\n(?:  .*\n)*?  cancel-in-progress: false$", text, re.M)


def test_permissions_are_declared_and_pr_code_never_runs_trusted():
    # One case for all files. A case per file would make adding a workflow
    # look like a mismatch between the base and candidate measurements.
    for path in WORKFLOWS:
        text = _text(path)
        assert re.search(r"^permissions:$", text, re.M), path.name
        if "pull_request_target" in text or "workflow_run:" in text:
            refs = re.findall(r"^\s+ref: (.+)$", text, re.M)
            assert refs and set(refs) == {"refs/heads/main"}, path.name
            assert text.count("actions/checkout@") == len(refs), path.name


def test_messages_go_to_telegram():
    assert constants.TELEGRAM_API_URL == "https://api.telegram.org/bot{token}/sendMessage"


def test_schedule_state_cannot_suppress_a_future_digest():
    state = json.loads((ROOT / "data/schedule_state.json").read_text(encoding="utf-8"))
    # The guard compares dates in Chicago, which is never ahead of UTC.
    assert date.fromisoformat(state["last_daily_date"]) <= datetime.now(timezone.utc).date()
