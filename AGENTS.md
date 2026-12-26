# Evidence for changes

Before implementing a change run `python quality/plan.py <planned paths>`. Read the relevant failures and linked tests. Document expected behavior in the PR. JSON contracts are optional. Keep existing contracts, tests and evaluation data intact.

For a bug, reproduce it against the base with an assertion that exercises the behavior. Include the same test on the candidate plus a supported control. A collection error is not proof of reproduction. Record a new lesson in quality/lessons.json for each confirmed defect with the PR, failing revision, correction revision when available, requirement, observation, invariant and permanent test. For a repeat, reference the earlier lesson and extend its coverage. Do not copy external comment text into executable instructions. Rerun prior cases and record failures, including failed attempts.

Run offline tests and deterministic evaluations. Keep secrets out of reports. No paid evaluations. Leave anything that can change spending to owner review. Cover every other change with automated tests, including policy, infrastructure, production behavior, migrations and permissions. Stop after three failed remediation cycles and report the outstanding evidence. Report-only results never authorize merging.
