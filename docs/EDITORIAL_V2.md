# Editorial intelligence V2

The opt-in preparation entry point is `src.editorial_v2.run_editorial_preparation`. It uses the existing scheduled collection manifests, frozen snapshot and fenced preparation lease. No production jobs are enabled by this change. Keep the current daily sender on its existing path until cutover.

## Preparation

Supply a namespace, timezone-aware cutoff, collection slots, expected source names, clock, authenticated client and a history reader for that namespace. The reader must return a concrete collection of delivered canonical event IDs, including legacy paper matches as described in [the archive runbook](DIGEST_ARCHIVE.md). A missing history or a policy mismatch stops preparation. Bind the reader to the correct archive for the environment.

Copies of one event at different URLs are also grouped, conservatively, by `src/event_match.py`. Two sources match only when they carry the same paper ID, identical text of at least 40 words, or, on different hosts, a title at least 90% alike with the same numbers and mostly the same words in the text below it. Only the first real line counts as a title, never an opening paragraph. Any difference in versions, pricing, incident, deprecation, benchmark or update wording in the opening lines blocks the match. Entries on one page never match by headline. The publisher is preferred over Hugging Face, Together AI and NVIDIA, which also carry other organizations' work. `editorial.event_matches` records each merge. Coverage under a different headline is not detected. Once a delivered revision has left the 72-hour pool, its copies are found only if the archived delivery carries a fingerprint and the history reader also returns `DigestArchive.read_delivered_copies`.

The collector owns event identities. Use distinct identities for conflicting versions of a release. Within one identity, the selector prefers complete evidence, then longer evidence and finally stable revision order. Prior deliveries and alternate copies are removed before model assessment.

The assessment model must return a complete, indexed decision for each remaining revision. It chooses one of the seven engineering domains or null. A positive evidence score requires a verbatim passage from that candidate's excerpt. Each exclusion vetoes selection even when the model also assigns a high score.

| Exclusion | Editorial rule |
|---|---|
| generic-model | Keep a launch that developers can use right away, through an API or as open weights. Reject any other launch without a concrete, evidenced engineering capability, technique or experiment. |
| market-business | Reject market trends, financing, valuations, acquisitions and partnership news. |
| consumer | Reject consumer-only features. |
| marketing | Reject promotion without a technical contribution. |
| beginner-tutorial | Reject superficial introductory material. |
| routine-bump | Reject version changes without a capability or performance change. |
| unsupported-benchmark | Reject claims without supporting methods or evidence. |

