> **Historical record of PR #84.** This document reflects the original review period. For current instructions, see the [project README](../README.md).

# Applied AI Dev Digest — Authoritative Architecture Specification

> [!IMPORTANT]
> **Status:** **APPROVED FOR PHASED IMPLEMENTATION** (2026-12-13).
> All superseded draft options (Vercel dashboard restoration, quiet-day Telegram notices, overnight-only collection, direct `main`-branch daily commits, and combined collection/digest state) have been removed. Every diagram, table, schema, and workflow below reflects the authoritative approved architecture.
>
> **Implementation Gate:** Authorized for **PR 1 only** (opened as [PR #84](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/pull/84)). PRs 2–5 each require independent review and explicit approval before implementation.

---

## 1. Approved Product Scope & Non-Negotiable Constraints

### 1.1 Seven Approved Engineering Focus Areas
The intelligence pipeline selects **exclusively** from developments with concrete engineering value in:
1. **Agent engineering and harnesses:** Orchestration, planning, tool execution, computer use, and long-running agents.
2. **Context and memory management:** Context compression, retrieval, persistent memory, and collective agent memory.
3. **AI infrastructure and distributed systems:** Sandboxing, isolation, distributed execution, coordination, and autonomous scaling.
4. **Evaluations and benchmarking:** Evaluation harnesses, benchmark integrity, regression testing, and reproducibility.
5. **Reliability and observability:** Failure recovery, grounding, tracing, security, and guardrails.
6. **Inference and performance engineering:** Token efficiency, latency, caching, computational efficiency, and cost optimization.
7. **Practical research and engineering tools:** Actionable papers, open-source projects, and meaningful engineering capabilities.

### 1.2 Explicit Exclusions
- Generic model announcements (a model release qualifies **only** when it introduces meaningful, evidence-backed engineering capabilities, techniques, or actionable experiments).
- Market trends, funding rounds, valuations, acquisitions, and partnerships.
- Consumer AI features, marketing posts, and superficial beginner tutorials.
- Routine SDK/library version bumps with no capability or performance change.
- Unsubstantiated benchmark claims.

### 1.3 Delivery & Platform Rules
- **Maximum one topic per day on Telegram.** Zero additional headlines; zero weekly Telegram messages.
- **Complete Telegram silence on quiet/abstained days.** Abstentions are logged internally in Redis and the `digest-state` branch.
- **No dashboard and no Vercel hosting dependency.** The deleted Vercel dashboard (`dashboard/`) will not be restored.
- **Target delivery time:** **07:30 AM `America/Chicago`**, automatically handling daylight saving transitions (CDT `UTC-5` ↔ CST `UTC-6`).
- **Strict Stage 3 isolation:** Morning delivery executes **zero live scraping, zero ranking, and zero LLM calls**.
- **Zero new infrastructure or recurring costs.** Reuse existing GitHub Actions, existing Redis provider, existing OpenAI API, existing Telegram Bot API, and existing external scheduler.
- **PR #83 preserved as reference.** Never modify or merge PR #83; port applicable safeguards cleanly onto `origin/main`.

---

## 2. Current-State Assessment & Verified Infrastructure Inventory

### 2.1 Current Live Architecture (`origin/main` @ `b2478cc`, 2026-12-13)

```mermaid
flowchart TD
    EXT["External Scheduler (Provider unverified, dispatches 12:01 CT)"] -->|"workflow_dispatch"| GHA["GitHub Actions: daily-news.yml (ubuntu-latest)"]
    CRON["GitHub Actions Cron: 0 * * * * (85-90% ticks dropped)"] -->|"schedule"| GHA

    subgraph MONO["Monolithic Single Job (timeout: 215m)"]
        GHA --> HOLD["Hold Step: sleep up to 180m (measured 98-113m)"]
        HOLD --> GUARD["schedule_guard.py (reads data/schedule_state.json on main)"]
        GUARD --> CLAIM["digest_claim.py (Redis SET NX, 48h TTL)"]
        CLAIM --> FETCH["fetcher.py: 9 RSS + 3 Scrapers + 7 GitHub + HN + HF"]
        FETCH --> ART["article_fetcher.py: HTML + optional r.jina.ai"]
        ART --> RANK["news_ranker.py: gpt-6.1-sol (legacy fail-open fixed in PR 1)"]
        RANK --> SUM["news_summarizer.py: gpt-6-luna (grounding gate added in PR 1)"]
        SUM --> TG["telegram_sender.py (single-topic & silence enforced in PR 1)"]
        TG --> PUSH["git commit & push data/ directly to main"]
    end

    CLAIM <--> REDIS["Existing Redis via KV_REST_API_URL"]
    RANK & SUM --> OAI["OpenAI API"]
    TG --> TGAPI["Telegram Bot API"]
    PUSH --> REPO["GitHub Repo main branch"]
```

### 2.2 Verified Infrastructure Inventory

| Component | Provider | Status | Verified Facts (Zero Secret Values Accessed) |
|---|---|---|---|
| **Source Repository** | GitHub (`vickey-kapoor/Applied-AI-Dev-Digest`) | **VERIFIED** | Public repo (`private: false`), default branch `main`, HEAD `b2478cc` (`2026-12-13T18:01Z`), size `2.15 MB`. `dashboard/`, `weekly_digest.py`, and `src/pdf_generator.py` were deleted on `2026-11-01` (PRs #78–#79). |
| **Compute & CI** | GitHub Actions (`ubuntu-latest`, Python 3.11) | **VERIFIED** | `ci.yml` runs offline mocked `pytest` on every PR and push to `main`. Public repo includes free standard Linux runner minutes. Verified Dec 13 run (`49144079928`) completed in **51s**; `schedule` ticks dropped ~85–90% of hourly slots and burned **98–113 min** on `sleep` holds (Dec 5, 8, 9). |
| **GitHub Secrets & Vars** | GitHub Actions Secrets | **VERIFIED** | 5 secret names exist: `OPENAI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `KV_REST_API_URL`, `KV_REST_API_TOKEN`. Repository Variables: `[]` (using code defaults). |
| **LLM Inference** | OpenAI API (`openai==3.37.0`) | **VERIFIED** | Defaults: `gpt-6.1-sol` (ranking, documented `$2/$10` per 1M) and `gpt-6-luna` (summary, documented `$0.10/$0.50` per 1M), replacing `gpt-4o-mini` (shutdown `2027-01-14`). Verified Dec 13 usage: 3,322 in / 794 out (`gpt-6.1-sol`) + 2,583 in / 698 out (`gpt-6-luna`) = **\$0.015/day (~\$0.46/mo)**. |
| **Notification Channel** | Telegram Bot API | **VERIFIED** | Direct HTTPS `POST /sendMessage` (`Markdown`, max 4,096 chars). Verified latency ~480 ms. Free tier (30 msg/s global, 1 msg/s per chat). |
| **Blocked-Primary Fallback** | Jina AI Reader (`https://r.jina.ai/`) | **VERIFIED** | Optional HTTPS fallback in `src/article_fetcher.py` invoked **only** when a direct fetch receives Cloudflare `cf-mitigated: challenge` (e.g., `openai.com/index/*`). Guarded by `url_guard.py` + HTTPS enforcement + explicit provenance tagging (`used_reader_proxy`). |
| **Obsolete Vercel Project** | Vercel (`ai-research-whatsapp-digest.vercel.app`) | **VERIFIED OBSOLETE** | Last `vercel[bot]` deployment (`7624891412`, `2026-11-07`) **failed** after PR #79 deleted `dashboard/`. Not part of target architecture; **must verify Redis ownership before deleting Vercel project**. |
| **Redis / KV Provider** | Upstash Redis REST protocol (`KV_REST_API_URL`) | **OPEN — VERIFICATION REQUIRED** | Protocol verified (`POST /` JSON command arrays, 203 ms on Dec 13). Account ownership, plan tier, limits, persistence/eviction policy, and Vercel linkage remain **OPEN** (see Section 2.3). |
| **External Scheduler** | External HTTP `workflow_dispatch` caller | **OPEN — VERIFICATION REQUIRED** | Verified dispatching `daily-news.yml` at `18:01:02Z` (`12:01:02 CST`) as `vickey-kapoor`. Provider identity, auth token expiry, timezone/DST support, and retargetability to `07:30 CT` remain **OPEN** (see Section 2.3). |

### 2.3 Outstanding Infrastructure Verification (Required Before PR 2 / PR 5 Cutover)

These two open verifications do **not** block offline PR 1 implementation, but **must** be completed by the repository owner prior to PR 2 (Redis staging schema) and PR 5 (07:30 AM CT cutover):

#### A. Redis Verification Checklist (Complete Before PR 2 Merge)
1. **Provider & Ownership:** Open [vercel.com/dashboard](https://vercel.com/dashboard) → **Storage** (and/or [console.upstash.com](https://console.upstash.com)). Identify the exact Redis database matching your GitHub secret `KV_REST_API_URL` (do **not** paste tokens into chat or commits).
2. **Vercel Project Dependency:** Check whether the database is linked under the obsolete `ai-research-whatsapp-digest` Vercel project or lives as a standalone Upstash database. Confirm deleting the obsolete Vercel project will **not** delete this Redis database (or detach/migrate to standalone Upstash Free before removing Vercel).
3. **Plan & Service Limits:** Record the exact subscription tier (e.g., Upstash Free: 500,000 cmds/mo, 250 MB storage, 10 GB/mo bandwidth, 10 MB max request size) and confirm zero recurring charges.
4. **Persistence & Eviction Policy:** Check Upstash database settings for **Eviction** (`disabled` vs `allkeys-lru` — recommend `disabled` with explicit per-key TTLs so active delivery claims and prepared digests are never evicted under memory pressure) and verify durability/replication status.
5. **Confirm Capacity Fit:** Confirm steady-state projected footprint (~3.5–5 MB storage, ~8,000–12,000 cmds/mo) sits safely below 5% of your verified plan limits.

#### B. External Scheduler Verification Checklist (Complete Before PR 5 Cutover)
1. **Provider Identity & Config:** Locate the external scheduler currently issuing daily `POST /repos/vickey-kapoor/Applied-AI-Dev-Digest/actions/workflows/daily-news.yml/dispatches` calls at `12:01 America/Chicago` (e.g., cron-job.org, Cloudflare Worker, GitHub PAT cron host).
2. **Authentication Mechanism:** Inspect the credential used (Fine-grained PAT vs Classic PAT vs GitHub App), verify its **expiration date**, and confirm it has minimum-privilege `actions: write` scope on `Applied-AI-Dev-Digest`.
3. **Timezone & DST Support:** Verify whether the external scheduler natively supports `America/Chicago` IANA timezone (auto-adjusting for CDT/CST), or whether it runs on fixed UTC (if fixed UTC, schedule two slots at `12:30 UTC` and `13:30 UTC` and let `deliver.yml`'s Python `ZoneInfo("America/Chicago")` guard pass only the 07:30 AM local slot!).
4. **Retarget Readiness:** Confirm you can switch its target workflow from `daily-news.yml` (`12:01 CT`) to `deliver.yml` (`07:30 CT`) during PR 5 cutover (and revert in <2 minutes if rollback is needed).

---

## 3. Approved Target Architecture & Diagrams

### 3.1 Target-State Architecture Diagram

```mermaid
flowchart TD
    subgraph TRIGGERS["Triggers (America/Chicago DST-Safe, Zero Sleep Holds)"]
        T1["GHA Cron: Every 4h + Pre-05:00 CT Sweep"]
        T2["GHA Cron: 05:00-06:15 CT (CDT + CST slots)"]
        T25["GHA Cron: 06:30-07:15 CT (Recovery Watchdog)"]
        T3A["External Scheduler: 07:30 AM CT (workflow_dispatch)"]
        T3B["GHA Cron Backup: ~07:45 AM CT"]
    end

    subgraph S1["Stage 1: collect.yml (Python, ZERO LLMs, ~30-45s)"]
        S1A["Incremental Fetchers (Per-Source Isolation & Retries)"]
        S1B["SSRF-Guarded Extractor (url_guard + optional HTTPS Jina Proxy)"]
        S1C["Canonicalizer, Exact Dedup, Provenance Envelope"]
        S1D["Post-Persistence Checkpoint Advancement"]
        S1A --> S1B --> S1C --> S1D
    end

    subgraph S2["Stage 2: process.yml (Python + OpenAI, ZERO Telegram, ~35-65s)"]
        S2A["Freeze Immutable Candidate Snapshot (explicit cutoff_at)"]
        S2B["7-Domain Scope Gate & 7-Exclusion Filter + Conflicting-Version Dedup"]
        S2C["Fail-Closed Ranker: gpt-6.1-sol (Strict Schema, Max 1)"]
        S2D["7-Field Engineering Brief: gpt-6-luna"]
        S2E["Deterministic Grounding Verifier (grounding_passed=True required)"]
        S2A --> S2B --> S2C --> S2D --> S2E
    end

    subgraph S25["Stage 2.5: recover.yml (Python, ~10s happy path)"]
        REC["Inspect Daily Digest State & Snapshot; Targeted Retry of Failed Stage Only"]
    end

    subgraph S3["Stage 3: deliver.yml (Python, ZERO Scrape/Rank/LLM, ~15s)"]
        S3A["Verify Date=today_local, ready_for_delivery, grounding_passed=True, topic_count=1"]
        S3B["Acquire Atomic Claim: Redis SET NX (48h TTL)"]
        S3C["Telegram Single-Topic Sender (PreDelivery vs Ambiguous, Silent Quiet Days)"]
        S3D["Idempotent Archive Reconciler -> digest-state Branch"]
        S3A --> S3B --> S3C --> S3D
    end

    subgraph REDIS_PLANE["Existing Redis (Independent State Planes, Strict TTLs)"]
        R_COL["Collection Plane: source:checkpoint:* | collection:run:* | stage:candidates:{date}"]
        R_DIG["Daily Digest Plane: snapshot:{date} | digest:state:{date} | stage:prepared:{date} | digest:claim:{date} | archive:reconcile:{date}"]
    end

    subgraph GIT_ARCHIVE["GitHub Repo: Dedicated digest-state Orphan Branch"]
        ARCH["digests.json | digest_history.jsonl | abstentions.jsonl | candidates_archive/YYYY-MM.jsonl | delivery_audit.jsonl"]
    end

    T1 --> S1
    T2 --> S2
    T25 --> S25
    T3A --> S3
    T3B --> S3

    S1D <-->|"Writes ONLY Collection Plane"| R_COL
    S2A <-->|"Reads Collection Plane"| R_COL
    S2A <-->|"Reads sent IDs from digest-state"| ARCH
    S2E -->|"Writes ONLY Daily Digest Plane"| R_DIG
    S2C & S2D <--> OAI["OpenAI API (gpt-6.1-sol, gpt-6-luna)"]
    REC <-->|"Reads both planes; never overwrites ready/delivered/ambiguous"| R_COL
    REC <--> R_DIG
    S3A & S3B <-->|"Reads/Locks Daily Digest Plane"| R_DIG
    S3C --> TGAPI["Telegram Bot API (0 or 1 Topic, Zero Extra Headlines)"]
    S3D -->|"Commits ONLY to digest-state (zero main commits)"| ARCH
```

### 3.2 End-to-End Data Flow Diagram

```mermaid
flowchart LR
    SRC["Approved Sources (Lab Blogs, Changelogs, GitHub Releases, HF Papers, HN Discovery)"]
    -->|"Per-Source Fetch + SSRF Guard + Optional HTTPS Jina Fallback"| ENV["Immutable Candidate Envelope (raw_content + provenance + canonical_url)"]
    -->|"Atomic HSET then Advance source:checkpoint:*"| COL["Redis Collection Plane (stage:candidates:{date}, 7d TTL)"]
    -->|"Stage 2 Freeze at cutoff_at"| SNAP["Redis Immutable Snapshot (snapshot:{date}, 7d TTL)"]
    -->|"Exclude sent IDs from digest-state + 7 Focus Areas / 7 Exclusions + Event Dedup"| RANK["OpenAI Ranker (gpt-6.1-sol, Fail-Closed, Max 1)"]
    -->|"Top-1 Candidate (or Intentional Abstain)"| BRIEF["OpenAI 7-Field Technical Brief (gpt-6-luna)"]
    -->|"Deterministic Grounding Verifier (URLs, Commands+Extras+Chains, Quant, Metric+Direction)"| PREP["Redis Prepared Digest (stage:prepared:{date}, grounding_passed=True)"]
    -->|"07:30 AM CT Claimed Read (Zero Scrape/Rank/LLM)"| TG["Telegram Bot API (1 Topic, Zero Headlines) OR Complete Silence"]
    -->|"Idempotent Reconcile"| STATE["GitHub digest-state Branch (digests.json, digest_history.jsonl, abstentions.jsonl, monthly candidate metadata)"]
```

### 3.3 Daily Workflow Sequence Diagram (`America/Chicago`)

```mermaid
sequenceDiagram
    autonumber
    participant Sched as Triggers (GHA / External)
    participant S1 as Stage 1 (collect.yml)
    participant RCol as Redis (Collection Plane)
    participant RDig as Redis (Daily Digest Plane)
    participant S2 as Stage 2 (process.yml)
    participant OAI as OpenAI API
    participant Rec as Recovery (recover.yml)
    participant S3 as Stage 3 (deliver.yml)
    participant TG as Telegram Bot API
    participant DS as GitHub (digest-state branch)

    loop Every 4h + Pre-05:00 CT Sweep (6x/day, never touches Daily Digest Plane)
        Sched->>S1: Trigger incremental collection run
        S1->>RCol: Record collection:run:{run_id}=collecting & read source:checkpoint:*
        S1->>S1: Fetch sources independently, extract text, dedup exact identities
        S1->>RCol: Persist candidates (HSET stage:candidates:{date})
        S1->>RCol: Advance source:checkpoint:* ONLY AFTER persistence succeeds
        S1->>RCol: Mark collection:run:{run_id}=collection_completed
    end

    Note over Sched,S2: Window: 05:00-06:30 AM America/Chicago
    Sched->>S2: Trigger intelligence processing
    S2->>RDig: Check digest:state:{date} (exit if ready/delivered/skipped/ambiguous)
    S2->>RCol: Read 72h candidates up to explicit cutoff_at
    S2->>RDig: Freeze immutable snapshot:{date} & set digest:state:{date}=processing
    S2->>DS: Read sent_top_paper_ids from digest-state branch
    S2->>S2: Enforce 7 focus areas & 7 exclusions + conflicting-version event dedup
    S2->>OAI: Rank eligible candidates (gpt-6.1-sol, strict JSON schema, fail-closed)
    OAI-->>S2: Ranked list or explicit abstention
    alt Qualifying Candidate Selected
        S2->>OAI: Generate 7-field technical brief (gpt-6-luna)
        OAI-->>S2: Structured brief JSON
        S2->>RDig: Set digest:state:{date}=validating
        S2->>S2: Run deterministic grounding verifier
        alt grounding_passed == True
            S2->>RDig: Store stage:prepared:{date} & set digest:state:{date}=ready_for_delivery
        else Grounding Rejected (retry rank #2 up to max 2 attempts, else abstain)
            S2->>RDig: Record rejection audit & set digest:state:{date}=skipped
        end
    else Intentional Abstention (0 qualifying candidates)
        S2->>RDig: Record abstention reason & set digest:state:{date}=skipped
    else Operational Error (OpenAI 5xx / timeout / malformed)
        S2->>RDig: Set digest:state:{date}=failed (eligible for Recovery retry)
    end

    Note over Sched,Rec: Window: 06:30-07:30 AM America/Chicago
    Sched->>Rec: Trigger recovery & validation check
    Rec->>RDig: Inspect digest:state:{date} & validate stage:prepared:{date}
    alt digest:state is failed or missing snapshot
        Rec->>S2: Retry Stage 2 using intact collection pool (never invalidates completed Stage 1)
    else digest:state is ready_for_delivery, skipped, delivered, or ambiguous_delivery
        Rec->>Rec: Verify invariants & exit (~10s, zero LLM calls)
    end

    Note over Sched,S3: Target: 07:30 AM America/Chicago (External Dispatch + GHA Backup)
    Sched->>S3: Trigger morning delivery (ZERO scraping, ZERO ranking, ZERO LLMs)
    S3->>RDig: Verify date=today_local, digest:state=ready_for_delivery, grounding_passed=True
    S3->>RDig: Acquire atomic claim SET digest:claim:{date} NX EX 172800
    alt Claim Won & Valid Prepared Digest
        S3->>TG: POST single-topic Markdown brief (zero extra headlines)
        alt HTTP 200 ok=true
            S3->>RDig: Lock claim=delivered & set digest:state:{date}=delivered
            S3->>DS: Idempotent commit to digest-state branch & mark archive:reconcile=reconciled
        else PreDeliveryError (ConnectTimeout / DNS / HTTP 4xx / ok=false)
            S3->>RDig: Release claim & set digest:state:{date}=failed (backup tick retries)
        else AmbiguousDeliveryError (Reset / ReadTimeout / 5xx / Malformed JSON)
            S3->>RDig: Lock claim=ambiguous_delivery & set digest:state:{date}=ambiguous_delivery (NO auto-retry)
        end
    else digest:state is skipped (Intentional Abstention)
        Note over S3,TG: Complete Telegram silence (zero message sent)
        S3->>DS: Record abstention & candidate metadata on digest-state branch
    else digest:state is delivered with pending archive reconciliation
        S3->>DS: Reconcile archive on digest-state WITHOUT re-sending Telegram
    end
```

### 3.4 Independent Pipeline State Machines (Refinement 3A)

Collection runs and daily digest lifecycles are **strictly separated** into independent Redis keyspaces so an incremental collection run at 09:00 AM or 01:00 PM can **never** overwrite, reset, or invalidate a digest that is already `ready_for_delivery`, `delivered`, `skipped`, or `ambiguous_delivery`.

#### 3.4.1 Collection Run State Machine (`collection:run:{run_id}` + `source:checkpoint:{source_id}`)

```mermaid
stateDiagram-v2
    [*] --> collection_pending : 4h sweep scheduled
    collection_pending --> collecting : Runner starts sweep
    collecting --> collection_completed : >=1 source persisted & checkpoints advanced post-persist
    collecting --> failed : All sources failed or Redis persistence error (checkpoints NOT advanced)
    collection_completed --> [*] : Candidates available for next snapshot cutoff
    failed --> [*] : Next 4h sweep retries from previous unadvanced checkpoints
```

#### 3.4.2 Daily Digest & Archive State Machine (`digest:state:{YYYY-MM-DD}` + `archive:reconcile:{YYYY-MM-DD}`)

```mermaid
stateDiagram-v2
    [*] --> processing : Stage 2 freezes immutable snapshot at cutoff_at
    processing --> validating : Top-1 selected & 7-field brief generated
    processing --> skipped : Intentional abstention (0 qualifying candidates)
    processing --> failed : Operational error (OpenAI outage / invalid schema)

    validating --> ready_for_delivery : grounding_passed=True & schema valid
    validating --> processing : Grounding failed (bounded fallback to rank #2, max 2 attempts)
    validating --> skipped : All attempted candidates failed deterministic grounding
    validating --> failed : Unexpected validator error

    failed --> processing : Recovery watchdog (06:30-07:30 CT) retries Stage 2

    ready_for_delivery --> delivered : Atomic claim won + Telegram HTTP 200 ok=true
    ready_for_delivery --> failed : PreDeliveryError (claim released for backup tick)
    ready_for_delivery --> ambiguous_delivery : AmbiguousDeliveryError (claim LOCKED, zero auto-retry)

    delivered --> [*] : Archive reconciled on digest-state (retried idempotently if push failed)
    skipped --> [*] : Silent abstention recorded on digest-state (zero Telegram message)
    ambiguous_delivery --> [*] : Quarantined for manual operator inspection
```

### 3.5 Component Specification Matrix (All 13 Required Attributes)

| Component | Executes On | Infra Provider | Trigger | Inputs | Processing | Outputs | Persistence | Downstream Consumer | External Dependencies | Failure & Retry Handling | Est. Duration | Est. Cost |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| **Stage 1: Collector & Indexer** (`collect.yml`) | `ubuntu-latest` (Python 3.11) | GitHub Actions | GHA `schedule` (every 4h + 04:30 CT sweep) & `workflow_dispatch` | Approved source registry, Redis `source:checkpoint:*` | Per-source fetch (RSS, changelogs, GitHub releases, HF Papers, HN discovery), SSRF-checked extraction (`url_guard`), optional HTTPS Jina fallback on CF challenge, URL/UTC normalization, exact dedup, provenance envelope. **Zero LLMs.** | Candidate envelopes + collection run status + post-persistence checkpoints | Redis Collection Plane (`stage:candidates:{date}` 7d TTL, `source:checkpoint:*` 30d TTL, `collection:run:*` 7d TTL) | Stage 2 (`process.yml`), Recovery (`recover.yml`) | Source feeds/APIs, GitHub API (`GITHUB_TOKEN`), optional `r.jina.ai` | Per-source isolation; exponential backoff x2; checkpoints advance **only after** Redis `HSET` succeeds; overlapping 72h window absorbs transient outages | 25–45s / sweep (~3–4 min/day) | \$0.00 |
| **Stage 2: Intelligence & Grounding** (`process.yml`) | `ubuntu-latest` (Python 3.11) | GitHub Actions + OpenAI API | GHA `schedule` (CDT+CST slots for 05:00 & 05:45 CT) & `workflow_dispatch` | Redis 72h candidates (up to `cutoff_at`), `digest-state` sent IDs | Freezes immutable `snapshot:{date}`, enforces 7 focus areas & 7 exclusions, conflicting-version event dedup, `gpt-6.1-sol` fail-closed strict ranker (max 1), `gpt-6-luna` 7-field brief, deterministic grounding verifier | Validated prepared single-topic digest + grounding audit + candidate rejection metadata | Redis Daily Digest Plane (`snapshot:{date}`, `stage:prepared:{date}`, `digest:state:{date}`) | Recovery (`recover.yml`), Stage 3 (`deliver.yml`) | OpenAI API (`OPENAI_API_KEY`), Redis, GitHub (`digest-state` read) | Distinguishes intentional `skipped` from operational `failed`; bounded rank-#2 grounding fallback (max 2); Recovery retries `failed` without re-scraping Stage 1 | 30–65s / day | **~\$0.55–\$1.15/mo** |
| **Stage 2.5: Recovery & Validation** (`recover.yml`) | `ubuntu-latest` (Python 3.11) | GitHub Actions | GHA `schedule` (CDT+CST slots for 06:30 & 07:05 CT) & `workflow_dispatch` | Redis Collection & Daily Digest Planes | Verifies `digest:state:{date}`, date match, `grounding_passed=True`, 7 required fields; if `failed` or missing snapshot, triggers targeted Stage 1/2 recovery. Never modifies `ready_for_delivery`, `delivered`, `skipped`, or `ambiguous_delivery`. | Validation OK or recovered Stage 2 digest | Redis Daily Digest Plane | Stage 3 (`deliver.yml`) | Redis (OpenAI only on rare recovery) | Idempotent; capped at 1 recovery attempt/stage/day; exits in ~10s on happy path | 8–12s (happy path); 45–65s (recovery) | \$0.00 (+\$0.015 on rare retry) |
| **Stage 3: Morning Delivery** (`deliver.yml`) | `ubuntu-latest` (Python 3.11) | GitHub Actions | External scheduler `workflow_dispatch` @ 07:30 CT + GHA backup cron ~07:45 CT | Redis `digest:state:{date}`, `stage:prepared:{date}`, `digest-state` branch | Checks `date == today_local`, `ready_for_delivery`, `grounding_passed == True`, `topic_count == 1`; acquires `SET NX` claim; sends single-topic Telegram (zero extra headlines) OR stays completely silent on `skipped`; reconciles archive to `digest-state`. **Zero scrape/rank/LLM.** | 0 or 1 Telegram message + idempotent `digest-state` commit | Redis (`digest:claim:{date}`, `digest:state:{date}`, `archive:reconcile:{date}`) + GitHub `digest-state` branch | User (Telegram) + historical analytics / evals | Telegram Bot API, Redis, GitHub Git push (`digest-state`) | Retries ONLY proven `PreDeliveryError` (pre-connect); locks `ambiguous_delivery` (zero retry/release) on reset/read-timeout/5xx/malformed JSON; reconciles failed Git push without re-sending Telegram | 12–20s / day | \$0.00 |
| **Operational Store** | Existing Redis REST API | Upstash Redis *(account details OPEN)* | HTTPS REST from Stages 1–3 | JSON Redis command arrays (`SET NX`, `HSET`, `GET`, `EXPIRE`) | Atomic claims, independent Collection & Daily Digest state planes, per-source checkpoints, immutable snapshots, prepared digests | Key/value reads & atomic lock outcomes | Managed Redis with explicit TTLs (7d–30d) | Stages 1, 2, 2.5, 3 | Redis provider availability | Retry x2 on transient `URLError`/`OSError` for idempotent ops; fail-closed on claim verification/release errors | <250 ms / call | \$0.00 *(verify tier)* |
| **Historical Archive** | Dedicated `digest-state` Orphan Branch | GitHub | Stage 3 daily commit (1x/day max) | Delivered digest, abstention log, candidate metadata/rejections, provenance, reconciliation audit | Idempotent upsert/append to `digests.json`, `digest_history.jsonl`, `abstentions.jsonl`, `candidates_archive/YYYY-MM.jsonl`, `delivery_audit.jsonl`. Zero automated commits on `main`. | Versioned Git commits on `digest-state` | GitHub Git repository (`digest-state` branch) | Stage 2 (`sent_top_paper_ids` read), offline evals, LinkedIn/X prep | GitHub Git push | Rebase-retry x3; if push fails after Telegram send, `archive:reconcile:{date}=pending` triggers idempotent reconciliation on next tick without re-sending Telegram | Included in Stage 3 (~3s) | \$0.00 (~2.5–3.5 MB/yr) |
| **Offline CI & Evals** (`ci.yml`) | `ubuntu-latest` (Python 3.11) | GitHub Actions | `pull_request`, `push` to `main` | Unit/regression tests + frozen `v1` & future `v2_scope` datasets | Runs `pytest` + `evals/run_eval.py --mode deterministic` (zero network, zero secrets, zero paid API calls) | PR status checks | GitHub Actions logs | Maintainer review | None (100% offline/mocked) | Standard CI rerun | 30–60s / PR | \$0.00 |

---

## 4. Approved Storage Schema & Retention Strategy

### 4.1 Redis Keyspace (Bounded Hot Staging & Operational Control Plane)

**Collection Plane (Written ONLY by Stage 1; never mutates Daily Digest Plane):**
- `source:checkpoint:{source_id}` *(TTL: 30 days)* — `{source_id, last_success_at, last_attempt_at, last_item_published_at, etag, last_modified, consecutive_failures, items_persisted_24h}`. **Updated only after `stage:candidates` persistence succeeds.**
- `collection:run:{run_id}` *(TTL: 7 days)* — `{run_id, started_at, finished_at, status: "collection_pending"|"collecting"|"collection_completed"|"failed", sources_ok, sources_failed, new_candidates, deduped_candidates}`.
- `stage:candidates:{YYYY-MM-DD}` *(Redis Hash, TTL: 7 days)* — Field = `canonical_item_id`, Value = immutable candidate envelope `{id, canonical_url, identity, source, title, published_at, collected_at, feed_summary, source_content (capped 12 KB), content_hash, provenance: {fetch_method, used_reader_proxy, fetched_at}}`.

**Daily Digest Plane (Written ONLY by Stages 2, 2.5, 3; keyed by `America/Chicago` local ISO date):**
- `snapshot:{YYYY-MM-DD}` *(TTL: 7 days)* — Immutable frozen Stage 2 input `{date, cutoff_at, candidate_ids: [...], source_coverage: {...}}`. Articles collected after `cutoff_at` remain in `stage:candidates` for the following day's processing window without invalidating today's digest.
- `digest:state:{YYYY-MM-DD}` *(TTL: 14 days)* — `{date, status: "processing"|"validating"|"ready_for_delivery"|"delivered"|"skipped"|"failed"|"ambiguous_delivery", snapshot_cutoff_at, selected_candidate_id, grounding_passed, abstention_reason, failure_reason, updated_at, run_ids: {...}}`.
- `stage:prepared:{YYYY-MM-DD}` *(TTL: 7 days)* — `{date, candidate_id, canonical_url, source, title, focus_area, brief: {what_changed, how_it_works, architecture_mechanism, why_it_matters, limitations, practical_experiment, verified_primary_source}, grounding_report: {deterministic_checks_passed, verification_scope, violations, checked_at}, model_usage, prepared_at}`.
- `digest:claim:{YYYY-MM-DD}` *(TTL: 48 hours)* — Atomic `SET NX` lock `{status: "sending"|"delivered"|"ambiguous_delivery", at, top_paper_id, reason}`. `release_today()` refuses to release `delivered`, `ambiguous_delivery`, or unreadable claims.
- `archive:reconcile:{YYYY-MM-DD}` *(TTL: 14 days)* — `{date, status: "pending"|"reconciled"|"reconcile_failed", target_branch: "digest-state", last_attempt_at, commit_sha}`.

### 4.2 Dedicated `digest-state` Orphan Branch Schema (Durable Historical Archive)
- `digests.json` — Backward-compatible daily ledger migrated non-destructively from existing `main:data/digests.json` (preserves all 90+ historical records; Stage 2 reads `sent_top_paper_ids` from `digest-state`).
- `digest_history.jsonl` — Append-only idempotent record (keyed by `date`) of every delivered topic's 7-field technical brief, focus area, provenance, and grounding verification report.
- `abstentions.jsonl` — Append-only idempotent record of every quiet/abstained day (`date`, `abstention_reason`, candidate pool stats).
- `candidates_archive/YYYY-MM.jsonl` — Metadata-only candidate index (no 12 KB raw HTML bodies; ~2–3 MB/yr) recording `{id, date, source, title, canonical_url, focus_area_match, ranker_decision, rejection_reason, provenance}`.
- `delivery_audit.jsonl` — Append-only delivery & reconciliation ledger (`date`, `delivery_status`, `claim_status`, `reconcile_status`, `workflow_run_id`, `trigger_source`).

---

## 5. Infrastructure Capacity, Cost & Risk Summary

### 5.1 Capacity & Cost Projection *(Redis tier subject to Section 2.3 verification)*
- **GitHub Actions Compute:** **~180–240 min/month** (~6–8 min/day across 6 short Stage 1 sweeps + Stage 2 + Recovery + Stage 3; **~85% reduction** from current 1,000–3,000+ min/month burned on `sleep` holds). **\$0.00/mo** on public repo (~10–12% of 2,000 min/mo limit even if private).
- **Redis Usage:** **~3.5–5.0 MB** steady-state storage (~2% of 250 MB free tier), **~8,000–12,000 cmds/mo** (~2.4% of 500k free tier), **~150–250 MB/mo** bandwidth (~2.5% of 10 GB free tier). **\$0.00/mo** *(pending tier verification)*.
- **GitHub `digest-state` Growth:** **~2.5–3.5 MB/year** (metadata-only JSONL; zero raw bodies; zero automated commits polluting `main`). **\$0.00/mo**.
- **OpenAI API (`gpt-6.1-sol` + `gpt-6-luna`):** **~\$0.55–\$1.15/month** (anchored on verified Dec 13 baseline \$0.015/day, with conservative headroom for 15–25 candidates + bounded rank-#2 grounding fallback).
- **Total Monthly Operating Cost:** **~\$0.55 – \$1.15/month** (OpenAI API only; zero new infrastructure costs).

### 5.2 Explicit Delivery Guarantee & Verification Scope
- **Delivery Guarantee:** At-most-once duplicate suppression under normal execution, concurrent triggers, crashes, and post-send persistence/push failures, plus explicit `ambiguous_delivery` quarantine (zero auto-retry, locked claim) whenever transport outcome is indeterminate. Does **not** claim transactional exactly-once delivery across uncoordinated external APIs.
- **Verification Scope:** Deterministic artifact checks (`verification_scope = "deterministic_artifacts_only"`) verify URLs, complete commands/extras/chains, numeric/prose quantities, and metric+direction binding against source text, and do **not** establish semantic factuality or production reliability by themselves.

### 5.3 Failure-Mode Matrix

| Failure Mode | Impact | Control |
|---|---|---|
| GitHub Actions cron dropped (~85% hourly drop rate) | Delayed sweep or stage | 6x/day Stage 1 sweeps + CDT/CST redundant cron slots for Stage 2/Recovery + external `workflow_dispatch` @ 07:30 CT for Stage 3 |
| Subsequent Stage 1 sweep runs after digest prepared/delivered | Potential overwrite | Physically separate Redis planes (`stage:candidates:*` vs `digest:state:{date}` / `snapshot:{date}` / `stage:prepared:{date}`) |
| Source outage mid-day | Missing articles | Checkpoints advance only post-persistence; 72h overlapping collection window recaptures items once source recovers |
| Operational failure vs. intentional abstention | Missed retries or silent outage | Operational errors (`fetch_failed`, ranker API/malformed error, summarizer API error) record `delivery_status="failed"` and exit non-zero for retry; intentional abstentions record `delivery_status="skipped"`, stay silent on Telegram, and exit `0` |
| Ambiguous Telegram reset / read timeout / 5xx / malformed JSON | Risk of duplicate send | `AmbiguousDeliveryError` stops retries immediately and locks `digest:claim:{date}` as `ambiguous_delivery`; `release_today()` refuses to release locked or unreadable claims |
| `digest-state` Git push fails after Telegram `ok=true` | Archive out of sync | Redis claim locked as `delivered` + `archive:reconcile:{date}=pending`; subsequent run reconciles archive idempotently without re-sending Telegram |
| `r.jina.ai` unavailable or rate-limited | Loss of full body on CF-blocked blogs | Isolated per-URL; HTTPS-only + `url_guard` validated; provenance tagged `used_reader_proxy`; falls back to feed summary + direct developer changelogs |

---

## 6. Approved 5-PR Implementation Roadmap & Rollback Strategy

| PR | Scope | Approval Gate | Rollback |
|---|---|---|---|
| **PR 1** *(Authorized — Opened as [PR #84](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/pull/84))* | Port PR #83 Phase A reliability safeguards onto `origin/main` (`b2478cc`): strict fail-closed ranker, deterministic grounding verifier, conflicting-version event dedup, starvation protection, safe Telegram pre-connect vs. ambiguous transport, claim locking, operational-failure vs. abstention separation, single-topic Telegram (zero extra headlines), complete quiet-day silence, HTTPS reader proxy safeguard, frozen `v1` eval harness. | Independent review & approval of PR #84 | Single-commit `git revert` |
| **PR 2** *(Pending Approval)* | Separated Redis Collection & Daily Digest state machines (3A), immutable processing snapshots + post-persistence checkpoints (3B), and `digest-state` orphan branch archive + non-destructive historical migration (3C). *Requires Redis verification (Section 2.3A).* | Explicit approval after PR 1 merge | Revert PR; Redis TTL keys expire cleanly |
| **PR 3** *(Pending Approval)* | Enforce the 7 approved engineering focus areas & 7 exclusions; upgrade summarizer schema to the 7 required engineering brief fields; add separately versioned `evals/v2_scope_dataset.json` + `evals/v2_scope_holdout.json`. | Explicit approval after PR 2 merge | Revert PR or feature flag |
| **PR 4** *(Pending Approval)* | Decoupled workflows (`collect.yml`, `process.yml`, `recover.yml`, `deliver.yml`) running in dry-run shadow mode (`DELIVERY_DRY_RUN=true`) for 3–5 days alongside existing `daily-news.yml`. | Explicit approval after PR 3 merge | Disable workflows in Actions tab |
| **PR 5** *(Pending Approval)* | Retarget external scheduler to `deliver.yml` @ `07:30 AM America/Chicago`, enable live Stage 3 delivery, disable `daily-news.yml` schedule (retain file 14 days for instant rollback). *Requires external scheduler verification (Section 2.3B).* | Explicit approval after shadow validation | Re-enable `daily-news.yml` & repoint external scheduler (<2 min) |
