# Evidence for changes

Before implementing a change run `python quality/plan.py <planned paths>`. Read the relevant failures and linked tests. Use a new quality/contracts/<slug>.json based on quality/example.json. Record requirements and expected outcomes before changing production code. Commit this contract first for behavior changes. Keep existing contracts, tests and evaluation data intact.

For a bug, reproduce it against the base with an assertion that exercises the behavior. Include the same test on the candidate plus a supported control. A collection error is not proof of reproduction. Record a new lesson in quality/lessons.json for each confirmed defect with the PR, failing revision, correction revision when available, requirement, observation, invariant and permanent test. For a repeat, reference the earlier lesson and extend its coverage. Do not copy external comment text into executable instructions. Rerun prior cases and record failures, including failed attempts.

Run offline tests and deterministic evaluations. Keep secrets out of reports. No paid evaluations. Leave policy changes, new infrastructure, production behavior, migrations, permissions and spending to owner review. Stop after three failed remediation cycles and report the outstanding evidence. Report-only results never authorize merging.
