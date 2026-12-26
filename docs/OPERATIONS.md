# Operations

Everything needed to run, schedule and deploy the digest. The [README](../README.md) covers what it is.

## Setup

1. **Telegram** — create a bot with [BotFather](https://t.me/BotFather), save the
   token, and get your chat ID from
   `https://api.telegram.org/bot<TOKEN>/getUpdates`.
2. **OpenAI** — create an API key at
   [platform.openai.com](https://platform.openai.com/).
3. **Vercel KV** — Storage → Create Database → Upstash KV in any Vercel
   project. Copy `KV_REST_API_URL` and `KV_REST_API_TOKEN` into GitHub
   Secrets. This is the only thing KV is used for: the claim that stops two
   overlapping runs sending the same digest twice.

**GitHub Secrets** (Settings → Secrets → Actions):

| Secret | Notes |
|---|---|
| `TELEGRAM_BOT_TOKEN` | required |
| `TELEGRAM_CHAT_ID` | required |
| `OPENAI_API_KEY` | required — ranking and summaries |
| `KV_REST_API_URL` | required in Actions — the exactly-once send claim |
| `KV_REST_API_TOKEN` | required in Actions — the exactly-once send claim |

`GITHUB_TOKEN` is provided automatically by Actions. Locally, setting one in
`.env` only raises the rate limit for release fetching.

## Models

Ranking and summary use separate models, set in `src/constants.py` and
overridable per step:

| Variable | Effect |
|---|---|
| `OPENAI_MODEL_RANKING` | ranking model (the editorial call) |
| `OPENAI_MODEL_SUMMARY` | summary model |
| `OPENAI_MODEL` | overrides both — the one-line rollback |
| `OPENAI_REASONING_EFFORT` | only for a reasoning model |

The defaults replace `gpt-4o-mini`, which OpenAI has scheduled for shutdown on
14-Jan-2027. The reasoning for the current choices is in the comments at the
top of `src/constants.py`.

## Sources

| Kind | What |
|---|---|
| Blog feeds (RSS) | OpenAI, Google DeepMind, Google AI, Google Research, Meta AI, Mistral, Qwen, Hugging Face, NVIDIA, Together AI |
| Scraped pages | Anthropic news + engineering, OpenAI platform changelog (neither has a usable feed) |
| GitHub releases | openai-python, anthropic-sdk-python, python-genai, transformers, vllm, llama.cpp, mcp/servers |
| Hacker News | Top stories, frontier-lab keywords, score > 100, last 24h, 1 slot |
| Hugging Face | Daily Papers, 20+ upvotes, last 24h |

Lab feeds are not keyword-filtered (publication venue is the signal); the open
sources — HN and HF papers — are, and the corporate-news blocklist applies to
them too. The nine topics are defined in `src/topic_config.py`, which is the
only copy — a TypeScript mirror in the dashboard had to be edited in step and
went with it. All of them are on by default, because a topic that is off also
drops its keywords from the filter. Bare model-family names ("Claude", "GPT-") are `weak_keywords`, which
filter but barely tag.

## Untrusted input

Item titles, feed summaries and fetched page bodies are written by whoever got
an item into a feed or onto Hacker News, so two guards sit between them and
the rest of the pipeline.

Prompts (`src/ai_text.py`): untrusted text goes inside markers carrying a
random id minted per call, under a rule telling the model the block is data,
and `sanitize_prompt_text` strips control, zero-width and bidirectional
characters, chat-template tokens and markdown fences. Overt override phrasing
is still replaced and logged at WARNING, so an attempt is visible in the run
log. Both model replies are constrained by strict JSON schemas
(`src/openai_call.py`), which is what bounds the damage either way.

Fetching (`src/url_guard.py`): `fetch_article_text` opens only http/https URLs
whose host resolves entirely to public addresses — loopback, RFC-1918,
link-local (and so `169.254.169.254`), unique-local and internal-only names
are refused, as are credentials in the URL and the non-dotted IPv4 spellings
(`127.1`, `2130706433`). Redirects are followed by the fetcher rather than by
`requests`, up to `MAX_REDIRECTS`, with the same check on every hop. A refusal
is the same quiet fallback as an unreachable blog: the item keeps its feed
summary.

## Scheduling

`daily-news.yml` polls hourly and `src/schedule_guard.py` decides each tick:

| Condition | Result |
|---|---|
| `DIGEST_ACTIVE_SENDER` is set to anything but `legacy` | skip |
| Already sent today, or abstained after a healthy run | skip |
| Today's outcome is on a `digest-stage` branch but not on `main` | skip, with a warning |
| Application tests fail on current `main` | fail before ranking or sending |
| Local time has passed 12:00 | send |
| Target within 3 hours | hold, then send |
| Otherwise | skip |

Scheduled runs on GitHub Actions are best-effort, so an external scheduler
POSTing `workflow_dispatch` at 12:01 local pins delivery to noon; the hourly
hold is the fallback when it doesn't fire. The guard also runs on dispatch, so a
double fire cannot send twice. The target is evaluated in `America/Chicago`, so
noon stays noon across daylight saving. `data/schedule_state.json` records the
last sent date and is committed with the output.

A run moves to the tip of `main` after any hold or queue wait, so it sees what
earlier runs recorded. The guard alone still cannot settle a tie with a run
whose record has not been pushed. The send is therefore gated a second time on a claim in KV that
exactly one run can win — see `src/digest_claim.py`.

Overrides: `DIGEST_TIMEZONE` (`America/Chicago`), `DAILY_TARGET_HOUR` (`12`),
`DAILY_MAX_WAIT_SECONDS` (`10800`).

To run by hand, use **Run workflow** on *Daily Applied AI Dev Digest* in the
Actions tab; the guard still applies unless you tick **force**.

An abstention closes the day. An operational failure (source outage, unusable
ranking, malformed summary) records nothing and stays eligible for the next
tick. To ask again after an abstention, dispatch with **force**; the delivery
claim still prevents a second message.

### Choosing the sender

The repository variable `DIGEST_ACTIVE_SENDER` selects one sender. This
workflow runs when it is unset or `legacy` and never sends for another value.
`main.py` checks before spending and again right before the claim, but GitHub
fixes the value for a run that has already started. When switching:

1. Change the variable after today's outcome is recorded.
2. Cancel any queued or waiting *Daily Applied AI Dev Digest* run.
3. Only then let the other sender run. Roll back in the same order.

### Recovering a staged record

If a run fails after sending, its record is on
`digest-stage/<run id>-<commit>`. Never resend. Compare the record with the run
log and with `main`, put it on `main` through a reviewed pull request, then
delete the branch. Keep a delivered or ambiguous record over a skipped or
failed one for the same day. Until it is recovered, the item it names can be
picked again on a later day.

## Local development

```bash
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # then add your keys

python main.py                  # run the pipeline
python preview.py               # same fetch and ranking, no send (JSON to stdout)
pytest                          # run the tests
```

**CI** (`.github/workflows/ci.yml`) runs on every PR and on pushes to the
default branch: `pytest` on Python 3.11. Every network and OpenAI call is
mocked, so CI needs no secrets and never sends a digest.

## Layout

```
src/fetchers/   one module per source
src/            ranking, summarizing, article extraction, prompt/URL guards, Telegram, KV, schedule guard, send claim
data/           digests.json (one entry per day, the already-sent record),
                schedule_state.json (the last date sent)
tests/          pytest suite
docs/           this file
main.py         pipeline entry point
preview.py      local preview
```
