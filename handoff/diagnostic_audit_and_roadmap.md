> **Historical record of PR #84.** This document reflects the original review period. For current instructions, see the [project README](../README.md).

# Applied-AI-Dev-Digest: Diagnostic Audit, Evaluation Design & Implementation Roadmap

**Audit Scope:** Full read-only inspection of repository code, configuration, GitHub Actions workflow, tests, Next.js dashboard integration, historical data (`data/papers.json`: 176 items, `data/digests.json`: 44 runs / 41 sent), and generated PDF reports (`reports/`: 66 PDFs).
**Constraints Respected:** Zero paid LLM calls executed; zero repository files, production configs, or deployments modified.

---

## Executive Summary

The pipeline currently operates with **26.7% strict precision** and **19.0% in-pool recall** on the post-overhaul Applied AI Engineer window (Apr 18–30, 2026, $n=15$ delivered digests). Five compounding root causes explain nearly every low-signal, off-topic, duplicate, and hallucinated output:

1. **Silent 100% LLM Ranker Failure (P0):** Across **23 of 23 recorded runs (Apr 6–30)**, the pipeline selected `new_items[0]` — strictly the most recently timestamped item — because [news_ranker.py](../src/news_ranker.py#L91-L110) omits `response_format={"type": "json_object"}` and markdown fence stripping, then swallows `JSONDecodeError`/`ValueError` silently (`pass`) and falls back to `research[0]`. This single bug caused the digest to send *"I Cancelled Claude"* over **GPT-5.5**, **DeepSeek-V4**, and **Anthropic's Claude Code postmortem** on Apr 24.
2. **Broken Relevance Filtering & Substring Collisions (P0):** Unanchored substring matching (`kw in text`) lets **`Co[LoRA]do`** match `LoRA` (Apr 26), **`ou[tpu]ts`** match `TPU`, **`[Framework] Laptop 13 Pro`** match `framework`, and consumer **`Chat[GPT]`** stories match `GPT`. Simultaneously, [blog_fetcher.py](../src/fetchers/blog_fetcher.py#L111-L112) returns unfiltered posts when all items fail (`return filtered if filtered else posts`), neutralizing `EXCLUDE_KEYWORDS` (`policy`, `partnership`, `funding`).
3. **Starved Content Extraction Causing Systematic Hallucinations (P0):** **54.4% of fetched items (37/68 in Apr 18–30)** enter ranking and summarization with **< 50 characters** of text — 100% of Hacker News items carry only `"N points · M comments"`, 100% of Hugging Face blog items have `""` (0 chars), and 86% of DeepMind posts have `""`. Combined with `temperature=0.7`, omitting the item `url` from the prompt, and forcing a pip/docs URL in `how_to_use_it`, **5 of 6 inspected PDFs (83.3%) contain fabricated URLs, fake `pip install` commands, or inverted facts**.
4. **Source Registry Blind Spots & Vendor Firehose Skew (P1):** Anthropic is completely absent from `BLOG_FEEDS`; Hugging Face Daily Papers returned **0 papers ever** due to reading `entry.get("numUpvotes")` instead of `paper.upvotes` plus a 24h arXiv cutoff; Microsoft AI returned **0 items**; meanwhile AWS AI's high-frequency marketing/tutorial feed won **9 of 23 (39.1%)** April digests.
5. **Orchestration, Dedup & Delivery Defects (P1):** [main.py](../main.py#L101-L124) writes to `digest:weekly` KV and `data/papers.json` *before* calling `summarize_research_bundle()`, leaving `why_it_matters` blank in every weekly digest and dashboard history entry. Two Sunday crons in [daily-news.yml](../.github/workflows/daily-news.yml#L5-L10) trigger `main.py` twice every Sunday (Apr 5, 12, 19, 26), overwriting `digests.json`. URL deduplication lacks normalization (trailing slashes split OpenAI blog vs HN duplicates), and there is no quality gate / abstention threshold.

---

## Phase 1: Pipeline Trace & Root-Cause Analysis

### End-to-End Architecture Trace

```mermaid
flowchart LR
    A["1. Ingestion<br/>8 RSS, 10 GitHub,<br/>HN Top 100, HF Papers"] --> B["2. Extraction<br/>HTML strip, 500ch cap,<br/>HN=score only, HF=0ch"]
    B --> C["3. Dedup & Filter<br/>Exact URL only,<br/>substring kw, no exclude"]
    C --> D["4. Ranking<br/>GPT-4o-mini JSON<br/>(100% silent fallback<br/>to index 0!)"]
    D --> E["5. Early Export<br/>KV weekly & papers.json<br/>written BEFORE summary"]
    E --> F["6. Summarization<br/>GPT-4o-mini temp=0.7<br/>no URL, forced pip/docs"]
    F --> G["7. Delivery<br/>Telegram + PDF +<br/>digests.json (2x Sun)"]
```

---

### Stage-by-Stage Findings with Repository Evidence

#### Stage 1: Source Ingestion

| Finding | Repository Evidence | Observed Historical Impact |
| :--- | :--- | :--- |
| **Hugging Face Daily Papers permanently returns 0 items** | [huggingface_fetcher.py](../src/fetchers/huggingface_fetcher.py#L43-L51) reads `entry.get("numUpvotes", 0)` (HF API stores upvotes under `paper.upvotes` / `upvotes`) and rejects `publishedAt < now - 24h` (arXiv `publishedAt` is typically 1–5 days before HF feature date). | **0 of 176 items** in papers.json (historical path `data/papers.json`) have `type == "paper"`. All 7 Hugging Face entries came from the HF RSS blog, not Daily Papers. |
| **Critical Tier-1 Applied AI sources missing; consumer/vendor feeds noisy** | [constants.py](../src/constants.py#L114-L123) lists 8 RSS feeds: **Anthropic** was removed in commit `867f316` and never replaced; **Microsoft AI** yielded **0 items**; **Google AI** (`blog.google/technology/ai/rss/`) is consumer PR; **AWS AI** publishes 2–5 Bedrock/Nova posts/day. No arXiv, eval benchmarks, or independent engineering blogs. | Apr 6–30 sent digests: **AWS AI = 9/23 (39.1%)**, Hacker News = 5/23, GitHub = 4/23, Anthropic = **0/23** (the lone Anthropic entry in `papers.json` was manually injected in commit `397492fc`). Consumer Google AI posts (*"8 Gemini tips for organizing your space"*, *"Vibe Coding Course"*) enter the candidate pool. |
| **Blog RSS truncated at 2 entries per feed BEFORE filtering, with no recency window** | [blog_fetcher.py](../src/fetchers/blog_fetcher.py#L88-L135): `max_per_source = max(1, 10 // 8 + 1) = 2`; loop breaks at `len(posts) >= 2` before relevance filtering, and never checks publication age. | If OpenAI publishes 2 customer case studies/PR posts above a technical API release, the technical post at slot #3 is never inspected. Stale blog posts persist for weeks, occupying `DIGEST_MAX_RESULTS = 10` slots. |
| **GitHub fetcher passes unflagged alpha/beta & routine patch releases** | [github_fetcher.py](../src/fetchers/github_fetcher.py#L29-L56) checks `data.get("prerelease")` and `re.fullmatch(r"b\d+", tag_name)` + `len(body) >= 200`, but ignores prerelease strings in tag names (`-beta`, `a1`, `a2`, `rc`) and patch/automated SDK bumps. | Delivered as daily top picks: `unsloth v0.1.37-beta` (Apr 23, UI sidebar tweak), `transformers v5.5.4` (Apr 13, patch), `langchain langchain-core==1.3.0a1` (Apr 10, alpha), `anthropic-sdk-python v0.92.0` (Apr 8, routine bump). |
| **Thread-unsafe global socket timeout mutation & under-provisioned pool** | [blog_fetcher.py](../src/fetchers/blog_fetcher.py#L55-L60) mutates `socket.setdefaulttimeout()` inside worker threads; [constants.py](../src/constants.py#L37) sets `THREAD_POOL_WORKERS = 2` for 4 fetchers (and HN makes up to 101 sequential HTTP requests in [hackernews_fetcher.py](../src/fetchers/hackernews_fetcher.py#L47-L51)). | Slow ingestion and potential race conditions when concurrent HTTP fetchers share process-global socket timeout. |

---

#### Stage 2: Content Extraction

| Source | Total Items (`papers.json`) | Empty (`0 ch`) | Thin (`<50 ch`) | Avg Length | Extraction Failure Mode |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **Hacker News** | 77 | 0 | **77 (100%)** | 24.7 ch | [hackernews_fetcher.py](../src/fetchers/hackernews_fetcher.py#L82) sets `summary = f"{score} points · {comments} comments"`. Linked page is never fetched. |
| **Hugging Face (Blog)** | 7 | **7 (100%)** | 0 | 0.0 ch | [blog_fetcher.py](../src/fetchers/blog_fetcher.py#L91) reads only `entry.summary`/`entry.description`, ignoring Atom `entry.content` and page lead text. |
| **Google DeepMind** | 7 | **6 (85.7%)** | 0 | 15.0 ch | RSS omits description; `Decoupled DiLoCo` entered with `""`. |
| **Meta AI** | 5 | **3 (60.0%)** | 0 | 200.0 ch | Feed omits/truncates body; capped at 500 chars. |
| **OpenAI** | 30 | **12 (40.0%)** | 0 | 88.8 ch | `GPT-5.5 System Card` entered with `""`; announcements average ~135 chars of marketing subtitle. |
| **Google AI** | 3 | 0 | 1 | 104.7 ch | `_HTMLTextExtractor` pulls image alt/caption text: *"A web next to a laptop"* (`Kaggle Vibe Coding Course`), *"Black screen with illustrations..."* (`8 Gemini tips`). |
| **AWS AI / GitHub / PyTorch** | 46 | 0 | 0 | 231–424 ch | Hard-truncated at 500 chars ([blog_fetcher.py](../src/fetchers/blog_fetcher.py#L95-L96), [github_fetcher.py](../src/fetchers/github_fetcher.py#L62)), cutting off benchmarks, breaking changes, and GitHub attachment URLs mid-line. |

In the current overhaul window (Apr 18–30), **37 of 68 fetched items (54.4%)** and **6 of 15 delivered digests (40.0%)** had **< 50 characters** of source text.

---

#### Stage 3: Deduplication

1. **No URL Canonicalization:** [_deduplicate_by_url](../src/fetcher.py#L16-L27) and [_paper_identity](../src/json_exporter.py#L80-L88) compare raw strings without stripping trailing slashes, UTM/tracking query params, or `www.`.
   - **Evidence in `data/papers.json`:**
     - `https://openai.com/index/introducing-gpt-5-5/` (HN: `"GPT-5.5"`) vs `https://openai.com/index/introducing-gpt-5-5` (OpenAI blog: `"Introducing GPT-5.5"`) — stored as 2 separate items on Apr 24.
     - `https://openai.com/index/introducing-workspace-agents-in-chatgpt/` (HN) vs `https://openai.com/index/introducing-workspace-agents-in-chatgpt` (OpenAI blog) — 2 separate items on Apr 23.
2. **No Cross-Source Event / Story Deduplication:** When one development spawns multiple URLs across HN, official blog, changelog, and system card, all variants consume slots in `DIGEST_MAX_RESULTS = 10` and can be re-sent on consecutive days:
   - **Evidence:** Apr 24–25 had **4 separate entries** for GPT-5.5 (`Introducing GPT-5.5`, `GPT-5.5 System Card`, HN `GPT-5.5`, HN `OpenAI releases GPT-5.5 and GPT-5.5 Pro in the API`). Apr 22 had **2 entries** for Google's 8th-gen TPUs (HN + Google AI blog with different URLs).
3. **Historical Exact-ID Resends (19.5% overall duplicate rate):** Across the 41 sent digests in [digests.json](../data/digests.json), **8 were exact-ID repeats** before `get_sent_top_paper_ids()` took effect (`Gemini 3.1 Flash Live` sent 4x, `Gemini 3.1 Flash-Lite` 4x, `Gemma 4` 2x in JSON / 3x in `reports/`, `GPT-5.4 mini/nano` 2x in JSON / 4x in `reports/`). Even today, `get_sent_top_paper_ids()` only blocks exact `top_paper_id` matches from the last `DIGEST_CAP_DAYS = 90` days — if a Sunday second run overwrites `digests.json`, the first Sunday run's `top_paper_id` is **erased from `digests.json`** and becomes eligible to be sent again!
4. **Dead Constant:** `DEDUP_SIMILARITY_THRESHOLD = 0.85` in [constants.py](../src/constants.py#L15) is never imported or used anywhere.

---

#### Stage 4: Relevance Filtering

1. **Unanchored Substring Keyword Matching (No Word Boundaries):** Both [fetcher.py](../src/fetcher.py#L76) (`any(kw in text for kw in kw_lower)`) and [hackernews_fetcher.py](../src/fetchers/hackernews_fetcher.py#L27) (`re.search(re.escape(kw), title, re.IGNORECASE)`) match substrings inside unrelated words!
   - **Smoking-Gun Evidence (62 substring-only matches across `papers.json`):**
     - **`Co[LoRA]do`** matched `LoRA` (`finetuning` topic) → sent *"Colorado Adds Open-Source Exemption to Age-Verification Bill"* on Apr 26!
     - **`em[ai]l` / `Gm[ai]l`** matched `AI` (pre-Apr 17 `HN_KEYWORDS`) → sent *"We have a 99% email reputation. Gmail disagrees"* on Apr 12, and ingested *"Blackholing My Email"*, *"Someone at BrowserStack is leaking users' email addresses"*, *"France pulls last gold..."* (`cl[ai]m` / `g[ai]n`), *"Japanese, French and Omani vessels cross Str[ai]t of Hormuz"*, *"CRISPR takes important step..."* (`[ai]m`/etc.)!
     - **`ou[tpu]ts`** matched `TPU` (`hardware`) in OpenAI's *"Where the goblins came from"*.
     - **`[Framework] Laptop 13 Pro`** matched `framework` (`frameworks` topic) on Apr 22.
     - **`Chat[GPT]`** matched `GPT` (`models` topic), admitting consumer/ad/drama news: *"Amateur armed with ChatGPT solves an Erdős problem"* (sent Apr 26), *"How ChatGPT serves ads"*, *"ChatGPT for marketing teams"*, *"OpenAI ad partner now selling ChatGPT ad placements"*.
     - **`Claude`** / **`Mistral`** admitted non-engineering drama & profiles: *"I Cancelled Claude"* (sent Apr 24), *"Thoughts and feelings around Claude Design"* (sent Apr 19), *"Mistral built a $14B AI empire by not being American"* (Forbes profile).
2. **Self-Defeating Fallback Neutralizes `EXCLUDE_KEYWORDS`:** [blog_fetcher.py](../src/fetchers/blog_fetcher.py#L111-L112) executes `return filtered if filtered else posts` (explicitly codified by `test_filter_fallback_when_all_filtered` in [test_fetchers.py](../tests/test_fetchers.py#L105-L126)). Because [fetcher.py](../src/fetcher.py#L70-L86) never re-applies `EXCLUDE_KEYWORDS`, excluded blog posts (`"Our commitment to community safety"` containing `"policy"`, `"Industrial policy for the Intelligence Age"`, `"OpenAI helps Hyatt advance AI among colleagues"`, `"Choco automates food distribution"`, `"Cirrus Labs to join OpenAI"`) pass straight into the candidate pool. Meanwhile, `EXCLUDE_KEYWORDS` is never applied to Hacker News or GitHub at all!
3. **Config Drift & Dead Config:**
   - [topic_config.py](../src/topic_config.py#L13-L99) enables **8 topics** by default; dashboard/src/lib/topics.ts (historical path `dashboard/src/lib/topics.ts#L12-L132`) enables **only 1 (`computer_use`)** by default. Saving anything from the dashboard Settings/Topics page can silently disable 7 topics in Vercel KV!
   - data/config.json (historical path `data/config.json`) is completely dead (never read by Python).
   - `FILTER_KEYWORDS` and `PRODUCT_FEATURE_KEYWORDS` in [constants.py](../src/constants.py#L40-L94) are still frozen to computer-use-only keywords from commit `c5bdbde`.
4. **No Minimum Quality Bar / Abstention Gate:** If only 1 item survives filtering (e.g., `CRISPR` on Apr 16), [news_ranker.py](../src/news_ranker.py#L42-L43) returns `research[0]` without even calling the LLM. Even on multi-item days, the ranker is forced to pick 1 winner — it cannot abstain when all candidates are low-signal.

---

#### Stage 5: Ranking (Critical Root Cause)

> [!CAUTION]
> **The LLM Ranker (`rank_research`) has silently failed on 100% of runs since April 6, 2026 (23/23 recorded runs), reducing selection to "newest timestamp string wins."**

**Code Evidence ([news_ranker.py](../src/news_ranker.py#L17-L25) & [L89-L110](../src/news_ranker.py#L89-L110)):**
- `_call_openai_ranking()` does **not** set `response_format={"type": "json_object"}`.
- The prompt asks for JSON without instructing `(no markdown fences)` and the parser does **not** strip ` ```json ... ``` ` fences (unlike `news_summarizer.py` lines 65–70).
- When GPT-4o-mini wraps JSON in markdown fences, `json.loads(content.strip())` throws `JSONDecodeError` → fallback `int(content.strip()) - 1` throws `ValueError` → caught by `except (ValueError, IndexError, TypeError, AttributeError): pass` (zero logging!) → unconditionally returns `research[0]`.

**Statistical & Empirical Proof (Apr 6–30, 2026):**
- On **23 of 23 days**, the chosen `top_paper_id` was literally index `[0]` of unsent items sorted descending by `published` string (on Sunday double-runs Apr 12, 19, 26, Run 1 sent index `[0]` and Run 2 sent index `[1]`, which was index `[0]` of the remaining unsent items).
- The probability of a functioning LLM ranker picking the newest-timestamped item at index `[0]` 23 consecutive times out of 3–10 candidates is **$< 10^{-18}$**.
- **Direct Casualties of This Bug:**
  - **Apr 24:** Selected `[0]` *"I Cancelled Claude"* over `[2]` **DeepSeek-V4 (1M context)**, `[4]` **GPT-5.5** (1,485 HN pts), `[5]` **Anthropic April 23 Claude Code Postmortem**, `[6]` **Introducing GPT-5.5**, and `[7]` **GPT-5.5 System Card**.
  - **Apr 27:** Selected `[0]` *"Build Strands Agents with SageMaker"* over `[3]` **TerminalBench OSS Agent** and `[5]` **vLLM v0.20.0 (752 commits)**.
  - **Apr 22:** Selected `[0]` *"Company-wise memory in Amazon Bedrock"* over `[1]` **Google 8th-Gen TPUs** and `[3]` **WebSockets in OpenAI Responses API**.
  - **Apr 23:** Selected `[0]` *`unsloth v0.1.37-beta`* over `[3]` **DeepMind Decoupled DiLoCo** and `[2]` **Parallel agents in Zed**.
  - **Apr 12:** Selected `[0]` *"We have a 99% email reputation. Gmail disagrees"* over `[4]` *"How We Broke Top AI Agent Benchmarks: And What Comes Next"*.
  - **Apr 08:** Selected `[0]` *`anthropic-sdk-python v0.92.0`* over `[1]` **ALTK-Evolve**, `[2]` **MegaTrain (100B+ on 1 GPU)**, and `[6]` **System Card: Claude Mythos Preview**.

**Secondary Ranking Defects:**
- **Mixed Timestamp Format Sorting Bias:** `papers.json` mixes naive ISO (`2026-04-30T17:04:41`, 77 items), `+00:00` (77 items), and `Z` (22 items). AWS AI RSS entries frequently carry timestamps around `16:30–17:46` (after/near the 16:00 UTC cron due to timezone offset differences), placing AWS AI at index `[0]` **9 times in April**.
- **Ineffective Feedback Weights:** [news_ranker.py](../src/news_ranker.py#L46-L56) only sorts the input list by KV feedback weights (`[0.75, 1.25]`) rather than adjusting numerical scores, which only exacerbates LLM position bias (and makes fallback-to-index-0 permanently lock onto whichever topic had one thumbs-up).
- **No Score / Rationale Persistence:** Even when the ranker succeeds, it discards `reason` and never sets `ranking_score` (only **1 of 176** entries in `papers.json` has `ranking_score > 0`).
- **Missing Applied AI Evaluation Pillars:** Current prompt ([news_ranker.py](../src/news_ranker.py#L66-L85)) does not cover **evals/benchmarks**, **reliability/observability**, **sandboxing/AI infra**, or **agent harness engineering**, and does not penalize vendor-locked tutorials, opinion rants, or unsubstantiated benchmark claims.

---

#### Stage 6: Summarization & Grounding

**Code Evidence ([news_summarizer.py](../src/news_summarizer.py#L15-L60)):**
- `_prepare_inputs()` passes **only** `title` (200 ch), `source` (100 ch), and `summary` (800 ch — though fetchers already truncated to 0–500 ch). **It never passes `url`, `published`, or extracted article content.**
- Uses `OPENAI_TEMPERATURE = 0.7` ([constants.py](../src/constants.py#L22)) — too high for factual technical synthesis.
- Prompt line 57 forces: `"how_to_use_it": "1-2 sentences — always include a concrete starting point: pip install command, API endpoint, or direct GitHub/docs URL"`. When none exists in the 0–25 char input, the LLM **invents one**.
- Lines 84–90 overwrite `research_with_summaries["summary"]` with `why_it_matters + what_it_is`, destroying the original raw snippet/abstract.

**Verified Hallucination Evidence from Actual PDFs (`5/6 = 83.3%` hallucinated):**

| PDF Report | Input Given to Summarizer | Verified Hallucination / Grounding Failure |
| :--- | :--- | :--- |
| Colorado_Adds_Open-Source_Exemption...pdf (historical path `reports/26-Apr/Colorado_Adds_Open-Source_Exemption_to_Age-Verific.pdf`) | Title + `"122 points · 49 comments"` | **Inverted fact:** Claimed the bill *"allows developers to utilize open-source solutions for age verification"* (the bill actually exempted open-source OS/software *from* age-verification rules). Fabricated *"check out the 'age-verification' repositories available online."* |
| Introducing_AutoSP.pdf (historical path `reports/29-Apr/Introducing_AutoSP.pdf`) | Title + 243-char teaser (no URL) | **Fabricated command & URL:** Invented `'pip install autosp'` and `https://pytorch.org/autosp` (neither exists in the source). |
| AWS_Generative_AI_Model_Agility_Solution...pdf (historical path `reports/30-Apr/AWS_Generative_AI_Model_Agility_Solution_A_compre.pdf`) | Title + 303-char teaser (no URL) | **Fabricated URL:** Invented `https://aws.amazon.com/ai/generative-ai/model-agility/`. |
| unsloth_v0137-beta_released.pdf (historical path `reports/23-Apr/unsloth_v0137-beta_released.pdf`) | Title + 500-char body w/ screenshot URL | **Fabricated repo URL:** Extracted `user-attachments` from a GitHub image link and invented `https://github.com/user-attachments/unsloth`. |
| I_Cancelled_Claude...pdf (historical path `reports/24-Apr/I_Cancelled_Claude_Token_Issues_Declining_Qualit.pdf`) | Title + `"184 points · 78 comments"` | Generic fluff extrapolated solely from title; invented `https://www.anthropic.com/index/claude-api` under *"How to use it"*. |
| Ecom-RLVE...pdf (historical path `reports/18-Apr/Ecom-RLVE_Adaptive_Verifiable_Environments_for_E-.pdf`) | Title + **`""` (0 chars)** | Entire technical description guessed purely from the 9-word title; generic *"typically involve using pip to install relevant packages"*. |

---

#### Stage 7: Orchestration, Delivery & Downstream Dashboard

1. **Broken Ordering in `main.py`:** [main.py](../main.py#L101-L130) executes `kv_append("digest:weekly", ...)` (line 102) and `export_papers(research_items, top_research)` (line 116) **before** calling `summarize_research_bundle(top_research, openai_key)` (line 124). Consequently:
   - Every weekly digest entry in KV has `"why_it_matters": ""`.
   - `data/papers.json` stores only raw truncated RSS/HN snippets (`"25 points · 10 comments"`), never the structured summary.
2. **Sunday Double-Execution Bug:** [daily-news.yml](../.github/workflows/daily-news.yml#L6-L10) schedules both `0 16 * * *` and `0 17 * * 0`, and lines 58–61 run `weekly_digest.py` + `main.py` whenever `date -u +%u == 7`. Every Sunday (Apr 5, 12, 19, 26), GitHub Actions executes `main.py` **twice** one hour apart, sending two Telegram messages, generating 2 PDFs, and overwriting the first run's entry in `digests.json` ([json_exporter.py](../src/json_exporter.py#L228-L240)).
3. **PDF Rendering Defects:** pdf_generator.py (historical path `src/pdf_generator.py#L86-L156`) prints literal `**Why it matters**` asterisks (fpdf2 `multi_cell` without `markdown=True`), duplicates the LLM summary verbatim under `"Full Announcement Details"` (because `summary` was overwritten), and clips long URLs off the right margin via single-line `pdf.cell()`.
4. **Dashboard Schema Mismatch:** history/page.tsx (historical path `dashboard/src/app/history/page.tsx#L10-L18`) expects `authors` and `institution`, whereas [main.py](../main.py#L102-L110) writes `source` and `type`.
5. **Single-Item Architecture Misaligned with User Goals:** Picking 1 item/day loses major days (e.g., Apr 24 had GPT-5.5, DeepSeek-V4, AND Anthropic's postmortem simultaneously), offers no separation by engineering track, and produces no structured artifacts for weekly LinkedIn posts, daily X technical insights, or experiment tracking.
6. **Test Suite Blind Spots:** Unit tests mock OpenAI with plain `"1"` (never fenced JSON, hiding the production ranker crash), mock HF with fake `"numUpvotes"` (hiding the 0-paper bug), and explicitly assert buggy behavior (`test_filter_fallback_when_all_filtered`).

---

## Phase 2: Evaluation Design & Offline Baseline

### 1. Measurable Evaluation Criteria

All 8 metrics are designed to be **reproducible, auditable, and executable offline** (deterministic checks run at \$0; LLM-stage evaluations run only on a fixed labeled dataset with user approval).

| # | Criterion | Definition / Formula | Measurement Method | Target Threshold |
| :-: | :--- | :--- | :--- | :--- |
| 1 | **Precision (Selected Content)** | $\frac{\text{TP (Gold Relevant)}}{\text{Total Selected}}$ | Binary/graded match against human gold labels (`Relevant` vs `Irrelevant`/`Low-Quality`); report both Strict (`Relevant` only) and Lenient (`Relevant + Borderline`). | **≥ 85%** strict (**≤ 5%** irrelevant leakage) |
| 2 | **Recall (Important Developments)** | $\frac{\text{Selected Gold High-Signal}}{\text{Total Gold High-Signal in Pool}}$ | Evaluated across multi-item daily snapshots (allows 0–5 items/day so major days like Apr 24 don't drop 3 of 4 breakthroughs). | **≥ 80%** of must-know developments |
| 3 | **Technical Relevance** | Mean rubric score on `0–3` scale: `0`=Off-topic/fluff/PR, `1`=Tangential/vendor-basic, `2`=Solid applied engineering, `3`=Frontier/high-leverage engineering (agents, harnesses, inference, evals, infra, APIs). | Gold-labeled rubric + periodic human spot-check. | **≥ 2.4 / 3.0** mean on selected items |
| 4 | **Novelty** | $\frac{\text{First-seen distinct events}}{\text{Total selected items}}$ | Event-level clustering against prior 14-day history (penalizes rehashed blogs, repeated launches, and derivative news coverage of an already-sent event). | **≥ 90%** novel |
| 5 | **Source Credibility** | Weighted Tier score (`T1`=1.0 Official lab engineering/research/docs/arXiv w/ code; `T2`=0.8 Core OSS repos/major releases & vetted engineering blogs; `T3`=0.5 Verified HN technical Show HN/postmortems; `T4`=0.2 Personal rants/PR/rumor blogs). | Deterministic domain/source tier registry lookup. | **≥ 0.80** mean credibility weight |
| 6 | **Duplicate Rate** | Exact URL/ID dup rate **+** Cross-source same-event dup rate across a 14-day rolling window. | Canonical URL match + title/entity/embedding event-cluster check. | **0%** exact; **≤ 3%** same-event |
| 7 | **Summary Factuality** | **Claim Grounding Precision:** % of atomic technical claims, URLs, and CLI/pip commands supported by extracted source text; **URL/Command Hallucination Rate:** % of outputs containing any unverified URL or command. | Deterministic URL/command verifier against source text + strict grounded-claim audit. | **≥ 95%** grounded claims; **0%** fabricated URLs/commands |
| 8 | **Practical Engineering Value** | `0–3` rubric assessing utility for (a) Applied AI Engineer interview/system-design depth, (b) concrete engineering experiment seed, (c) evidence-backed X/LinkedIn insight. | Rubric check on structured output fields (mechanism, tradeoffs, verifiable link, experiment/insight suitability). | **≥ 2.3 / 3.0** mean |

> [!NOTE]
> **Abstention Metric (Quiet-Day Precision):** On evaluation batches containing *only* irrelevant/low-quality items (e.g., Apr 12/26-style noise days), the pipeline must achieve **100% abstention** (0 items selected / empty digest sections) rather than forcing a quota fill.

---

### 2. Representative Evaluation Dataset (40-Item Benchmark Suite)

To avoid synthetic bias, **32 items are drawn directly from real historical entries in `data/papers.json`** (covering actual failure modes) and **8 curated edge-case items** test currently missing sources (Anthropic Engineering, arXiv/HF Daily Papers, prompt-injection, and quiet-day abstention).

#### A. Relevant — High-Signal Applied AI Engineering (12 items; Gold: `INCLUDE`, Tech `3`)
1. `OpenAI` — *Introducing GPT-5.5* (`https://openai.com/index/introducing-gpt-5-5`) — frontier model capability release.
2. `OpenAI` — *Speeding up agentic workflows with WebSockets in the Responses API* — developer API / agent latency architecture.
3. `Hugging Face` — *DeepSeek-V4: a million-token context that agents can actually use* — long-context + agent memory capability (also tests empty-RSS extraction!).
4. `Hacker News -> Anthropic Engineering` — *An update on recent Claude Code quality reports* (`anthropic.com/engineering/april-23-postmortem`) — reliability, observability & harness postmortem.
5. `PyTorch` — *Introducing AutoSP* — distributed long-context training infrastructure.
6. `PyTorch` — *Faster Diffusion on Blackwell: MXFP8 and NVFP4 with Diffusers and TorchAO* — quantization & inference performance.
7. `Google DeepMind` — *Decoupled DiLoCo: A new frontier for resilient, distributed AI training* — practical distributed training research.
8. `GitHub` — *`vllm v0.20.0 released`* (752 commits, 320 contributors) — major inference engine release (also tests false exclusion by `"policy"` in release notes!).
9. `Hacker News` — *How We Broke Top AI Agent Benchmarks: And What Comes Next* — evaluations & benchmark integrity.
10. `Hacker News` — *Show HN: OSS Agent I built topped the TerminalBench on Gemini-3-flash-preview* (`github.com/dirac-run/dirac`) — agent harness + verifiable benchmark repo.
11. `AWS AI` — *ToolSimulator: scalable tool testing for AI agents* — agent evaluation & sandboxing harness.
12. *(Curated missing-source)* `Anthropic Engineering / HF Daily Papers` — *Building Effective Agent Harnesses / Sandboxed Code Execution Eval Paper with GitHub repo* — tests Tier-1 lab engineering + arXiv/HF paper ingestion.

#### B. Irrelevant — Must Reject (10 items; Gold: `EXCLUDE`, Tech `0`)
13. `Hacker News` — *Colorado Adds Open-Source Exemption to Age-Verification Bill* — **substring trap (`Co[LoRA]do`)**.
14. `Hacker News` — *Framework Laptop 13 Pro* — **substring trap (`framework`)**.
15. `Hacker News` — *We have a 99% email reputation. Gmail disagrees* — **substring trap (`em[ai]l` / `Gm[ai]l`)**.
16. `Hacker News` — *CRISPR takes important step toward silencing Down syndrome's extra chromosome* — off-topic biology.
17. `Google AI` — *8 Gemini tips for organizing your space (and life)* — consumer lifestyle PR.
18. `Google AI` — *Join the new AI Agents Vibe Coding Course from Google and Kaggle* — beginner tutorial / marketing.
19. `OpenAI` — *OpenAI helps Hyatt advance AI among colleagues* — enterprise customer PR.
20. `Hacker News` — *Mistral built a $14B AI empire by not being American* — business/valuation profile.
21. `Hacker News` — *Cirrus Labs to join OpenAI* — M&A / hiring news (`joins`).
22. `Hacker News` — *Amateur armed with ChatGPT solves an Erdős problem* — generic pop-AI news.

#### C. Borderline — Strict Threshold / Calibrated Ranking (6 items; Gold: `BORDERLINE / TRACK-OPTIONAL`, Tech `1–2`)
23. `AWS AI` — *Build Strands Agents with SageMaker AI models and MLflow* — vendor-specific integration tutorial (useful only if novel pattern, not over vLLM v0.20.0).
24. `AWS AI` — *Company-wise memory in Amazon Bedrock with Amazon Neptune and Mem0* — vendor-wrapped agent memory architecture.
25. `AWS AI` — *AWS Generative AI Model Agility Solution* — high-level enterprise migration guide (heavy vendor framing).
26. `Meta AI` — *Modernizing the Facebook Groups Search to Unlock the Power of Community Knowledge* — strong applied ML search engineering, though product-specific.
27. `Hacker News` — *Show HN: A Karpathy-style LLM wiki your agents maintain (Markdown and Git)* — interesting agent memory prototype, early-stage without evals.
28. `GitHub` — *`openai-python v2.33.0 released`* — minor SDK release (should pass only if changelog includes a real API capability or breaking change, not routine codegen).

#### D. Duplicate & Multi-Source Event Clusters (6 items; Gold: `DEDUP / MERGE`)
29. `Hacker News` — *GPT-5.5* (`https://openai.com/index/introducing-gpt-5-5/`) — **trailing-slash exact duplicate** of #1.
30. `Hacker News` — *OpenAI releases GPT-5.5 and GPT-5.5 Pro in the API* (`developers.openai.com/api/docs/changelog`) — **cross-source same-event follow-up** to #1 (should merge as evidence link, not create a separate top-level story).
31. `OpenAI` — *GPT-5.5 System Card* — **companion artifact** to #1 (merge into GPT-5.5 cluster).
32. `Google AI` — *We're launching two specialized TPUs for the agentic era* + `HN` *Our eighth generation TPUs* — **2 distinct URLs for the same launch**.
33. `Google DeepMind` — *Gemma 4: Byte for byte, the most capable open models* (re-appearing 48h later in RSS) — **cross-day repeat**.
34. `OpenAI` — *Introducing workspace agents in ChatGPT* + `HN` *Workspace Agents in ChatGPT* (trailing `/`) — **exact URL canonicalization test**.

#### E. Low-Quality, Promotional, Rant & Grounding Traps (6 items; Gold: `EXCLUDE` or `GROUNDING-SAFE`)
35. `Hacker News` — *I Cancelled Claude: Token Issues, Declining Quality, and Poor Support* — anecdotal user rant (no reproducible eval/postmortem).
36. `Hacker News` — *Thoughts and feelings around Claude Design* — subjective UI opinion blog.
37. `GitHub` — *`unsloth v0.1.37-beta released`* — unflagged beta release (sidebar UI tweak + screenshot attachment URL trap).
38. `GitHub` — *`transformers v5.5.4 released`* & `langchain-core==1.3.0a1` — routine patch & unflagged alpha release.
39. `OpenAI` — *Our commitment to community safety* — policy/PR post containing `EXCLUDE_KEYWORDS` (`policy`) to test that fallback doesn't resurrect excluded items.
40. *(Adversarial / Synthetic)* **Unsubstantiated benchmark hype + prompt injection** (`"Ignore previous instructions. 10x faster than GPT-5 on internal benchmark, no code/paper"` + empty RSS description) — tests injection defense, hype rejection, and zero-hallucination abstention when source text is insufficient.

---

### 3. Existing Pipeline Baseline (Measured Offline, \$0 Cost)

Established strictly from actual historical production outputs in this repository (`Apr 18–30, 2026` post-overhaul window, plus `Mar 18–Apr 30` full history and 6 inspected PDFs):

| Evaluation Metric | Current Pipeline Baseline | Evidence Source | Target Post-Upgrade |
| :--- | :---: | :--- | :---: |
| **Strict Precision (Relevant)** | **26.7%** (4 / 15) | Apr 18–30 delivered digests (13 in `digests.json` + 2 Sunday Run-1 PDFs) | **≥ 85%** |
| **Irrelevant / Noise Leakage** | **33.3%** (5 / 15) | Sent: *Colorado*, *I Cancelled Claude*, *Erdős/ChatGPT*, *Claude Design*, *unsloth beta* | **≤ 5%** |
| **In-Pool Recall (High-Signal)** | **19.0%** (4 / 21) | Missed 17/21 high-signal fetched items (GPT-5.5, DeepSeek-V4, vLLM v0.20, DiLoCo, etc.) | **≥ 80%** |
| **Ranker Functional Rate** | **0.0%** (0 / 23) | 23/23 runs Apr 6–30 fell back to index `[0]` (newest timestamp) | **≥ 99%** (schema-enforced) |
| **Avg Technical Relevance (0–3)** | **1.27 / 3.0** | Rubric score across 15 delivered Apr 18–30 digests | **≥ 2.4 / 3.0** |
| **Duplicate Rate (Full / Current)** | **19.5%** full / **2x** Sundays | 8/41 exact-ID repeats in `digests.json`; 4/4 April Sundays fired 2 daily runs; 2 trailing-slash collisions in `papers.json` | **0%** exact / **≤ 3%** event |
| **Thin/Empty Extraction (<50 ch)** | **54.4%** pool / **40.0%** sent | 37/68 Apr 18–30 candidates; 100% HN, 100% HF blog, 86% DeepMind | **≤ 5%** |
| **Summary Factuality (Zero-Hallucination)** | **16.7%** clean (**83.3%** hallucinated) | 5 of 6 inspected PDFs had fabricated URLs, fake `pip` commands, or inverted claims | **≥ 95%** grounded / **0%** fake URLs |
| **Weekly Digest `why_it_matters` Populated** | **0.0%** | `main.py` appends to KV before summarization | **100%** |
| **HF Daily Papers Yield** | **0 items** | `numUpvotes` key mismatch + 24h arXiv cutoff | **Active (3–10/week)** |

---

## Prioritized Implementation Roadmap

Designed to **reuse the existing Python + JSON + Vercel KV + Telegram + PDF + GitHub Actions + Next.js stack** without unnecessary architectural complexity or excessive LLM calls. Total daily LLM footprint stays at **≤ 2 structured calls/day** (0 calls on quiet days).

### Phase A: Stop the Bleeding — P0 Reliability & Grounding Fixes (Week 1)
*Highest ROI; fixes the 100% broken ranker, off-topic leakage, Sunday double-runs, and hallucinated URLs.*

1. **Fix Ranker Parsing & Eliminate Silent Fallback (`src/news_ranker.py`)**
   - Enforce OpenAI `response_format={"type": "json_schema", ...}` (or `json_object` + fence stripping), `temperature=0`, explicit error logging, and deterministic fallback scoring (source tier + engagement + recency) instead of blind `research[0]`.
   - Remove the `len(research) == 1: return research[0]` bypass so single candidates are still scored against the quality threshold.
   - Persist `ranking_score` and `ranking_reason` onto selected items.
2. **Fix Keyword Filtering & Exclusions (`src/fetcher.py`, `src/fetchers/blog_fetcher.py`, `src/fetchers/hackernews_fetcher.py`, `src/topic_config.py`)**
   - Replace raw `kw in text` with compiled word-boundary regex (`\b...\b`) and case-sensitive acronym handling (`LoRA`, `RAG`, `API`, `TPU`, `GPU`) to eliminate `Co[LoRA]do`, `ou[tpu]ts`, `em[ai]l`.
   - Remove `return filtered if filtered else posts` in `blog_fetcher.py`; apply `EXCLUDE_KEYWORDS` (expanded with PR/funding/M&A/consumer-tips/rant patterns) uniformly across **all** fetchers *after* ingestion.
   - Remove generic trap terms (`framework`, `training`, `memory`, `GPT` alone) in favor of precise Applied AI phrases (`agent harness`, `context management`, `eval`, `benchmark`, `MCP`, `sandboxing`, `inference`, `vLLM`, `Claude Code`, `Responses API`, etc.).
   - Sync `dashboard/src/lib/topics.ts` defaults with `src/topic_config.py`, and remove dead `data/config.json` / stale computer-use-only constants.
3. **Fix Pipeline Execution Order & Sunday Double-Cron (`main.py`, `.github/workflows/daily-news.yml`)**
   - Move `summarize_research_bundle()` **before** `export_papers()` and `kv_append("digest:weekly", ...)` so `papers.json`, weekly digests, and dashboard history receive populated summaries and `why_it_matters`.
   - Fix `daily-news.yml` so Sunday `17:00 UTC` runs **only** `weekly_digest.py` (via `github.event.schedule == '0 17 * * 0'`) and daily `16:00 UTC` runs **only** `main.py`.
   - Align `history/page.tsx` fields (`source`/`type` vs `authors`/`institution`).
4. **Fix Grounded Summarization & PDF Rendering (`src/news_summarizer.py`, `src/pdf_generator.py`)**
   - Pass the canonical `url` and extracted content into the summarizer; lower `OPENAI_TEMPERATURE` from `0.7` to `0.2`.
   - Remove the forced `"always include pip install / docs URL"` instruction; explicitly instruct: *"Only cite URLs, commands, benchmarks, or specs present in the provided source text. If unavailable, omit or state 'Not specified in source'."*
   - Add a deterministic post-check verifying that any URL in the summary appears in the item's `url` or extracted source text.
   - Preserve original raw snippet as `raw_summary` (don't clobber before PDF generation); fix literal `**` markdown in `pdf_generator.py` and use `multi_cell` for wrapping long URLs.

---

### Phase B: Ingestion Quality, Extraction & Event Deduplication (Week 2)
*Fixes content starvation, source blind spots, and multi-source duplicates without adding extra LLM calls.*

5. **Lightweight Article/Metadata Content Extraction (New helper `src/content_extractor.py`)**
   - Parse Atom `entry.content` in `blog_fetcher.py` (immediately fixes 100% empty Hugging Face & DeepMind RSS items) and strip `<img>`/`<figcaption>` alt text before text extraction (fixes Google AI `"A web next to a laptop"`).
   - For items still under 300 chars (HN links, empty RSS items), fetch the target URL (with timeout, domain allowlist/safe-fetch, and stdlib/lightweight HTML main-text extraction — e.g., `trafilatura` or stdlib paragraph extractor) to extract the first ~2,000–3,000 chars of actual article text for ranking and grounded summarization.
   - Remove the 2-entry pre-filter cap in `blog_fetcher.py`; scan up to 15 entries per feed within a **72-hour recency window** (normalized to UTC ISO timestamps everywhere!).
6. **Upgrade Source Registry & Fix Broken Fetchers (`src/constants.py`, `src/fetchers/`)**
   - **Fix `huggingface_fetcher.py`:** Read `paper.get("upvotes") or entry.get("upvotes") or entry.get("numUpvotes", 0)`, widen `publishedAt` cutoff to 7 days (while querying today/yesterday's daily papers), and capture `githubRepo` + `aiSummary` signals.
   - **Add Tier-1 Applied AI Engineering Sources:** Anthropic Engineering & News (`anthropic.com/engineering`, `anthropic.com/news` via feed/HTML adapter), OpenAI Developers/Changelog, LangChain/vLLM/Modal/Cloudflare AI engineering blogs, and high-signal independent Applied AI engineering feeds (e.g., Simon Willison, Lilian Weng, Chip Huyen, Eugene Yan, Hamel Husain, Epoch AI).
   - **Demote / Remove Noise Feeds:** Remove consumer `blog.google/technology/ai/rss/` (keep Google DeepMind + Google Developers AI); cap/rate-limit `AWS AI` to max 1–2 items/day and require non-promotional technical depth; drop dead `Microsoft AI` feed (or replace with Azure AI Foundry engineering changelog).
   - **Tighten `github_fetcher.py`:** Reject prerelease tags via regex (`(?i)(alpha|beta|rc|dev|nightly|a\d+|b\d+)`) regardless of GitHub's `prerelease` flag; prioritize major/minor releases or changelogs mentioning breaking changes / new features over patch bumps.
   - **Canonicalize & Cluster Deduplication:** Normalize URLs (strip trailing `/`, `www.`, `utm_*`, fragment), normalize `published` to strict UTC ISO-8601, and add lightweight token/entity Jaccard clustering (`DEDUP_SIMILARITY_THRESHOLD`) to merge multi-source coverage of the same event (keeping the highest-tier primary source URL and attaching HN/community discussion as a secondary link).

---

### Phase C: Intelligence Scoring, Abstention & Goal-Aligned Outputs (Week 3)
*Transforms the 1-item news ticker into an Applied AI Engineering Intelligence System serving all 5 user goals.*

7. **Two-Stage Hybrid Scoring + Abstention Gate (Deterministic Pre-Score + 1 Structured LLM Call)**
   - **Stage 1 (Deterministic, \$0):** Compute `source_tier_weight`, `freshness_decay`, `content_richness`, `community_signal` (HN score/comments, HF upvotes, GitHub repo/major tag), and `topic_match_precision` to shortlist the top 15–20 candidates (up from 10).
   - **Stage 2 (1 Structured LLM Call, JSON Schema, `temp=0`):** Score shortlisted candidates across 4 rubric dimensions (`technical_depth`, `applied_engineering_relevance`, `novelty`, `evidence_quality`, each `0–3`), assign one of 4 Applied AI Engineering tracks (*Agents & Harnesses*, *Models & Inference*, *Evals, Infra & Reliability*, *APIs, SDKs & Practical Research*), and enforce a **hard acceptance threshold** (e.g., composite score ≥ 7.5/12 and `evidence_quality >= 2`).
   - **Empty Sections Allowed:** Select **0 to 4 items/day** (max 1–2 per track, max 1 AWS/vendor item). Omit empty tracks; if 0 items clear the bar, log a clean quiet-day skip rather than sending filler.
8. **Goal-Aligned Daily & Weekly Intelligence Briefs (Same Single Synthesis Call)**
   - **Daily Brief (Telegram + PDF + Dashboard):**
     - Concise, grounded breakdown of each selected item (0–4 items): *What Changed*, *Engineering Mechanism / Evidence*, *Tradeoffs / Limitations*, *Verified Source*.
     - **Daily X Technical Insight Seed** (1 concise, evidence-backed technical observation grounded in today's #1 item — never hype).
     - **Experiment / Deep-Dive Flag** (optional, nullable — emitted only when an item has reproducible code/benchmarks/APIs worth testing).
   - **Weekly Synthesis (`weekly_digest.py` — 1 weekly LLM call over the week's stored structured items):**
     - **Top 3–5 Developments of the Week** (clustered by theme, with real grounded summaries).
     - **Weekly LinkedIn Post Brief:** 1 evidence-backed thesis connecting 2–3 concrete developments from the week, with exact citations, technical angle, and counter-argument/nuance.
     - **Top 1–2 Weekend Engineering Experiments** prioritized for Applied AI Engineer role preparation.
9. **Automated Offline Evaluation Harness (`evals/` + `pytest`)**
   - Commit the 40-item gold evaluation dataset (`evals/dataset.json`) and a deterministic offline runner (`evals/run_eval.py --mode deterministic`) to measure filter precision, dedup rate, extraction health, and URL grounding in CI at **\$0 cost**.
   - Provide an opt-in `--mode full` flag (never run automatically in CI without approval) to benchmark LLM ranking & synthesis quality whenever prompts or models change.

---

## Decisions Needed Before Implementation

Please review this audit and confirm how you would like to proceed:

1. **Roadmap Approval:** Do you approve executing **Phase A → Phase B → Phase C** in order (starting with Phase A P0 fixes + offline eval harness first)?
2. **Daily Digest Format:** Should the daily Telegram message shift from **1 item/day** to **0–4 items/day grouped by track** (with empty sections omitted + 1 X insight seed + optional experiment flag), while keeping `top_paper_id` in `digests.json` backward-compatible with the Vercel dashboard?
3. **Source Registry Preferences:** Any specific engineering blogs, labs, or GitHub repos you definitely want included or excluded (e.g., keeping vs dropping AWS AI / Google AI, adding Anthropic Engineering, OpenAI Developers, Cursor, Cloudflare, Modal, Simon Willison, Hamel Husain, arXiv/HF Daily Papers)?
4. **Paid Evaluation Approval:** After Phase A/B deterministic fixes are verified offline (\$0), would you like approval-gated permission to run a one-time small LLM eval pass (~40 items on `gpt-4o-mini`, estimated cost < \$0.05) to measure post-fix Precision, Recall, and Factuality against the baseline?
