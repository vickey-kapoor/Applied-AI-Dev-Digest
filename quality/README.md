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

The report rechecks the current Codex review and unresolved threads every 15 seconds for up to three minutes. Resolve addressed P0/P1 and unclassified discussions, including outdated ones. A clean summary alone cannot clear those threads. If review clears during that interval the same job continues automatically.

If only review blocked the result and the head and base are unchanged, the scheduled recheck picks it up once review clears. To avoid the wait, open the report link. In the **Jobs** sidebar, click the [re-run icon](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs#re-running-a-specific-job-in-a-workflow) beside **Test and evaluation evidence**, even when that job is green. With repository write access, the equivalent is `gh run rerun --job JOB_ID` using the number after `/job/` in that link. This reuses successful measurements from the same run and rechecks live review.

GitHub can copy completed jobs into a later attempt without uploading their artifacts again. The report looks up the original execution for each copied measurement in the same run. If the job history is incomplete or ambiguous, rerun the full Quality evidence workflow on the unchanged revision.

If the PR head or main changed, update the PR branch and wait for a new run against the current revisions. Rerunning the old job cannot update its original event or commit. If measurement artifacts expired, repeat the full checks on a fresh revision.

The archive checks the security job on the same run and head, and reads the live review before publishing success. A successful report job means the report was generated. The two required checks on the PR determine whether it can merge.

## One-time GitHub setup

1. Protect the quality-evidence branch from deletion and force pushes. Verify daily publication as described below before requiring checks on main.
2. Create a strict main branch ruleset requiring **Python tests** and **verified-quality** from GitHub Actions (15368). Require up-to-date branches. Keep the generated daily data push path available.
3. Enable **Allow auto-merge** and squash merging for native enrollment. GitHub enforces both required checks. There is no direct merge fallback.

## Native squash eligibility

The trusted controller checks the actual integration tree and current independent review. With all eight quality gates passing, it requests native squash for the exact head while **verified-quality** is pending. It checks the PR again before posting success. GitHub waits for **Python tests** and **verified-quality** on the current revision. A changed head must pass the checks again.

- Application code under `src/`, `preview.py`, tests and fixtures, documentation Markdown including `AGENTS.md`, and existing JSON files under `data/` qualify by default. Optional contracts still have to pass their named tests. Fix contracts require a reproduced failure.
- An append-only `quality/lessons.json` change can accompany new regression tests. Prior records must remain intact and in order. Each new record must belong to the PR, have a unique ID, include distinct failure and correction revisions, and name a top-level test in a newly added standalone module. The exact case must fail on the base and pass on the candidate. Other test layouts require owner authorization.
- The `protected` patterns in `quality/policy.json` need the owner's label: the merge checks themselves, workflows, dependencies, evaluation data, test configuration, the paid model client, and everything that sends or claims a live digest. Deleting a test or data file, and any path the rules do not recognize, also needs it. PR 142 remains manual under its separate pinned correction rules.

An edited test merges without a label because the base version of that test still runs against the change. Name a new module that sends, claims or delivers so that a `protected` pattern matches it, or add one.

Sensitive work needs owner authorization before verified-quality can pass, even if auto-merge is currently off. The repository owner can approve the current head of another author's PR, or explicitly apply the label `squash-<full 40-character head SHA>` to the PR. The controller checks the owner's GitHub account and latest label event. Bot-applied labels, stale revisions, self-authored approvals, comments and the auto-merge switch alone cannot authorize sensitive changes. A visible label without a matching owner action is insufficient.

When a previously eligible branch gains sensitive changes, any existing native request requires fresh owner authorization. Without it, the new head stays blocked even if auto-merge is disabled. **Recheck waiting pull requests** runs when a `squash-` label is added, and about every 30 minutes for reviews that clear late. It reuses the archived evidence of the current head and repeats every live check, so no manual rerun is needed while main has not moved. The archived receipt keeps the original gate results. No PR gains permission to modify its own checks.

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

## Calendar fixture verification for PR 142

The current base harness restores existing tests before measurement. That is why the archived [PR 142 result](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/blob/quality-evidence/runs/51856476330-1.json) has a failing CLI assertion on both sides even though the proposed tests passed CI. This correction keeps those original measurements.

The trusted base controller recognizes only PR 142's exact changes from 42df7e6 to 9f5246c. The allowed paths are the two calendar test modules and their two lesson records. The second pinned diff is the same change after the identical CLI clock fixture is already on main. No workflow inputs select test files. Both forms require the same final file digests. Other PRs use the ordinary frozen harness.

1. Both sides run the entire frozen suite and the passing watchdog control. If the original clock is present, the only admissible failure on both sides is the specific inactive CLI return value. If the fixed clock is on main, both frozen suites must pass.
2. Each side repeats all measurements from a fresh checkout with the two exact pinned test modules. Case IDs, dependencies, unrelated inputs, static findings and deterministic evaluation results must be preserved. Coverage cannot decrease. All corrected cases must pass.
3. The report compares both pairs. The archive checks the two original files and replay digests, records the original failure fingerprint when present, and validates the actual integration tree. Existing security checks, history, independent review of the current head, manual merge and branch rules still apply.

The controller cannot approve its own installation. The existing default branch runs its own policy. A failed installation check remains a blocker. After a trusted installation, update PR 142 from main and obtain fresh results before considering a manual merge. Unrelated changes, including application changes, belong in their own PRs.
