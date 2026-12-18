# Editorial intelligence V2

The opt-in preparation entry point is `src.editorial_v2.run_editorial_preparation`. It uses the existing scheduled collection manifests, frozen snapshot and fenced preparation lease. No production jobs are enabled by this change. Keep the current daily sender on its existing path until cutover.

## Preparation

Supply a namespace, timezone-aware cutoff, collection slots, expected source names, clock, authenticated client and a history reader for that namespace. The reader must return a concrete collection of delivered canonical event IDs, including legacy paper matches as described in [the archive runbook](DIGEST_ARCHIVE.md). A missing history or a policy mismatch stops preparation. Bind the reader to the correct archive for the environment.

The collector owns event identities. Use distinct identities for conflicting versions of a release. Within one identity, the selector prefers complete evidence, then longer evidence and finally stable revision order. Prior deliveries and alternate copies are removed before model assessment.

The assessment model must return a complete, indexed decision for each remaining revision. It chooses one of the seven engineering domains or null. A positive evidence score requires a verbatim passage from that candidate's excerpt. Each exclusion vetoes selection even when the model also assigns a high score.

| Exclusion | Editorial rule |
|---|---|
| generic-model | Reject a launch without a concrete, evidenced engineering capability, technique or experiment. |
| market-business | Reject market trends, financing, valuations, acquisitions and partnership news. |
| consumer | Reject consumer-only features. |
| marketing | Reject promotion without a technical contribution. |
| beginner-tutorial | Reject superficial introductory material. |
| routine-bump | Reject version changes without a capability or performance change. |
| unsupported-benchmark | Reject claims without supporting methods or evidence. |

The domain, substantive change, primary evidence and practical experiment are all required. Rank by experiment strength, evidence, project fit, recency and stable revision ID. Only a grounding rejection permits a second candidate. A malformed response, refusal or service error fails the run for recovery. A healthy pool without a verified candidate produces a silent skip. An incomplete pool cannot justify abstention.

The same atomic write that stores the verified Telegram payload also records the decisions by revision, selected event, focus area, artifact check and structured brief under `editorial`. The model provides six narrative fields. Trusted code attaches the seventh field from the collected source. Use `BRIEF_NAMES` in `src/editorial_scope.py` to map the archive and renderer's short keys to the V2 schema. Never reconstruct the delivery payload from a later generation. No raw evidence or model quotes are included in the decision log.

## Offline verification

Run from the project root.

```shell
python -m evals.run_eval --mode deterministic
python -m pytest -q tests/test_editorial_v2.py
```

Both V2 files are synthetic fixtures. Each split includes all seven domains, every exclusion, borderline model and SDK examples, and independent expected ranking and eligibility labels. Cases deliberately include high scores paired with explicit exclusions. The runner reverses recorded replies and verifies candidate binding, eligibility, exclusions, coverage, ranking and split separation. A mismatch fails the deterministic command. The test suite also exercises delivery history, fallback, malformed replies and the trusted citation.

The replay measures policy behavior given recorded judgments. It cannot establish live classification accuracy, semantic truth, model availability or actual API cost. No paid evaluation is part of these checks. Keep the original regression, holdout and adversarial datasets intact. Use a new version for future changes to frozen labels.
