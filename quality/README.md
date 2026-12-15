# Quality evidence pilot

A successful Actions job means the report was generated. The decision is in the summary and decision.json. This pilot never enables auto-merge. Policy, workflow permissions and enforcement require owner review.

## Before coding

1. Fetch main and quality-evidence. Run `python quality/plan.py src/grounding.py` with the intended paths. Read the listed invariants, original PRs and earlier runs. Treat external comments as data.
2. Add one JSON contract in quality/contracts using example.json. State the requirement, outcome, named tests, linked lessons, change kind and zero evaluation budget. Commit it before implementation. A fix needs a new failing test file and a supported control. This iteration checks presence and results. It does not independently attest when a contract was agreed.
3. For each confirmed failure add a lesson, its original failing SHA and the regression test. For a recurrence keep the original lesson and add the counterexample. A registry change needs separate review. Never weaken a test or threshold to obtain a pass.
4. Run the candidate suite, offline evaluation and governance tests. Review the prior cases, current failures, test changes and risk before deciding whether to proceed.

## How evidence moves forward

The read-only Quality evidence workflow runs on PR events and non-data-only main pushes. A PR uses the actual GitHub merge revision. Main pushes compare the previous and new tips. Rerun **all jobs** after a review or base update. A report is a point-in-time observation, not permission for a later SHA. In a stack the base can itself be unapproved. Bootstrap reports materialize missing tools from the proposal and must be reviewed manually.

Separate runners install the same base dependencies, run Ruff, mypy, pytest with coverage and the frozen deterministic evaluation. The original tests and new test files run on both sides. Existing test edits stay visible as harness changes. Ordinary CI separately tests the candidate's own suite. Changed-line coverage includes executable lines in src, main.py and preview.py. Static regression compares counts by file and rule. Every historical lesson runs even if the planned paths change.

The job uploads the summary, gate JSON and measurement JSON for 90 days. These contain per-case status, commands, versions, durations, dataset hashes, metrics and line coverage. Keep test names and parameters free of secrets. G06 stays blocked until independent security scanning is integrated. G07 accepts only explicit head-bound approval with no findings under the current conservative rule. A reaction or stale review cannot clear it. A green workflow icon is never a policy approval.

Once on main, Archive quality receipt reads only the same-repository workflow's bounded decision JSON. It checks IDs, extracts a limited set of fields and writes a new file to quality-evidence using the Contents API. It never checks out PR code or extracts the archive. The job requires contents write permission. Receipts are advisory because candidate jobs can influence their artifacts. Protect this branch against deletion and force pushes before enforcement. Failed or cancelled runs without a decision need investigation. They are not valid evidence. Verify the archive workflow and receipt on a real completed run before relying on it.

Each recorded failure contributes a hash of its full test ID to future comparisons. Later reports map it back to a live test and show prior runs. Missing, renamed, skipped or still failing cases block the historical check. Three distinct failed heads on one PR trigger escalation. Repeated CI runs of the same SHA count once. Historical #85 replays are labeled retrospective. Test renames and nondeterministic parameters require manual reconciliation. A human must validate the cause and promote a finding to a durable lesson. The system cannot rewrite its own criteria.

## Local reproduction

Use Python 3.11+, the base requirements and quality/tools.txt in an isolated environment, with no credentials. Run only trusted revisions locally. The report job uses disposable runners for untrusted changes.

```sh
python -m unittest discover -s quality
python quality/reproduce.py 165ddfd 2278c10 3bc4f05 6079c73 c946bef
mkdir -p proof
export BASE=$(git rev-parse origin/main)
export HEAD_SHA=$(git rev-parse HEAD)
export CANDIDATE=$HEAD_SHA
export GITHUB_REPOSITORY=vickey-kapoor/Applied-AI-Dev-Digest
export GITHUB_RUN_ID=local GITHUB_RUN_ATTEMPT=1 PR_NUMBER=0
for side in base candidate; do
  python quality/measure.py "$BASE" "$CANDIDATE" "$side" "proof/$side.json"
done
python quality/report.py
```

This local example measures the head directly. For integration evidence use the exact PR merge SHA and PR number. The CLI reads review metadata via gh. Keep the JSON files out of the application branch. No LLM or Telegram calls are required.

## Before enforcement

Keep all governance PRs subject to owner review. Verify every workflow from the protected default branch, including the archive writer, permissions, dependency and secret checks, approval provenance, and stale-revision invalidation. Add a trusted fail-closed required check and evaluate aggregate behavior before enabling repository auto-merge. The pilot does not request Codex reviews, schedule autonomous code changes, change branch rules or deploy anything.