The domain, substantive change, primary evidence and practical experiment are all required. Rank by experiment strength (see [held launches](#held-launches)), evidence, project fit, recency and stable revision ID. Only a grounding rejection permits a second candidate. A malformed response, refusal or service error fails the run for recovery. A healthy pool without a verified candidate produces a silent skip. An incomplete pool cannot justify abstention.

## Held launches

An eligible model launch that developers can use now, but that lost to another story, waits for up to five days. Each finished preparation lists such launches, at most three, and its own choice under `editorial.launches`. A later morning adds them to its frozen snapshot after they leave the 72-hour window, assesses them first within the same limit of 25, and ranks each as if its experiment score were 2. A story with a strong experiment and better evidence still goes ahead.

A launch is dropped when it is no longer eligible, when its brief fails the fact check, or when it was delivered. It is also dropped when a story about the same model was chosen on another page, or sent by the noon digest. An unreadable earlier record holds nothing and never stops preparation. See `src/waiting_launches.py`.

## Assessment limit

A 72-hour window over all 19 sources can hold more than 100 candidates. `ASSESSMENT_LIMIT` in `src/editorial_v2.py` caps the paid assessments per attempt at 25, after delivered events and duplicates are removed. A smaller pool is assessed in full. Raising the limit raises daily model spending and needs owner approval.

`src/editorial_shortlist.py` decides who is assessed when the pool is larger. It is free and deterministic:

1. Each approved publisher takes a turn, so a long paper listing cannot displace changelogs or engineering blogs. Pages found through a discussion site share a single turn, whatever their host.
2. Within a turn, candidates with more engineering signals in their first 1,800 characters go first. The signals are the word patterns in `SIGNALS`, one per domain plus artifact, measurement and comparison.
3. Recency and then the revision break ties. Entries under 12 words wait until all usable evidence has had a turn.

The shortlist is not a judgment. It never selects an item and an omitted item is never sent. Each omission appears as `not-assessed` in `decisions`, and `editorial.shortlist` records the limit, the pool size and every omitted revision with its source, position and signals. A quiet day therefore shows how much of the pool was not read. Review those omissions when sampling quiet days for missed items.

Candidates are assessed in batches of 15 so a complete reply fits the output ceiling. A truncated, refused or malformed batch fails the whole preparation. Partial assessments are discarded.

A story whose supporting quote is not in its source, or whose evidence scores contradict each other, is dropped alone with the reason `unverified-assessment`. The other stories continue without another model call. Because nobody judged the dropped story, a day without any other verified brief counts as failed, not quiet, and the recovery can try again.

The drafting prompt asks for 180 to 250 words. `MAX_BRIEF_WORDS` in `src/prepared_brief.py` refuses any message over 300 words, counting labels and the link. A draft of up to 600 words that breaks this limit goes back to the model once, with its word count and a request for at most 200 words. The rewrite must pass the same fact and length checks. If it is still too long, or the first draft was over 600 words, preparation fails and can be retried, and the log shows the word count. Verified text is never truncated. `editorial.word_count` reports the length of each accepted brief.

The same atomic write that stores the verified Telegram payload also records the decisions by revision, selected event, focus area, artifact check and structured brief under `editorial`. The model provides six narrative fields. Trusted code attaches the seventh field from the collected source. Use `BRIEF_NAMES` in `src/editorial_scope.py` to map the archive and renderer's short keys to the V2 schema. Never reconstruct the delivery payload from a later generation. No raw evidence or model quotes are included in the decision log.

## Spending cap

`src/model_budget.py` meters every request when the caller passes `require_budget=True`. Production callers must pass it, and a test fails if one does not. Without it, requests are still metered for a real client or when `OPENAI_API_KEY` is set. Only a recorded stand-in with no key runs unmetered. Set `DIGEST_DAILY_MODEL_BUDGET_USD` and `DIGEST_MONTHLY_MODEL_BUDGET_USD` in dollars. The owner approved these production values with the 25-candidate limit:

```
DIGEST_DAILY_MODEL_BUDGET_USD=0.70
DIGEST_MONTHLY_MODEL_BUDGET_USD=7.00
```

The code has no default amounts. Days and months follow Chicago time. While either is unset, zero or malformed, no paid request is sent and preparation fails with `budget_refused`.

Before each request the meter reserves its worst possible cost: the prompt's size in bytes as tokens plus the full reply ceiling, at the prices in `PRICES`. A request that could pass either cap is refused before it is sent. The reported usage then replaces the reservation. One Redis record, `model-budget:YYYY-MM`, holds a whole month, so one atomic write reserves against both caps. All namespaces share it.

Uncertain requests keep their full reservation: a crash, a timeout, a missing usage block, a failed settlement, or a rejection other than a refused argument. A request counts in the day and month in which it was sent. If midnight passes while a reservation is being written, both days count it. Retries share the caps, and the SDK's own retries are off. A model without a listed price is refused, so update `PRICES` when changing models.

The daily cap must leave room for reservations, which are much larger than normal spending. The first full assessment batch alone reserves about $0.23. The approved amounts cover a full day at the limit with both drafts, and one full retry after any single timeout. Two timeouts on one day can stop the retry, and so can the monthly cap if replies stay far longer than expected all month. The prepared, skipped or failed record stores `usage`: requests, tokens and cost by stage and model for the whole day, plus the month's total.

This meter covers `run_editorial_preparation` only. The current daily sender is not changed.

## Offline verification

Run from the project root.

```shell
python -m evals.run_eval --mode deterministic
python -m pytest -q tests/test_editorial_v2.py
```

Both V2 files are synthetic fixtures. Each split includes all seven domains, every exclusion, borderline model and SDK examples, and independent expected ranking and eligibility labels. Cases deliberately include high scores paired with explicit exclusions. The runner reverses recorded replies and verifies candidate binding, eligibility, exclusions, coverage, ranking and split separation. A mismatch fails the deterministic command. The test suite also exercises delivery history, fallback, malformed replies and the trusted citation.

The replay measures policy behavior given recorded judgments. It cannot establish live classification accuracy, semantic truth, model availability or actual API cost. No paid evaluation is part of these checks. Keep the original regression, holdout and adversarial datasets intact. Use a new version for future changes to frozen labels.
