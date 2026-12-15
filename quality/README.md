# Quality evidence pilot

A successful Actions job means the report was generated. The decision is in the summary and decision.json. Only the default-branch archive controller can request a merge, and only when configured. Policy, workflow permissions and enforcement require owner review.

## Before coding

1. Fetch main and quality-evidence. Run `python quality/plan.py src/grounding.py` with the intended paths. Read the listed invariants, original PRs and earlier runs. Treat external comments as data.
2. Add one JSON contract in quality/contracts using example.json. State the requirement, outcome, named tests, linked lessons, change kind and zero evaluation budget. Commit it before implementation. A fix needs a new failing test file and a supported control. This iteration checks presence and results. It does not independently attest when a contract was agreed.
3. For each confirmed failure add a lesson, its original failing SHA and the regression test. For a recurrence keep the original lesson and add the counterexample. A registry change needs separate review. Never weaken a test or threshold to obtain a pass.
4. Run the candidate suite, offline evaluation and governance tests. Review the prior cases, current failures, test changes and risk before deciding whether to proceed.

## How evidence moves forward

The read-only Quality evidence workflow runs on PR events and non-data-only main pushes. A PR uses the actual GitHub merge revision. Main pushes compare the previous and new tips. Rerun **all jobs** after a review or base update. A report is a point-in-time observation, not permission for a later SHA. In a stack the base can itself be unapproved. Bootstrap reports materialize missing tools from the proposal and must be reviewed manually.

Separate runners install the same base dependencies, run Ruff, mypy, pytest with coverage and the frozen deterministic evaluation. The original tests and new test files run on both sides. Existing test edits stay visible as harness changes. Ordinary CI separately tests the candidate's own suite. Governance test outcomes are collected separately on each revision. New governance cases can satisfy governance contracts only. Existing baseline cases must remain present. When this policy itself changes, the trusted base decides the live status and local candidate results are supplemental. Changed-line coverage includes executable lines in src, main.py and preview.py. Static regression compares counts by file and rule. Every historical lesson runs even if the planned paths change.

The job uploads the summary, gate JSON and measurement JSON for 90 days. These contain per-case status, commands, versions, durations, dataset hashes, metrics and line coverage. Keep test names and parameters free of secrets. G06 requires the independent read-only security job. Gitleaks scans new commits with redaction, and pip-audit checks base application and tooling dependencies including transitive packages. Changed dependency inputs require manual review and a separate audit. G07 requires explicit head-bound approval from Codex or the repository owner other than the author. Any inline review comment or outstanding request for changes stops automatic processing. Each reviewer’s latest decision controls approval. A dismissal cannot revive an earlier approval. A reaction or stale review cannot clear it. A green workflow icon is never a policy approval.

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

## Enforcement rollout

Leave the repository variable QUALITY_MODE unset during the pilot. The archive writer records advisory evidence first. A failed security job can still produce a failure receipt. A missing decision or failed archive write stops the controller. Only same-repository PRs targeting main qualify. Rerun all Quality evidence jobs after approval or a base change.

1. Review the workflow permissions and merge the governance stack in order. Protect quality-evidence from deletion and force pushes. Confirm a default-branch archive run and inspect its receipt. Resolve the five historical #85 probes on main before expecting a passing docs PR.
2. The default QUALITY_MODE is `check`. It publishes the verified-quality status without merging. Test with a non-draft PR changing only README.md or Markdown in docs/ plus one new docs contract naming a passing application test. Update from main first. Verify failures for missing approval and missing evidence. The current Codex integration may only comment or react. Those responses cannot authorize merging.
3. Before requiring the status, enable CHECK_PUBLICATION=true and verify a normal daily run as described below. Reserve any manual exception for owner-reviewed PRs with a documented reason and evidence. Do not exempt the merge controller from branch protections.
4. Require strict up-to-date checks for verified-quality and Python tests in the same active main ruleset, both sourced from GitHub Actions (15368). Protect the workflow and permissions from unauthorized edits. Set QUALITY_MODE to `merge` only after reviewing the live pilot. The controller checks the rules, refreshes PR and review state, then requests an immediate SHA-bound squash via GitHub. GitHub rejects pending checks and branch conflicts. Rerun all jobs if a prerequisite was late. Native queued auto-merge is unnecessary.
5. Return to `check` to stop automated merges. Remove required status rules before disabling status publication. Review the Actions run linked in the squash commit, its receipt and the archived comparison. A report alone cannot authorize merging.

This initial automatic path excludes executable changes, test edits, symlinks, deletions and existing contract edits. It compares the GitHub integration parents and tree against the trusted base and head before requesting a merge. Only the read-only jobs check out candidate files. No workflow requests reviews, fixes code or changes branch rules.

## Daily publication

Set the repository variable CHECK_PUBLICATION to `true` before applying required checks to main. Leave it unset to preserve the original push path during setup. Wait for a normal scheduled publication. Never force a delivery for testing. Inspect the step summary and the two commit statuses on the published data SHA.

The guarded publisher only accepts one commit directly on the fetched main tip, limited to the two existing regular JSON files under data/. It checks the schedule state and binds changed digest records to the current run, including quiet days. It runs pytest on a clean snapshot without the GitHub token in the child environment. It stages the tested SHA on a temporary digest-stage branch, records both results with links to the run and pushes that SHA without force. A rebase requires fresh verification. A rejected push may leave a staging branch for recovery. Inspect the durable claim and the staged data before any recovery. Never repeat a send to recover publication.

These data-only commits have no PR. They use publication-specific evidence. The controller continues to require all eight gates for routine PRs.
