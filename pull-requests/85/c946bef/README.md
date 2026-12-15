> **Retrospective local replay.** Measured the PR head directly against main using [these tools](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/tree/c18850be1ba1e6503a2c9d32760be4db5f9a47bf/quality). This change predates the contract requirement. This report grants no merge authorization.

## Why ordinary CI and the replay differ

The candidate passed all 840 tests with its own fixtures. The replay used the original main fixtures on both sides, added new tests from the PR and included five historical checks. The original success fixture claims GPT-4-class quality from GPT-4o mini evidence. The stricter verifier rejects that claim. Review the [fixture change](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/pull/85/files) before accepting the new expectation.

The three failing heads are reconstructed from the same cases across earlier revisions. All five cases pass on this head. The [sanitized receipt](receipt.json) retains command arguments, inputs, aggregate metrics and case fingerprints. Reproduction instructions are in the linked tools directory.

# Quality evidence · report only

**FAIL** · automatic merge disabled

Base `165ddfdb116e559a0a2afc33525296321229b92d`<br>
Head `c946befed7759a4ee077f3182ea41e0ec7da3bd2`<br>
Tested `c946befed7759a4ee077f3182ea41e0ec7da3bd2`

| Gate | Result |
|---|---|
| G01 requirements | BLOCKED |
| G02 static | PASS |
| G03 tests | FAIL |
| G04 evaluation | PASS |
| G05 regression | PASS |
| G06 security | BLOCKED |
| G07 review | BLOCKED |
| G08 evidence | BLOCKED |

Independent review · no Codex review bound to this head
Owner review required · True
Existing harness files changed · 1
New static findings · 0

## Test comparison

| Measure | Base | Candidate |
|---|---:|---:|
| passed | 813 | 844 |
| failure | 32 | 1 |
| error | 0 | 0 |
| skipped | 0 | 0 |
| Coverage | 90.11% | 90.31% |

Changed executable lines covered · 19/19 (PASS)
Previously failing cases now passing · 32

## Deterministic evaluation

| Measure | Base | Candidate | Gate |
|---|---:|---:|---|
| regression.candidate_gate_precision | 0.53846 | 0.53846 | PASS |
| regression.groundable_relevant_recall | 0.875 | 0.875 | PASS |
| regression.all_relevant_recall | 0.53846 | 0.53846 | PASS |
| holdout.candidate_gate_precision | 0.75 | 0.75 | PASS |
| holdout.groundable_relevant_recall | 1 | 1 | PASS |
| holdout.all_relevant_recall | 1 | 1 | PASS |
| grounding | 12 | 12 | PASS |
| ranker | 6 | 6 | PASS |
| false_positive_merges | 0 | 0 | PASS |
| starvation_failures | 0 | 0 | PASS |

## Prior failures replayed

| Origin | Requirement | Invariant | Result |
|---|---|---|---|
| [83-redis](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/pull/83) | D1 | Missing credentials prevent transmission. | PASS |
| [83-outage](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/pull/83) | R1 | An outage must fail visibly and remain retryable. | PASS |
| [84-midnight](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/pull/84) | D1 | Suppress duplicates despite rollover or failed persistence. | PASS |
| [84-receipt](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/pull/84) | D2 | Quarantine contradictory responses. | PASS |
| [84-length](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/pull/84) | R1 | Incomplete model verdicts fail closed. | PASS |
| [84-units](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/pull/84) | G2 | Verify values, units and complete arguments. | PASS |
| [85-version](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/pull/85) | G2 | Reject unsupported model identifiers. | RED_TO_GREEN |
| [85-paraphrase](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/pull/85) | G2 | Accept supported wording without accepting a different family. | RED_TO_GREEN |
| [85-prerelease](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/pull/85) | G2 | Keep release channels distinct. | RED_TO_GREEN |
| [85-context](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/pull/85) | G2 | Validate context size as a quantity. | PASS |
| [85-adjective](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/pull/85) | G2 | Accept prose modifiers while retaining prerelease identifiers. | RED_TO_GREEN |

## Carry-forward checks

Archive check · BLOCKED
Three distinct failed heads. Stop automated retries and request owner review.
- passed · 1 prior failure(s) · tests.test_quality_memory::test_memory_release_paraphrase
- passed · 2 prior failure(s) · tests.test_quality_memory::test_memory_context_window
- passed · 3 prior failure(s) · tests.test_quality_memory::test_memory_version_adjective
- passed · 1 prior failure(s) · tests.test_quality_memory::test_memory_prerelease

## Cases needing investigation

- tests.test_news_summarizer.TestSummarizeRelease::test_adds_structured_fields
