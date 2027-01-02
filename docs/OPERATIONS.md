# Operations

Everything needed to run, schedule and deploy the digest. The [README](../README.md) covers what it is.

## Setup

1. **Telegram** — create a bot with [BotFather](https://t.me/BotFather), save the
   token, and get your chat ID from
   `https://api.telegram.org/bot<TOKEN>/getUpdates`.
2. **OpenAI** — create an API key at
   [platform.openai.com](https://platform.openai.com/).
3. **Delivery claims** — configure the production Upstash Redis REST endpoint
   and write token in GitHub Secrets. Keep the [shadow store](SHADOW_RUNBOOK.md)
   separate from production.

**GitHub Secrets** (Settings → Secrets → Actions):

| Secret | Notes |
|---|---|
| `TELEGRAM_BOT_TOKEN` | required |
| `TELEGRAM_CHAT_ID` | required |
| `OPENAI_API_KEY` | required — ranking and summaries |
| `KV_REST_API_URL` | required in Actions — the daily delivery claim |
| `KV_REST_API_TOKEN` | required in Actions — the daily delivery claim |

`GITHUB_TOKEN` is provided automatically by Actions. Locally, setting one in
`.env` only raises the rate limit for release fetching.

## Models

Ranking and summary use separate models, set in `src/constants.py` and
overridable per step:

| Variable | Effect |
|---|---|
| `OPENAI_MODEL_RANKING` | ranking model (the editorial call) |
| `OPENAI_MODEL_SUMMARY` | summary model |
| `OPENAI_MODEL` | fallback for either step without a per-step override |
| `OPENAI_REASONING_EFFORT` | only for a reasoning model |

For a shared model, clear both per-step variables and set `OPENAI_MODEL`.
With all three unset, each step uses its own [default](../src/constants.py).

## Sources

| Kind | What |
|---|---|
| Blog feeds (RSS) | OpenAI, Google DeepMind, Google AI, Google Research, Meta AI, Mistral, Hugging Face, NVIDIA, Together AI |
| Official pages | Anthropic news, engineering and release notes, plus the OpenAI platform changelog |
| GitHub releases | openai-python, anthropic-sdk-python, python-genai, transformers, vllm, llama.cpp, mcp/servers |
| Hacker News | Up to five stories with at least 100 points from the last 24 hours |
| Hugging Face | Up to five Daily Papers with at least 20 upvotes. The fetcher tries yesterday's list if today's is empty or cannot be read. A failed read is repeated up to three times and its reason is logged. |

The table describes what each fetcher can return. The [combined pool](../src/fetcher.py)
uses a 72-hour age limit by default and removes duplicate coverage. Hacker News
and Daily Papers must match active [topic keywords](../src/topic_config.py).
Curated lab posts skip that keyword check.

The default cap for each aggregator is one candidate. The pipeline can relax
the cap when it would leave too few candidates for ranking. Telegram still
receives at most one story per digest.

A model launch that developers can use right away, and that the ranker kept but
did not send, is listed under `held_launches` in that day's record. It is ranked
again for up to five days, at most three at a time, and is meant to go ahead of
papers, techniques and routine releases. It is dropped when the ranker rejects
it, when its brief fails the fact check, or when a story about the same model
was sent under any title. See [held launches](../src/held_launches.py).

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
| Already recorded today, including a quiet day | skip |
| A staged outcome is newer than the accepted schedule, including a prior day | skip with a warning, even with force |
| Application tests fail on current `main` | fail before ranking or sending |
| At or after 12:00 local time | check the claim and run if eligible |
| Hourly poll with the target within 3 hours | wait until the target, then check eligibility |
| Otherwise | skip |

The target uses `America/Chicago` and follows daylight saving time. An
external scheduler can dispatch the workflow around noon. The hourly poll
provides a fallback. Queue delays and processing time can move delivery
past the target.

A run moves to the tip of `main` after any hold or queue wait, so it sees what
earlier runs recorded. The guard alone still cannot settle a tie with a run
whose record has not been pushed. The send is therefore gated a second time on a claim in KV that
exactly one run can win — see `src/digest_claim.py`.

The defaults are `DIGEST_TIMEZONE=America/Chicago`, `DAILY_TARGET_HOUR=12`
and `DAILY_MAX_WAIT_SECONDS=10800`. A manual **Run workflow** dispatch
uses the same guard but never waits, so a dispatch before the target skips.
**force** skips the timing and date guard. The KV claim check still applies.

### Investigate a failed daily run

Check the failed step in [daily-news.yml](../.github/workflows/daily-news.yml)
before retrying. The workflow checks KV before doing expensive work.
[main.py](../main.py) acquires the atomic sending claim just before delivery.

| Evidence | Next step |
|---|---|
| Successful run with a recorded abstention | No Telegram message is expected. Leave the day marked complete. |
| Confirmed failure before delivery, with no claim taken or the owned claim released | Correct the cause and allow the next eligible tick to retry. |
| Delivery is ambiguous or the claim is still locked | Preserve the claim. Check the Telegram destination and run logs before considering another send. |
| Telegram accepted the digest but recording or publication failed | Do not resend. Recover the original record from verified evidence and reconcile both state files through review. |

The workflow records the date in `data/schedule_state.json` and publishes
it with `data/digests.json` after the pipeline completes. A missing Git
record alone cannot establish whether Telegram received the message.

An abstention closes the day. An operational failure (source outage, unusable
ranking, malformed summary) records nothing and stays eligible for the next
tick. To ask again after an abstention, dispatch with **force**; the delivery
claim still prevents a second message.

### Automatic retry and alerts

When a daily run fails, its `recover` job reads the delivery claim and does one of three things:

| Evidence | Result |
|---|---|
| Today is due, there is no claim, no staged record and no earlier retry today | Approve one retry. `retry-digest.yml` starts an ordinary run five minutes later, never a forced one. |
| Anything else that failed on or after the target hour | Send one alert to the digest's Telegram chat, at most once a day for each kind of failure |
| The target hour is still ahead and no send was started, or main already records the day | Nothing |

A missing claim proves non-delivery because `main.py` takes the claim before it contacts Telegram and deletes it only after a proven rejection. An unreadable store proves nothing, so it is never retried. A retry can repeat the paid ranking and summary once that day.

The job that holds the live secrets cannot start workflows, and `retry-digest.yml` holds no secret. The [recovery module](../src/digest_recovery.py) has the exact rules. It cannot report a run that never started or was cancelled, or a retry that GitHub failed to start. The daily check covers those.

**Alert the owner** (`owner-alert.yml`) sends one message to the same chat on request, for something urgent that needs the owner: an approval that blocks today's digest, or a decision with a deadline. Say what to do and include the link. The text is visible in the public run, so never include secrets or personal details. Routine updates belong in the daily check-in. The merge controller also starts it for each merge-rule change that merges without the owner.

If the retry fails too, look for the cause before changing anything. Revert the last code change through a normal PR only when the failing step passes without it. Never revert a data commit. The next hourly run then sends the digest.

### Choosing the sender

The repository variable `DIGEST_ACTIVE_SENDER` selects one sender. This
workflow runs when it is unset or `legacy` and never sends for another value.
`main.py` checks before spending and again right before the claim, but GitHub
fixes the value for a run that has already started. When switching:

1. Change the variable after today's outcome is recorded.
2. Cancel queued or waiting *Daily Applied AI Dev Digest* runs. Let running deliveries finish and reconcile any outstanding records.
3. Only then let the other sender run. Roll back in the same order.

Moving to the 07:30 pipeline in `morning.yml`, or back, follows [CUTOVER.md](CUTOVER.md). `python -m src.morning_status --day <date>` shows what is known about one morning. It only reads.

### Recovering a staged record

**Never resend to repair publication.** A completed run stages the two generated files on `digest-stage/<run id>-<commit>` before post-send tests. The publication job opens a data-only PR. Check that both required checks and the independent review refer to the expected revision. A staged record remains pending until the reviewed PR merges.

- If Actions cannot open a PR, use the publication job’s comparison link to open that exact branch against main. Verify the branch SHA and both files first. If only a dispatch failed, retry just the **publish** job. Never rerun the sender.
- If main advanced or multiple records compete, preserve the stages. Reconcile the actual outcome with the durable claim and the published history in a fresh data-only PR from current main. Keep a delivered or ambiguous record over a skipped or failed one. Preserve other days and any later schedule. A missing Git record alone cannot prove non-delivery.
- After verifying the reviewed result on main, remove only the corresponding reconciled staging branches. A newer outstanding stage pauses ranking across midnight.

## Local development

Start with the [offline checks](../README.md#run-the-offline-checks).
For an authorized live preview, copy `.env.example` to `.env` and set
`OPENAI_API_KEY`. Run `python preview.py` to print JSON. This can incur
API charges. Keep credentials out of commits and logs.

[CI](../.github/workflows/ci.yml) runs Python tests on pull requests and
pushes to main. The [quality guide](../quality/README.md) describes the
separate verification and publication checks.

## Layout

```
src/fetchers/   one module per source
src/            ranking, summarizing, article extraction, prompt/URL guards, Telegram, KV, schedule guard, send claim
data/           generated digest history and scheduling state
tests/          application tests
quality/        change planning, governance tests and publication checks
evals/          evaluation datasets and deterministic runner
docs/           operator guides and design notes
main.py         pipeline entry point
preview.py      local preview
```
