# Five-day digest shadow run

> **Discontinued.** No further shadow rehearsals are planned. Leave every shadow flag off, including `PHASE4_SHADOW_ENABLED`. The rest of this page is kept as a reference for the shadow code. Trial mornings in [CUTOVER.md](CUTOVER.md#trial-mornings) reuse only the rehearsal database and its marker.

Collect real public-source evidence into isolated shadow Redis for five consecutive America/Chicago dates. Prepare with reviewed, recorded model replies and observe delivery eligibility. Keep the daily production workflow and external dispatcher on their existing schedule.

## Before starting

- Confirm the workflows and fixtures are on `main`. Offline digest rehearsal, Shadow digest collection, Prepare digest in shadow, Recover digest in shadow, and Observe shadow digest delivery are available.
- Provision a dedicated shadow Redis instance for namespace `digest-shadow-v1`. Verify that the provider permits the needed reads, atomic NX and Lua compare-and-set operations, and TTLs. Confirm usable memory and request quotas, retention, eviction policy, persistence, backups and failover in the provider dashboard. Size headroom against observed candidate counts and retained evidence. A short isolated probe can check command and TTL behavior. Provider facts it cannot confirm remain open.
- Restrict both GitHub environments to `main`. Use only the dedicated shadow endpoint and scoped tokens. Keep Telegram credentials, production Redis credentials, and paid model credentials out of both environments.

| GitHub environment | Environment secrets | Used by |
| --- | --- | --- |
| `digest-shadow` | `SHADOW_KV_REST_API_URL`, `SHADOW_KV_REST_API_TOKEN` | Collection, preparation, recovery and the readiness probe |
| Both shadow environments | `SHADOW_REDIS_EXPECTED_IDENTITY` | Readiness probe and all Phase 4 stages |
| `digest-shadow-readonly` | `SHADOW_KV_REST_API_URL`, `SHADOW_KV_REST_READ_ONLY_TOKEN` | Delivery observation, using read-only GET requests to the same shadow Redis |

Keep `SHADOW_COLLECTION_ENABLED`, `SHADOW_PREPARATION_ENABLED`, `SHADOW_RECOVERY_ENABLED`, `SHADOW_DELIVERY_OBSERVATION_ENABLED`, and `SHADOW_REDIS_PROBE_ENABLED` unset or `false` during setup. Run **Offline digest rehearsal** on `main` and review its fixture JSON.

### Verify shadow Redis

Once **Check shadow Redis readiness** is on `main`, provision the marker key `digest-shadow-v1:readiness:identity` as a string on the confirmed dedicated instance. Store its matching value in the `SHADOW_REDIS_EXPECTED_IDENTITY` environment secret. Set only the repository variable `SHADOW_REDIS_PROBE_ENABLED` to `true`, dispatch the workflow on `main`, and supply the approved minimum headroom as `required_free_bytes`.

The probe reads the marker before any write. Its allowlisted HTTPS transport checks NX and compare-and-set on one random key under `digest-shadow-v1:readiness:probe:`, reads back the value and 30-second TTL, and attempts ownership-checked cleanup. The other reads are limited to `INFO memory` and `INFO persistence`. Review the redacted `shadow-redis-readiness` artifact for identity, NX/CAS, TTL, cleanup, eviction, headroom and persistence observations. Investigate unsafe checks, and verify unreported provider requirements in the provider dashboard before proceeding. Set `SHADOW_REDIS_PROBE_ENABLED` back to `false` after the check.

After isolation, evidence inputs, and the five-day window are confirmed, set only the flags needed for the current shadow stage to `true`.

## Daily procedure

1. **Collect.** Enable **Shadow digest collection** for the run window. It uses Chicago slots at 00:00, 04:00, 08:00, 12:00, 16:00 and 20:00. Check the `shadow-collection` artifacts for nominal slot, per-source status and counts. The unused UTC trigger can report `not_expected_slot`. Investigate missing slots, partial coverage or stale runs before declaring a day healthy.
2. **Freeze and prepare.** Agree and record one explicit Chicago preparation cutoff per date before collection. Use an ISO 8601 timestamp with Chicago's offset for that instant. The proposed 05:00 Central cutoff would be `2026-12-15T05:00:00-06:00` in standard time. Daylight time normally uses `-05:00`. Dispatch **Prepare digest in shadow** at or after the cutoff with `cutoff`, `fixtures` and `history`. The workflow looks back 72 hours across the expected slots and freezes what was confirmed by the cutoff. Keep the same cutoff on retries.
3. **Recover only when indicated.** Dispatch **Recover digest in shadow** with `prepare_cutoff`, `recovery_start`, `delivery_cutoff`, `fixtures`, `history`, and `history_sha256`. Supply the day's recorded Chicago window and the verified recovery history. An 08:00 Central delivery cutoff is the hard stop for the target morning window. Inspect the `shadow-recovery` report for the chosen action and attempt result. Collection retries must happen before the preparation cutoff to contribute to that day's snapshot. Let the workflow enforce its lease and retry budget. Resolve unreadable history, unresolved intent or archive work before further recovery.
4. **Observe at 07:30 Central.** Dispatch **Observe shadow digest delivery** on `main` with that date's 07:30 timestamp including its offset as `expected_at`. Save the `shadow-delivery-observation` artifact with the expected and actual time, eligibility and refusal reason. A late eligible observation is late evidence. Confirm readiness at the target from the actual preparation evidence. Observation reads shadow state and has no send step.

Use reviewed fixture filename stems for the preparation and recovery inputs. Response fixtures belong under `tests/fixtures/shadow-preparation/responses/` and must cover exact collected revision IDs, including recorded rejects. Use a verified, committed preparation history under `tests/fixtures/shadow-preparation/history/`. Recovery additionally needs its own verified history under `tests/fixtures/shadow-recovery/history/` and the verified SHA-256 of that file. Use an explicit empty history only after checking the isolated history. The rehearsal checkpoint fixture covers its single demo revision. Inspect [the fixture format](../tests/fixtures/shadow-preparation/README.md) before preparing real collected inputs.

## Evidence and stop conditions

Save the GitHub run links and redacted artifacts for all five dates. Record coverage, the cutoff, frozen snapshot ID, preparation status and time, retry outcomes, mock call counts, and actual observation time. Count verified ready days separately from justified quiet days and late, failed or missed days. Compare each prepared brief with its primary evidence through authorized read-only shadow access. Report the verification outcome in the shared evidence. Exercise rare failure paths with fixtures.

Treat missing or inconsistent inputs, unresolved delivery evidence, missing storage or quota proof, or suspected cross-environment access as issues to investigate before continuing. A refused observation can be expected on a verified quiet day. Confirm the preparation and refusal reason together. Use the reviewed fixture replies throughout the run with zero paid model calls. Leave all production sends with the existing dispatcher.

To halt the shadow run, unset or set all five flags to `false` and cancel in-progress shadow jobs. Preserve the reports and reconcile outstanding shadow state. Submit the five-day evidence for separate go-live approval before changing any production setting. At cutover, the operator must verify scheduler ownership and dispatch authorization, reconcile the day's history, and disable the old sender before enabling a new path. Keep exactly one production sender enabled.

## Phase 4 scheduled rehearsal

The procedure below covers local operator mode. The [cloud operator](CLOUD_OPERATOR.md) and verification modes are pinned to December 19–23, 2026 in [the schedule](../src/phase4_schedule.py). That window has ended. Changing `PHASE4_START_DATE` alone cannot schedule another cloud rehearsal.

Use this procedure separately from the manual V1 procedure above. Keep the legacy shadow flags off. Leave daily-news.yml unchanged. The four workflows require main, DELIVERY_DRY_RUN=true and PHASE4_SHADOW_ENABLED=true. Do not enable until the readiness probe, isolation and input review are complete. Set SHADOW_REDIS_EXPECTED_IDENTITY in both environments. Only digest-shadow-readonly receives the read-only token and it receives no writer token.

1. Choose PHASE4_START_DATE (YYYY-MM-DD in Chicago). The next four dates are included. Outside the window the runner exits before Redis access. Turn PHASE4_SHADOW_ENABLED off after the fifth date or immediately on any isolation concern. Cancel outstanding jobs when stopping. Retain reports and restart with a fresh window if a date is missing.
2. Collect from the curated blog adapters every four hours plus 04:30. Use the phase4-collect artifacts to identify exact revisions and the isolated store to inspect primary evidence. Dispatch collect before 05:00 to retry unfinished sweep sources. Post-cutoff observations cannot repair today's coverage.
3. Before 05:00 supply reviewed, nonsecret GitHub variables. PHASE4_HISTORY is the same single-day JSON object as recovery history above (namespace, day, delivery and delivered_identities). Confirm prior sent identities from the reviewed archive or isolated history. Never assume an empty history. PHASE4_RESPONSES is a JSON object keyed by revision SHA-256. Each value contains assessment (one V2 assessment row, index assigned by the runner) and draft (six V2 model fields without the trusted source URL). See tests/test_phase4.py for a working example. Include every eligible revision from the 72-hour pool. Set PHASE4_HISTORY_SHA256 and PHASE4_RESPONSES_SHA256 to lowercase SHA-256 over each exact UTF-8 variable value. Keep inputs fixed through observation. Missing replies are operational failures. If inputs exceed GitHub variable limits, stop the window. Never truncate history or evidence.
4. Process at 05:00 and 05:45 against the same 05:00 cutoff. Recover at 06:30 and 07:05 with one leased preparation retry per date. Ready and quiet outcomes are validated without replacement. No post-cutoff collection or model API is used during recovery.
5. Observe at 07:30 and 07:45 via scheduled dry runs. Dispatch is also available within a stage window. Both observations are GET-only. Compare actual observation time, snapshot ID and eligible payload hash between slots. Inactive seasonal triggers do not count. Investigate late, missing, held, failed or inconsistent results. Record each date against the acceptance checklist above. No claim, send or archive write is authorized.

Run `python -m pytest tests/test_phase4.py` for the synthetic five-date rehearsal. This does not establish scheduler reliability, live model quality, non-blog source coverage or five real days of operating evidence. External scheduling and production cutover remain separate decisions.

### Optional source coverage

The scheduled rehearsal uses curated blogs. The [expanded registry guide](EXPANDED_SOURCES.md) describes a separate opt-in rehearsal with changelogs, Hugging Face Daily Papers and GitHub releases. On revisions containing that registry, replay the fixtures offline with `python -m pytest tests/test_expanded_registry.py tests/test_release_pagination.py`.

Start a fresh rehearsal when changing the source set. Pass the same adapters to collection, review and preparation, including retries. Keep the shadow store isolated. A partial release scan leaves the source incomplete even if it found recent releases.

### Troubleshoot an unavailable stage

When the Phase 4 CLI catches an exception, it exits with code 1 and prints `{"status":"unavailable"}`. Revisions with [redacted diagnostics](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/pull/138), including current main, may add an `error` field. Record the stage, slot, revision and code. Keep raw inputs, tokens and exception text out of reports.

| Example code | What to check |
|---|---|
| `reviewed_input_hash_mismatch` | Compare the exact UTF-8 input with the reviewed version, including whitespace and line endings. |
| `reviewed_history_scope_mismatch` | Verify the shadow namespace and history date for the slot. Preserve the reviewed delivery history. |
| `shadow_environment_invalid` or `shadow_store_identity_mismatch` | Stop and recheck the isolated endpoint, stage credentials and expected identity before retrying. |
| `collection_manifest_missing` or `snapshot_missing` | Inspect the preceding stage for the same date and cutoff. Keep post-cutoff data out of the frozen pool. |
| `stale_retry_slot` | Check the original slot and the dispatch time. Do not move the retry into another slot. |
| No `error` field | Use the stage report and workflow metadata. An absent code does not identify the cause. |
