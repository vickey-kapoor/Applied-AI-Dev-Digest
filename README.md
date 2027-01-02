# Applied AI Dev Digest

**A daily Telegram brief for developers following AI models, APIs, tools and research.** The delivery target is noon in Chicago.

[![CI](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/actions/workflows/ci.yml/badge.svg)](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/actions/workflows/ci.yml)
[![Daily digest](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/actions/workflows/daily-news.yml/badge.svg)](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/actions/workflows/daily-news.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

The ranking question is *"What changes what I build this week?"* A callable model, a price change or a faster inference engine can outrank a research result that developers cannot use yet.

## How it works

1. Collect candidates from lab blogs, changelogs, GitHub releases, Hacker News and Hugging Face Daily Papers.
2. Fetch article text, then screen, deduplicate and rank candidates across nine topics. Try up to two ranked stories and select the first brief that passes the source checks. A model launch that was worth sending but lost to another story waits up to five days and is ranked again each day.
3. If a story qualifies, acquire a daily delivery claim in KV and send one brief to Telegram. On a quiet day, record the outcome without sending a message.

The scheduled workflow publishes the day's record separately. A failed workflow can still mean the message arrived.

See [Operations](docs/OPERATIONS.md) for source filters, model settings, scheduling and what to check before retrying a failed run.

## Run the offline checks

Use Python 3.11 or newer. From the repository root, create and activate a virtual environment.

```bash
python -m venv .venv
source .venv/bin/activate
```

In Windows PowerShell, use `.\.venv\Scripts\Activate.ps1` for activation. Then run the same commands on either platform.

```bash
python -m pip install -r requirements.txt -r quality/tools.txt
python -m pytest
python -m pytest quality
python -m evals.run_eval --mode deterministic
```

These checks require no service credentials. See [contributor guidance](AGENTS.md) and [PR checks](quality/README.md) before making changes.

## Preview, delivery and rehearsals

- **Preview** with `python preview.py` after [local setup](docs/OPERATIONS.md#local-development). It prints JSON, uses the OpenAI API and can incur charges. It skips Telegram delivery.
- **Live delivery** runs through [daily-news.yml](.github/workflows/daily-news.yml). Running `python main.py` directly can send a real message and bypasses the workflow's scheduling guard.
- **Shadow rehearsals** are discontinued. The [shadow runbook](docs/SHADOW_RUNBOOK.md) stays as a reference for that code. The [archive guide](docs/DIGEST_ARCHIVE.md) covers the optional history adapter.

## License

[MIT](LICENSE)
