> **Historical record of PR #84.** This document reflects the original review period. For current instructions, see the [project README](README.md).

# Engineering Handoff — `vickey-kapoor/Applied-AI-Dev-Digest`

> **Handoff From:** Google Antigravity → **Handoff To:** OpenAI Codex
> **Date:** 2026-12-14 (UTC) · **Repository:** `vickey-kapoor/Applied-AI-Dev-Digest` · **Active PR:** [#84](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/pull/84) (`feat/redesign-pr1-phase-a-hardening` → `main`)
> **Authorization Status:** **Only PR 1 (#84) is authorized.** Do **not** merge PR #84, modify PR #83, start PR 2, deploy, modify production config/secrets/scheduler, trigger Telegram delivery, or run paid LLM evaluations without explicit user approval.

---

## Companion Handoff Bundle (Local Workspace + Artifacts)

All supporting documents not committed to GitHub are staged locally in the repository workspace (untracked — **do not commit** them to PR #84):
- **This Handoff:** `HANDOFF.md` (workspace root)
- **Authoritative Approved Architecture Spec:** `handoff/architecture_redesign_proposal.md`
- **Original Phase 1 Diagnostic Audit:** `handoff/diagnostic_audit_and_roadmap.md`
- **Verified Deterministic Eval & Checksum Report:** `handoff/pr84_deterministic_eval_report.json`

---

## 1. Project Context

### 1.1 Objectives
Evolve `vickey-kapoor/Applied-AI-Dev-Digest` into a personalized, fault-tolerant **Applied AI Engineering Intelligence System** supporting:
- Staying current on production-relevant Applied AI engineering developments.
- Preparing for an Applied AI Engineer role at a leading AI lab.
- Publishing one evidence-backed LinkedIn post weekly and technical X insights daily.
- Identifying reproducible engineering experiments.

### 1.2 Authoritative Content Scope (7 Approved Focus Areas)
1. **Agent engineering and harnesses:** Orchestration, planning, tool execution, computer use, long-running agents.
2. **Context and memory management:** Context compression, retrieval, persistent memory, collective agent memory.
3. **AI infrastructure and distributed systems:** Sandboxing, isolation, distributed execution, coordination, autonomous scaling.
4. **Evaluations and benchmarking:** Evaluation harnesses, benchmark integrity, regression testing, reproducibility.
5. **Reliability and observability:** Failure recovery, grounding, tracing, security, guardrails.
6. **Inference and performance engineering:** Token efficiency, latency, caching, computational efficiency, cost optimization.
7. **Practical research and engineering tools:** Actionable papers, open-source projects, meaningful engineering capabilities.

### 1.3 Explicit Exclusions
- Generic model announcements (qualify **only** with meaningful, evidence-backed engineering capabilities, techniques, or actionable experiments).
- Market trends, funding rounds, valuations, acquisitions, partnerships.
- Consumer AI features, marketing posts, superficial beginner tutorials.
- Routine SDK/library version bumps without capability or performance gains.
- Unsubstantiated benchmark claims.

### 1.4 Authoritative Delivery & Platform Rules
- **Maximum one topic per day on Telegram.** Zero additional `"Also today"` headlines; zero weekly Telegram messages.
- **Complete Telegram silence on quiet/abstained days.** Log abstentions internally only.
- **No dashboard / no Vercel dependency.** The Vercel dashboard (`dashboard/`), `weekly_digest.py`, and PDF briefs (`src/pdf_generator.py`, `reports/`) were deleted on `main` in PRs #78–#79 (`2026-11-01`) and will **not** be restored.
- **Target delivery time:** **7:30 AM `America/Chicago`** (DST-safe across CDT `UTC-5` ↔ CST `UTC-6`).
- **Delivery stage purity (target PRs 4–5):** Stage 3 delivery performs **zero live scraping, zero ranking, and zero LLM calls**.

---

## 2. Architecture (Current vs. Approved Target)

Full Mermaid diagrams (current, target, data flow, sequence, and dual state machines), 13-attribute component matrix, and keyspace schemas are in `handoff/architecture_redesign_proposal.md`.

### 2.1 Current Live Production Architecture (`origin/main` @ `b2478cc`)
- **Single monolithic GitHub Actions workflow** (`.github/workflows/daily-news.yml`) running `python main.py` on `ubuntu-latest` (Python 3.11).
- **Scheduling:** External scheduler fires `workflow_dispatch` daily at `18:01:02Z` (`12:01:02 CST`, ~51s total runtime); fallback `cron: '0 * * * *'` drops ~85–90% of hourly ticks and holds runners asleep (`sleep`) for **98–113 minutes** on morning ticks (verified Dec 5, 8, 9).
- **Sources:** 9 lab RSS feeds (`blog_fetcher.py`), 3 HTML scrapers (`anthropic_fetcher.py`, `anthropic_release_notes_fetcher.py`, `openai_changelog_fetcher.py`), 7 GitHub repos (`github_fetcher.py`), Hacker News (`hackernews_fetcher.py`), Hugging Face Daily Papers (`huggingface_fetcher.py`), plus SSRF-guarded article extraction (`url_guard.py` + `article_fetcher.py` with optional `https://r.jina.ai/` Cloudflare fallback).
- **Models:** `gpt-6.1-sol` (ranking, Structured Outputs) and `gpt-6-luna` (summary, Structured Outputs), replacing `gpt-4o-mini` (shutdown `2027-01-14`). Overridable via repo vars `OPENAI_MODEL`, `OPENAI_MODEL_RANKING`, `OPENAI_MODEL_SUMMARY`, `OPENAI_REASONING_EFFORT`.
- **Storage & State on `main`:** Upstash Redis REST API (`KV_REST_API_URL`, `KV_REST_API_TOKEN`) holding only `digest:claim:{YYYY-MM-DD}`; Git commits `data/digests.json` + `data/schedule_state.json` directly to `main`.

### 2.2 Approved Target Architecture (Phased Across PRs 1–5)
- **Decoupled 3-stage pipeline + recovery watchdog (zero `sleep` holds):**
  - **Stage 1 (`collect.yml`, zero LLMs):** Incremental every 4 hours + pre-05:00 CT sweep (~6 short 30–45s runs/day). Persists normalized candidate envelopes to Redis Collection Plane; advances per-source checkpoints **only after** persistence succeeds.
  - **Stage 2 (`process.yml`, OpenAI API, 05:00–06:30 CT):** Freezes immutable candidate snapshot (`snapshot:{date}` with explicit `cutoff_at`), reads sent IDs from `digest-state` branch, enforces 7 focus areas & 7 exclusions, selects max 1 topic (fail-closed), generates 7-field engineering brief, runs deterministic grounding verifier (`grounding_passed=True` required), persists `stage:prepared:{date}` to Redis Daily Digest Plane.
  - **Stage 2.5 (`recover.yml`, 06:30–07:30 CT):** Idempotent watchdog (~10s happy path); retries only failed/missing stages without invalidating completed Stage 1 pools or modifying `ready_for_delivery`/`delivered`/`skipped`/`ambiguous_delivery` states.
  - **Stage 3 (`deliver.yml`, 07:30 AM `America/Chicago`):** Zero scraping/ranking/LLM. Verifies local date, readiness, and `grounding_passed=True`; acquires ownership-aware atomic Redis claim; sends 0 or 1 Telegram topic (zero extra headlines, silent quiet days); reconciles historical archive to dedicated **`digest-state` orphan branch** (zero automated bot commits on `main`).
- **Independent State Planes (Refinement 3A & 3B):**
  - **Collection Plane (Redis):** `source:checkpoint:{id}` (30d TTL), `collection:run:{run_id}` (7d TTL), `stage:candidates:{YYYY-MM-DD}` Redis Hash (7d TTL). Incremental runs **never** overwrite daily digest state.
  - **Daily Digest Plane (Redis):** `snapshot:{YYYY-MM-DD}` (7d TTL), `digest:state:{YYYY-MM-DD}` (14d TTL), `stage:prepared:{YYYY-MM-DD}` (7d TTL), `digest:claim:{YYYY-MM-DD}` (48h TTL), `archive:reconcile:{YYYY-MM-DD}` (14d TTL).
  - **Durable Archive (GitHub `digest-state` orphan branch, Refinement 3C):** `digests.json` (migrated non-destructively), `digest_history.jsonl`, `abstentions.jsonl`, `candidates_archive/YYYY-MM.jsonl`, `delivery_audit.jsonl`.
- **Jina Reader (`https://r.jina.ai/`):** Retained as optional HTTPS-only fallback strictly for Cloudflare-blocked primary sources (`cf-mitigated: challenge`), with `url_guard.py` checks and explicit `used_reader_proxy` provenance.

---

## 3. Repository State (Verified 2026-12-14)

### 3.1 Commits & Branches
| Ref | Commit SHA | Status / Role |
|---|---|---|
| `origin/main` (production) | `b2478cc31bcdee024ff99eb80eed1f4325657be8` | Latest live production commit (`2026-12-13T18:01:49Z`). |
| `feat/redesign-pr1-phase-a-hardening` (**PR #84**) | `bc601e7cdd0b97ee39a60209517f9724c9b6b2f9` | **Active PR #84** (`OPEN`, `MERGEABLE`, `CLEAN`, CI `SUCCESS`). 6 commits ahead of `origin/main`. |
| `feat/phase-a-reliability-grounding-evals` (**PR #83**) | `562804f3b79f9165069883f6a54785f5092d2359` | **Frozen reference PR** (`OPEN`, `CONFLICTING`/`DIRTY` because forked from stale local `master`). **Do not modify or merge.** |
| Local `master` | `940348ec08e72841d5e3d854ca380073bc37aae2` | Stale April 30, 2026 branch — **do not use**. |

### 3.2 Local Workspace State & Untracked Files
- **Currently checked out branch:** `main` (`b2478cc`). **To resume PR #84 work, run:** `git checkout feat/redesign-pr1-phase-a-hardening`.
- **Git remote note:** Local `origin` still points to the legacy URL `https://github.com/vickey-kapoor/AI-Research-digest.git` (GitHub auto-redirects to `Applied-AI-Dev-Digest.git`). Always pass `--repo vickey-kapoor/Applied-AI-Dev-Digest` when using `gh`.
- **Tracked uncommitted changes:** **None** (`git diff` is empty).
- **Local-only untracked files/directories (NEVER `git add .` into PR #84!):**
  - `dashboard/` — leftover build artifacts (`.next`, `node_modules`, `public`, `next-env.d.ts`, `tsconfig.tsbuildinfo`) from when local `master` was checked out.
  - `.venv/` — local Python 3.14.10 virtualenv synced to `origin/main`'s `requirements.txt` + `tzdata` (gitignored).
  - `HANDOFF.md` and `handoff/` — this engineering handoff bundle.

---

## 4. Implementation Progress (PR #84 — Phase A Reliability Port onto `main`)

### 4.1 Commit History on `feat/redesign-pr1-phase-a-hardening` (6 commits, 35 files, +6,569 / -701)
1. `8703f84` — Initial Phase A port onto `origin/main` (`src/grounding.py`, fail-closed ranker, single-topic silent-quiet-day policy, frozen `evals/`, `test_pr1_phase_a_port.py`).
2. `7053d59` — Resolved first 3 Codex grounding P2s (same-sentence metric/direction binding, exact currency boundary, command token boundaries) + separated operational failures from intentional abstentions.
3. `22d86fe` — Resolved independent review P0/P1 blockers (Lua CAS ownership-aware default-locked claims, removed unconditional workflow release, constrained `force`, fail-closed claim acquisition, unitless benchmark scores, unquoted commands, `_health.py` across all 7 fetchers, `AllSourcesFailedError`, incomplete ranker verdict rejection, `GITHUB_STEP_SUMMARY` diagnostics, hardened `preview.py`).
4. `0e671f2` — Isolated `GITHUB_ACTIONS` env var in `tests/conftest.py` so CI tests without KV secrets stay hermetic, plus regression test for `GITHUB_ACTIONS=true` + missing KV.
5. `d4bb3d0` — Resolved 4 targeted blockers (strict boolean Telegram `ok` validation + 5xx `error_code` handling, mandatory durable claims for all production sends including direct runs, consistent `America/Chicago` delivery dates across `json_exporter.py` with legacy UTC timestamp interpretation, quote-aware `shlex` command verification, mixed summarization/partial-outage retry preservation).
6. `bc601e7` — Resolved script positional-argument grounding (`python serve.py production.yaml` vs `invented.yaml`) and Hacker News listing vs. per-story fetch health tracking.

### 4.2 Key Files Changed & Architectural Rationale
- `src/grounding.py` *(new, 768 lines)* — Deterministic source-evidence verifier (`verification_scope="deterministic_artifacts_only"`), URL canonicalizer, `has_groundable_content` pre-gate, command/script/quote/chain/extra extractor, benchmark & quantitative claim verifier, metric+direction binding.
- `src/kv_client.py` (+84) — Added `kv_get_raw`, `kv_get`, `kv_set`, `kv_eval`, `kv_compare_and_set`, `kv_compare_and_delete` (Redis Lua CAS on exact stored raw string — zero `cjson` dependency).
- `src/digest_claim.py` (+498/-) — Ownership-aware, default-locked claim lifecycle (`claimed`, `sending`, `pre_delivery_failed`, `delivered`, `ambiguous_delivery`). `is_claim_required()` defaults to `True` for all real sends (opt-out only via `ALLOW_UNCLAIMED_LOCAL_SEND=true` in test fixtures). `acquire_sending_claim()` acquires directly in `sending`; `release_today()`/`release_pre_delivery_claim()` ONLY release owned `pre_delivery_failed` via CAS; `--force` can never delete or bypass claims.
- `src/telegram_sender.py` (+215/-) — Enforced `HEADLINE_LIMIT = 0` (single topic, zero `"Also today"`). Separated `_SafeConnectRetryError` (proven pre-connect only: `ConnectTimeout`, `ConnectionRefusedError`, DNS), `PreDeliveryError` (HTTP 4xx or explicit boolean `ok: false` with non-5xx `error_code`), and `AmbiguousDeliveryError` (resets, `ReadTimeout`, HTTP 5xx, malformed JSON, missing/non-bool `ok` like `{}`/`{"ok": null}`/`{"ok": 0}`/`{"ok": 1}`/`{"ok": "true"}`, or `error_code >= 500` — zero auto-retry).
- `.github/workflows/daily-news.yml` (+36/-) — Replaced pre-setup `digest_claim claim --force` with read-only `src.digest_claim check`, removed unconditional `Release the claim if the send failed` step, passed `DIGEST_CLAIM_OWNER` & `REQUIRE_DURABLE_CLAIM: "true"` to `main.py`, kept existing production cron/schedule untouched.
- `src/news_ranker.py` (+282/-) — Strict `_parse_verdict()` (strict int indexes, finite scores in `[0,10]`, rejects bare numbers/lists/bools/floats/unjudged auto-keep/incomplete empty-keep verdicts), fail-closed `[]`, and `get_last_ranking_outcome()` separating `"abstained"` from `"operational_error"`.
- `src/news_summarizer.py` (+100/-) — Preserves `raw_summary` & `provenance`, fails closed before LLM call on ungroundable inputs, validates strict schema + `verify_summary_grounding`, emits explicit `grounding_passed` (`True`/`False`) and `verification_scope="deterministic_artifacts_only"`.
- `src/fetcher.py` (+146/-) & `src/fetchers/_health.py` *(new)* + all 7 fetchers — Conflicting model/product version veto (`GPT-5.4` ≠ `GPT-5.5`), distinct-event veto (launch vs postmortem), `_prioritize_groundable()` starvation guard, thread-safe per-source health tracking (including HN listing vs. story-fetch outcomes), `AllSourcesFailedError`, `get_last_fetch_health()`.
- `src/article_fetcher.py` (+58/-) — Enforced HTTPS on optional `READER_PROXY_URL` and added `fetch_article_with_provenance()`.
- `src/json_exporter.py` (+107/-) — Unified `America/Chicago` local dates (`date`, `local_date`) with UTC `run_at`, legacy UTC record interpretation via `_entry_local_date()`, `has_delivered_or_ambiguous_on_date()`, additive `delivery_status`, `abstention_reason`, `failure_reason`.
- `main.py` (+420/-) — Eliminated ranker fallback, bounded 2-candidate grounding retry, silent quiet days, mandatory `acquire_sending_claim()`, positive-proof-only `release_pre_delivery_claim()`, mixed-failure & partial-outage retry preservation, `GITHUB_STEP_SUMMARY` diagnostics.
- `preview.py` (+41/-) — Fail-closed non-delivering local preview outputting `abstained`/`grounding_passed` JSON.
- `evals/` (`dataset.json`, `holdout_dataset.json`, `adversarial_dataset.json`, `run_eval.py`) & `tests/` (`test_pr1_phase_a_port.py`, `test_pr1_review_blockers.py`, plus updated contract tests).

### 4.3 Deviations from Approved Requirements
- **Zero deviations within PR 1 scope.** Features explicitly scheduled for PRs 2–5 (Redis Collection/Digest state planes, `digest-state` orphan branch, 7-domain taxonomy & 7-field brief, decoupled 4-workflow schedule eliminating `sleep` holds) are intentionally deferred per the approved 5-PR roadmap.

---

## 5. Complete Review History (PR #83 & PR #84)

### 5.1 PR #83 Reference History (All Resolved Before Architecture Pivot; Branch Frozen at `562804f`)
- **Initial 5 Codex comments (`29c05d9`):** Bounded per-request RSS timeout, event evidence beyond model version, complete install commands, actual API usage budget tracking, grounding-aware pool prioritization.
- **Independent review round 1 (`9efdedd`):** Grounding schema/effort/quantitative checks, durable KV delivery claims, strict ranker parser, excerpt attribution, `evals/adversarial_dataset.json`.
- **Independent review round 2 + Codex `4905422549` (`562804f`):** Package `[extras]`, chained commands, prose percents (`900 percent`), metric+direction binding, pre-connect vs ambiguous reset classification, weekly resurfacing protection, `GPT-5.4` vs `GPT-5.5` conflicting-version veto, UTF-8 byte token upper bound + failed-call output budget accounting.
- **Why PR #83 was parked (not merged):** Forked from stale local `master` (`940348e`), resulting in `CONFLICTING`/`DIRTY` against `origin/main` (`b2478cc`) which had deleted `dashboard/` and `weekly_digest.py`. Approved path: preserve PR #83 untouched and port cleanly onto `origin/main` via PR #84.

### 5.2 PR #84 Automated Codex & Independent Review Trail (13 Codex Comments Total)

| Comment ID / Review | Finding Summary | Resolution Commit | Status |
|---|---|---|---|
| Codex `4906945742` | Cross-sentence metric/direction mix-up (`Latency -10%` + `Throughput +10%` verified `Latency +10%`) | `7053d59` | **RESOLVED** |
| Codex `4906945746` | Currency prefix match (`$1` matched `$10`) | `7053d59` | **RESOLVED** |
| Codex `4906945752` | Command prefix match (`pip install torch` matched `pip install torchao`) | `7053d59` | **RESOLVED** |
| Indep. Review #1 + Codex `4907110776` | Unconditional workflow `digest_claim release` released `sending` claim when `mark_ambiguous_today()` failed; `--force` deleted claims; Redis claim failure didn't fail closed | `22d86fe`, `0e671f2` | **RESOLVED** |
| Indep. Review #1 + Codex `4907110782` | Fabricated unitless benchmark scores (`MMLU 92.5` vs `72.5`) & unquoted commands (`python invented_script.py`) | `22d86fe` | **RESOLVED** |
| Indep. Review #1 | All 7 source collectors failing returned `[]` as quiet day; incomplete empty-keep ranker verdict mistaken for abstention | `22d86fe` | **RESOLVED** |
| Indep. Review #2 | HTTP 200 `{}` / `{"ok": null}` / non-bool `ok` treated as `PreDeliveryError` or confirmed delivery; direct `main.py` bypassed durable claim | `d4bb3d0` | **RESOLVED** |
| Indep. Review #2 + Codex `4908036925`, `4908053686` | `export_digest()` used UTC date while `has_delivered_or_ambiguous_on_date()` used `America/Chicago` | `d4bb3d0` | **RESOLVED** |
| Indep. Review #2 + Codex `4908036929`, `4908053691` | Quoted args (`pip install "invented-package"`) dropped because splitter split on `"`/`'` | `d4bb3d0` | **RESOLVED** |
| Indep. Review #2 + Codex `4908036933` | Mixed grounding + API timeout across 2 candidates exited `0` (`skipped`) instead of preserving retry | `d4bb3d0` | **RESOLVED** |
| Indep. Review #3 + Codex `4908131508` | Positional script args (`python serve.py invented.yaml` vs `production.yaml`) discarded by flag-only filter | `bc601e7` | **RESOLVED** |
| Indep. Review #3 + Codex `4908131512` | HN `topstories.json` succeeded but all story fetches failed still reported `succeeded=1, failed=0` | `bc601e7` | **RESOLVED** |
| **Codex `4908477314`** (`2026-12-14T04:52Z`) | **`src/grounding.py:553`: `"1m"` / `"1b"` fallback accepts bare `"million"` / `"billion"` substring in source (`"128 million"` verifies `"1M"`)** | **None yet** | **OPEN — NEXT ACTION** |

---

## 6. Testing, Evaluations & Reproducibility

### 6.1 Verified Test & CI Results (Commit `bc601e7`)
- **GitHub Actions CI (`CI / Python tests`):** `SUCCESS` ([run 49214963600](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/actions/runs/49214963600/job/151403162448), 28s, Python 3.11 on `ubuntu-latest`, zero secrets).
- **Local full suite (`GITHUB_ACTIONS=true`):** **`646 passed in 20.16s`** (590 baseline + 27 in `tests/test_pr1_phase_a_port.py` + 36 in `tests/test_pr1_review_blockers.py`, net +56 tests after replacing obsolete headline/quiet-notice tests).
- **Offline deterministic evals (`evals/run_eval.py --mode deterministic`, exit `0`):**
  - `applied_ai_digest_adversarial_v1` (24 cases): Grounding **12/12 (100%)**, Strict Ranker **6/6 (100%)**, False-Positive Dedup **0/5 (0%)**, Starvation **0/1 (0%)**.
  - `applied_ai_digest_regression_v1` (40 items, pre-PR-3 9-topic gate): Candidate-gate precision **53.8% (7/13)**, Groundable recall **87.5% (7/8)**, All-relevant recall **53.8% (7/13)**.
  - `applied_ai_digest_holdout_v1` (20 items, pre-PR-3 9-topic gate): Candidate-gate precision **75.0% (6/8)**, Groundable & all-relevant recall **100.0% (6/6)**.

### 6.2 Frozen Evaluation Dataset Checksums (Byte-for-Byte Match with PR #83 `562804f`)
- `evals/dataset.json` (40 items): `39173cc593b2ed661df70cac73b54607b8a0f7d0c6ecfb9270b7b1f925cc5154`
- `evals/holdout_dataset.json` (20 items): `fb1706d6af0c5e3bd84d030763f74a5465b4197f034b8f158c0c17d348347fdd`
- `evals/adversarial_dataset.json` (24 cases): `aaaf5ef1d1796c720d517162197ca6f9618c2d7587238b6ba75929f144cf7f36`

### 6.3 Reproducibility Commands
```powershell
# 1. Switch to PR #84 branch
git checkout feat/redesign-pr1-phase-a-hardening

# 2. Run full offline suite mirroring GitHub Actions CI (Windows PowerShell; tzdata installed in .venv)
$env:GITHUB_ACTIONS='true'; .venv\Scripts\pytest.exe -q

# 3. Run deterministic offline evaluations ($0, zero network)
.venv\Scripts\python.exe evals\run_eval.py --mode deterministic
```
*(Linux/CI: `pip install -r requirements.txt && pytest -q && python evals/run_eval.py --mode deterministic`.)*

### 6.4 Known Coverage Gaps
- Deterministic artifact checks (`verification_scope="deterministic_artifacts_only"`) cannot detect non-numeric semantic distortions or paraphrased fabrications that reuse valid numbers/URLs.
- All Redis Lua CAS, OpenAI Structured Outputs, and Telegram tests run against mocks/simulators (no live staging Upstash Redis or Telegram test channel in CI).
- Candidate-gate precision on `v1` datasets reflects `origin/main`'s existing 9-topic taxonomy (deferred to PR 3's 7-domain scope + `v2_scope` datasets).
- Legacy historical `data/digests.json` entries lacking `run_at` fall back to their stored `date` string.

---

## 7. Outstanding Work & Recommended Next Actions for Codex

### 7.1 Single Unresolved Automated Codex Finding on PR #84 (`bc601e7`)
- **Finding ID:** `4908477314` (`2026-12-14T04:52:19Z`, `src/grounding.py:553`, **P2**):
  > **Require the exact magnitude when normalizing million/billion claims**
  > When source text contains any occurrence of `million` or `billion`, these fallbacks accept a generated `1M` or `1B` specification regardless of the source's actual number. For example, source text `The model supports 128 million tokens of context in the latest public release.` incorrectly verifies generated text `The model supports 1M tokens of context.` with `(True, [])`. Normalize complete numeric quantities to equivalent magnitudes instead of treating the presence of a magnitude word as evidence for exactly one million or billion.

### 7.2 Recommended Next Actions (Strictly Within PR #84)
1. **Audit `_quantitative_claim_supported()` in `src/grounding.py` holistically (don't patch just one `if`!):**
   - Delete the bare `"million" in evidence_norm` and `"billion" in evidence_norm` fallbacks.
   - Instead, normalize complete numeric+magnitude expressions in BOTH source and generated text to exact canonical values (e.g., `128 million` / `128,000,000` / `128M` → `128m`; `1 million` / `1,000,000` / `1M` → `1m`; `1.5 billion` / `1.5B` → `1.5b`, and similarly check `k`/`thousand` and raw comma-separated numbers with exact word boundaries).
   - Audit every remaining substring `in evidence_norm` check in `src/grounding.py` (especially `tech_spec`, `version`, `prose_quant`, `prose_multiplier`, and `score_value`) to ensure **zero** bare substring or unanchored numeric-prefix fallbacks remain anywhere in the file!
2. **Add targeted regression tests** in `tests/test_pr1_review_blockers.py` (`128 million` rejecting `1M`, `128 million` accepting `128M`, `1,000,000` accepting `1M`, `2.5 billion` rejecting `1B` and accepting `2.5B`, etc.) without modifying the 3 frozen datasets in `evals/`.
3. **Run full verification** (`$env:GITHUB_ACTIONS='true'; .venv\Scripts\pytest.exe -q` + `evals/run_eval.py --mode deterministic`), push to `feat/redesign-pr1-phase-a-hardening`, confirm green CI + zero new Codex comments, and **stop for final independent merge approval of PR #84**.

---

## 8. Infrastructure, Costs & Open Owner Verifications

### 8.1 Verified Live Baseline (Dec 13, 2026 Run `49144079928`, Zero Secrets Accessed)
- **GitHub Repo:** Public (`private: false`), size `2.15 MB`, free standard Linux Actions runners.
- **Secrets configured (names only):** `OPENAI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `KV_REST_API_URL`, `KV_REST_API_TOKEN`. Repo variables: `[]`.
- **Measured OpenAI token cost:** `gpt-6.1-sol` (3,322 in / 794 out, 328 reasoning = \$0.0146) + `gpt-6-luna` (2,583 in / 698 out, 331 reasoning = \$0.0006) = **~\$0.015/day (~\$0.46/mo)**. Target decoupled projection: **~\$0.55–\$1.15/mo** (OpenAI only; \$0 infra).
- **Compute reduction (after PRs 4–5):** Eliminating 98–113 min `sleep` holds drops Actions compute from ~1,000–3,000+ min/mo down to **~180–240 min/mo** (~85% reduction).
- **Projected Redis usage (after PR 2):** ~3.5–5 MB steady-state storage (~2% of 250 MB Upstash Free), ~8k–12k cmds/mo (~2.4% of 500k Free), ~150–250 MB/mo bandwidth (~2.5% of 10 GB Free).

### 8.2 Open Owner Verifications (Must Be Resolved Before PR 2 / PR 5 — Not Blocking PR 1)
1. **Redis (Required before PR 2 merge):** Owner must verify in Vercel/Upstash console: (a) actual provider & database ownership, (b) subscription tier & limits, (c) persistence & eviction policy (recommend eviction `disabled` with explicit per-key TTLs), (d) whether the Redis DB is linked to the obsolete `ai-research-whatsapp-digest` Vercel project (deleting that Vercel project could delete a linked DB!), and (e) capacity/cost confirmation.
2. **External Scheduler (Required before PR 5 cutover):** Owner must verify: (a) external scheduler provider currently dispatching `daily-news.yml` at `12:01 CT` as `vickey-kapoor`, (b) current config, (c) PAT/App auth & expiration date, (d) native `America/Chicago` DST support (vs dual UTC slots), and (e) ability to retarget to `deliver.yml` at `07:30 AM Central`.

---

## 9. Phased Implementation Roadmap & 10. Approval Gates

| Phase | Scope | Status | Gate |
|---|---|---|---|
| **PR 1 (#84)** | Phase A reliability, grounding, atomic claims, single-topic silent-quiet-day hardening on `main` | **In progress (1 P2 finding left: `4908477314`)** | Authorized; requires final independent review & approval before merge |
| **PR 2** | Separated Redis Collection & Daily Digest state planes (3A), immutable snapshots + post-persistence checkpoints (3B), `digest-state` orphan branch archive + non-destructive migration (3C) | **Not started** | Requires PR 1 merge + Redis verification + explicit approval |
| **PR 3** | 7 approved engineering focus areas & 7 exclusions, 7-field technical brief schema, versioned `evals/v2_scope_dataset.json` & `evals/v2_scope_holdout.json` | **Not started** | Requires PR 2 merge + explicit approval |
| **PR 4** | Decoupled workflows (`collect.yml`, `process.yml`, `recover.yml`, `deliver.yml`) in `DELIVERY_DRY_RUN=true` shadow mode for 3–5 days | **Not started** | Requires PR 3 merge + explicit approval |
| **PR 5** | Retarget external scheduler to `07:30 AM America/Chicago` (`deliver.yml`), enable live delivery, retire monolithic `daily-news.yml` (retain 14d for rollback) | **Not started** | Requires shadow validation + scheduler verification + explicit approval |

**Non-Negotiable Restrictions:** Never modify/merge PR #83; never merge PR #84 unapproved; never start PR 2 unapproved; never provision paid/new infra, alter production secrets/scheduler, trigger Telegram delivery, or run paid LLM evals without explicit approval.

---

## 11. Engineering Lessons Learned (Avoid Repeating These!)

1. **Never use bare substring membership (`in evidence_norm`) in deterministic grounding (`src/grounding.py`):**
   - Almost every repeat P2 finding on PR #84 (`$1` matching `$10`, `pip install torch` matching `pip install torchao`, `"million"` matching `1M` against `128 million`, cross-sentence metric/direction mix-ups) came from an overly permissive fallback or substring match!
   - **Rule for Codex:** Always compare **parsed, canonicalized structured tuples/tokens** (exact numeric magnitudes, exact `shlex` token tuples, same-sentence `(metric, value, direction)` and `(benchmark, value)` bindings) and **audit the entire file** whenever fixing one grounding class so sibling bugs don't surface one-by-one across review rounds.
2. **Design distributed locks default-locked from day one (never default-releasable):**
   - Having a workflow `if: always() && steps.send.outcome == 'failure'` cleanup step that released `"sending"` claims created a fatal duplicate-send hole whenever Redis status persistence failed or a process crashed.
   - **Rule for Codex:** Claims must be born locked (`sending`), transitioned via owner-checked atomic Lua CAS, and released **only** on positively proven non-delivery (`PreDeliveryError` with explicit boolean `ok: false` and non-5xx `error_code`).
3. **Never swallow sub-request exceptions silently inside collectors:**
   - Individual fetchers catching `except Exception: return []` caused `fetch_all()` to misclassify total outages (and HN listing-OK/stories-failed outages) as healthy quiet days. Always propagate explicit `(attempted, succeeded, failed)` counts per sub-stage (`listing` vs `item` fetches).
4. **Enforce one canonical timezone (`America/Chicago`) across ALL date keys:**
   - Mixing UTC dates in `json_exporter.py` with `America/Chicago` dates in `schedule_guard.py` and `digest_claim.py` breaks every evening run after 18:00 CST / 19:00 CDT. Always store UTC timestamps for chronology (`run_at`) and derive calendar day keys in `DIGEST_TIMEZONE`.
5. **Mirror GitHub Actions CI environment locally before pushing:**
   - Two local-vs-CI surprises happened: (a) live `data/digests.json` containing today's date triggered same-day duplicate guards in tests, and (b) GitHub Actions sets `GITHUB_ACTIONS=true` automatically without secrets. Always run `$env:GITHUB_ACTIONS='true'; pytest -q` locally and keep `tests/conftest.py` explicitly isolated.
6. **Verify live remote default branch (`origin/main`) before branching:**
   - PR #83 suffered a costly conflict because the local workspace sat on a 7-month-stale `master` branch (`940348e`) while production had moved to `origin/main` (`b2478cc`). Always `git fetch origin main` and verify the base SHA before creating any feature branch.
