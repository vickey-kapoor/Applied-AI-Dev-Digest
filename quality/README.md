# PR checks

GitHub requires **Python tests** and **verified-quality**. The first runs the proposed suite. The second is posted by the default-branch workflow after it writes a receipt to the quality-evidence branch. Read the Actions summary for the five results.

| Check | Required evidence |
| --- | --- |
| Tests | Passing tests, lint and type comparisons, coverage and historical regressions |
| Offline evaluations | No metric regressions or adversarial failures |
| Security | Gitleaks and dependency audit |
| Review | Completed Codex summary on the current SHA, no changes requested or open P0/P1 or unclassified threads |
| Evidence | Comparable measurements and successful replay of earlier failures |

Before coding run `python quality/plan.py <paths>`. Keep failures as regression tests and record confirmed lessons. Contracts are optional. If supplied, one new contract must validate and its named tests must pass. Fix contracts require a reproduced failure.

On each PR, the base tools run the frozen tests plus new cases and the governance suite on both revisions. CI runs the proposed application suite independently and repeats only that suite on main. Editing the PR title or description leaves the evidence intact. After retargeting a PR, reopen it or push a new commit to measure the new base. The eight detailed results, hashes, metrics and test outcomes remain in the Actions artifacts for 90 days. Compact receipts preserve failed test IDs as hashes. Missing or failing historical cases block verification. Stop remediation on the third distinct failed revision and involve the owner. A corrected revision can pass after successful replay.

Reports wait up to three minutes for Codex. For late reviews or resolved threads, rerun the report job. After a base update, sync and rerun all checks. Only a current receipt and live review can pass verification.

## Reviewing the clock correction in PR #139

The original CLI test depends on a live review window that has ended. Outside the window, the CLI correctly exits with status 0 before reaching the stale ledger. The corrected test supplies an in-window clock and retains the redaction and inactive-success assertions.

Only the exact five-file change from `42df7e6` to `acb51e8` qualifies. The trusted base pins the raw Git diff, including paths, file modes and both blob IDs. Check the scope with `git diff --raw --no-abbrev --no-renames 42df7e6 acb51e8`. A changed patch requires fresh policy review.

1. Inspect both measurement artifacts. Each frozen suite must fail only the identified CLI assertion. In a fresh tree on each runner, only the clock test file is replaced for the second application run. All original test IDs must pass. Both governance runs must pass.
2. After reviewing the evidence, the individual repository owner can apply the label `baseline-<full PR head SHA>` to that PR and rerun the report job. Approval requires a matching owner event and a current label. Missing or truncated event history blocks approval. A new head requires a new label.
3. The default-branch controller rechecks the patch and approval before posting success. Removing approval requires rerunning verification to refresh a previously posted status. Independent review, coverage, evaluation, security and historical replay remain required. Auto-merge stays disabled.

The report identifies corrected counts. Raw artifacts retain both runs, and the receipt records the frozen failure fingerprint. The verifier runs from the base, so this policy cannot authorize its own installation. The owner must resolve the initial rollout separately. Once the corrected file reaches main, the pinned diff no longer matches.

## One-time GitHub setup

1. Protect the quality-evidence branch from deletion and force pushes. Verify daily publication as described below before requiring checks on main.
2. Create a strict main branch ruleset requiring **Python tests** and **verified-quality** from GitHub Actions (15368). Require up-to-date branches. Keep the generated daily data push path available.
3. Turn on **Allow auto-merge** in repository settings. The trusted archive job requests native squash auto-merge for README.md, docs Markdown and new standalone test files while verified-quality is pending. GitHub owns the queue and checks. Disabling the repository option stops new requests.
4. For all other changes leave auto-merge off and use GitHub’s manual merge after reviewing the evidence. No comment command approves a PR. Workflow and policy changes require particular attention because a proposed workflow can affect its own artifacts.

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

## Daily publication

Publication checks run automatically before each data push. Neither CHECK_PUBLICATION nor QUALITY_MODE is needed. Wait for a normal scheduled publication. Never force a delivery for testing. Inspect the step summary and the two commit statuses on the published data SHA.

The guarded publisher only accepts one commit directly on the fetched main tip, limited to the two existing regular JSON files under data/. It checks the schedule state and binds changed digest records to the current run, including quiet days. It runs pytest on a clean snapshot without the GitHub token in the child environment. It stages the tested SHA on a temporary digest-stage branch, records both results with links to the run and pushes that SHA without force. A rebase requires fresh verification. A rejected push may leave a staging branch for recovery. Inspect the durable claim and the staged data before any recovery. Never repeat a send to recover publication.

These data-only commits have no PR. They use publication-specific evidence.
