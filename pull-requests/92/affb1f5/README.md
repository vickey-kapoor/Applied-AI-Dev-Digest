# Joint replay of #85 and #92

**Both live checks denied automatic merging.** The combined local run below is supplemental. It cannot approve either change.

| GitHub comparison against main `a8b6c80` | Passed | Failed | Evidence |
|---|---:|---:|---|
| #85 at `9cec6c5` | 846 | 1 | [Receipt](../../../runs/49450717538-1.json) · [Run](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/actions/runs/49450717538) |
| #92 at `affb1f5` | 798 | 4 | [Receipt](../../../runs/49450816785-1.json) · [Run](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/actions/runs/49450816785) |

## Fixture decision

The frozen success test `test_adds_structured_fields` expects a GPT-4-class comparison based on GPT-4o mini evidence. #85 keeps the structured-fields test with a supported statement. Its [paired regression](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/blob/9cec6c57e3acea9841ecac9557fb0c2e2f412589/tests/test_comparison_evidence.py) replays the original response unchanged. Main accepts it in both cases. #85 rejects it without the comparison in the source and accepts it when the source supplies the comparison. All five historical grounding checks pass on #85. Its 19 changed executable lines were covered.

## Combined local measurement

Start from `9cec6c57e3acea9841ecac9557fb0c2e2f412589` and merge `affb1f5b448aaa68555ef7f10b0d6b421a66cb77` locally. The resulting tree is `a354a502f8e5f014dc820f751c832b03156f76db`. Run the proposed #92 measurement tools on the #85 base and the combined revision using both sides of `quality/measure.py`. This explicitly uses #85's corrected fixture. The four historical failures on main cover model identity, version phrasing, prerelease channels and hyphenated adjectives.

| Check | Result |
|---|---|
| Application tests | 842 passed |
| Governance tests | 21 passed |
| Additional frozen grounding probes | 5 passed |
| Total | 868 passed, 0 failed |
| #92 contract checks | 6 of 6 passed |
| Historical lessons | 16 of 16 passed |
| Coverage | 90.31% on both sides |
| Offline adversarial cases | 12 of 12 grounding and 6 of 6 ranking |
| False merges and starvation failures | 0 each |
| Regression and holdout precision and recall | Unchanged |

The trusted main reporter does not collect governance tests for #92's contract. The proposed reporter measures them separately and requires the baseline cases to remain present. A regression test also verifies that a later dismissal cannot revive an older approval. Review the fixture and governance changes independently before merging. Recompute live evidence after any base change.
