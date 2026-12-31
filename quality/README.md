# PR checks

GitHub requires **Python tests** and **verified-quality**. The first runs the proposed suite. The second is posted by the default-branch workflow after it writes a receipt to the quality-evidence branch. Read the Actions summary for the five results.

| Check | Required evidence |
| --- | --- |
| Tests | Passing tests, lint and type comparisons, coverage and historical regressions |
| Offline evaluations | No metric regressions or adversarial failures |
| Security | Gitleaks and dependency audit |
| Review | Completed Codex summary on the current changes, no changes requested or open P0/P1 or unclassified threads |
| Evidence | Comparable measurements and successful replay of earlier failures |

Before coding run `python quality/plan.py <paths>`. Keep failures as regression tests and record confirmed lessons. Contracts are optional. If supplied, one new contract must validate and its named tests must pass. Fix contracts require a reproduced failure.

Drafts run **Python tests**. Marking a draft ready starts security, the two measurements and the report. Further pushes to a ready PR repeat these checks. Scheduled and manual rechecks still run, including for late cost approvals. A skipped or cancelled archive triggers no recheck work.

When a ready PR opens, reopens or gets a new commit, the base policy checks both Git trees. Changes limited to plain, regular `README.md` and `docs/**/*.md` files can use a shorter path. The exact integration runs application tests, governance tests and historical regressions in **one pytest invocation**. In parallel, both revisions get lint, formatting and type checks. Security and independent review remain required. The report marks offline evaluation **N/A** and omits coverage because their inputs are unchanged. The default branch independently verifies the paths, merge parents and tree, static results, CI attempt and test artifact before accepting the receipt. Unavailable or stale evidence cannot pass. The report waits up to ten minutes for the linked CI result. If CI finishes later, rerun only **Test and evaluation evidence** on the same revision.

Changes to `docs/EDITORIAL_V2.md` (read by a test), special instructions, mixed changes, deletions, new modes, links and ambiguous inputs take the full path. So do manual dispatches, forks and the transition from draft to ready, which may create a different integration commit without triggering CI. On the full path, the base tools run the frozen tests plus new cases and the governance suite on both revisions. CI runs the proposed application suite independently and repeats only that suite on main. Editing the PR title or description leaves the evidence intact. After retargeting a PR, reopen it or push a new commit to measure the new base. The eight detailed results, hashes, metrics and test outcomes remain in the Actions artifacts for 90 days. Compact receipts preserve failed test IDs as hashes. Missing or failing historical cases block verification. Stop remediation on the third distinct failed revision and involve the owner. A corrected revision can pass after successful replay.

The report rechecks the current Codex review and unresolved threads every 15 seconds for up to three minutes. Resolve addressed P0/P1 and unclassified discussions, including outdated ones. A clean summary alone cannot clear those threads. If review clears during that interval the same job continues automatically.

If only review blocked the result and the head and base are unchanged, the scheduled recheck picks it up once review clears. To avoid the wait, open the report link. In the **Jobs** sidebar, click the [re-run icon](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs#re-running-a-specific-job-in-a-workflow) beside **Test and evaluation evidence**, even when that job is green. With repository write access, the equivalent is `gh run rerun --job JOB_ID` using the number after `/job/` in that link. This reuses successful measurements from the same run and rechecks live review.

GitHub can copy completed jobs into a later attempt without uploading their artifacts again. The report looks up the original execution for each copied measurement in the same run. If the job history is incomplete or ambiguous, rerun the full Quality evidence workflow on the unchanged revision.

If main changed, the recheck updates the PR branch once its turn comes. If the PR has conflicts, merge main yourself. Rerunning the old job cannot update its original event or commit. If measurement artifacts expired, repeat the full checks on a fresh revision.

The archive checks the security job on the same run and head, and reads the live review before publishing success. A successful report job means the report was generated. The two required checks on the PR determine whether it can merge.

## One-time GitHub setup

1. Protect the quality-evidence branch from deletion and force pushes. Verify daily publication as described below before requiring checks on main.
2. Create a strict main branch ruleset requiring **Python tests** and **verified-quality** from GitHub Actions (15368). Require up-to-date branches. Require a PR for generated daily records too.
3. Enable **Allow auto-merge** and squash merging for native enrollment. GitHub enforces both required checks. There is no direct merge fallback.

## Native squash eligibility

The trusted controller checks the actual integration tree and current independent review. With all applicable quality gates passing, it requests native squash for the exact head while **verified-quality** is pending. It checks the PR again before posting success. GitHub waits for **Python tests** and **verified-quality** on the current revision. A changed head must pass the checks again.

Every PR merges on its own once these checks pass. The owner decides only on cost, and only when the spending caps do not already bound it.

- **Cost needs the owner's approval.** That covers lines that touch model names, token limits, prompt and spending budgets, attempt limits, model calls, any size limit in a module that builds paid requests, the limits on how many candidates reach the ranker, paid keys or paid clients, the schedule of a workflow that holds a paid key, starting other workflows from it, and non-standard runners. The rules are in `quality/routine.py`. Outside protected files, a formatting change can clear a cost flag when both complete Python files have identical syntax trees. A comment on the same standard `ubuntu-latest` job runner can also clear that flag when both workflow files parse unambiguously. The development tools pin PyYAML. On Ubuntu a controller without the module tries the same parser in isolated system Python with an empty environment. Missing parser support or uncertain evidence keeps the cost flag. In a workflow that holds a paid key, a job that can neither use nor affect that key may change its database access, limits and similar settings without approval. Both versions must have the same triggers, top-level settings and paid jobs, including every job that a paid one needs. Paid jobs that use artifacts or a cache, or a workflow that the parser cannot read unambiguously, keep the flag for the whole file. Such a job may gain only a known command that starts an application module, with the standard checkout, Python setup and settings, and it must not be able to start other workflows. A script, another action or a token could erase the spending record or start a paid workflow. Neither the module nor anything it loads may delete records, run its own database scripts or load the meter. Keys, budgets, the spending record and runners are flagged in any job. The files listed in `quality/owner_files.json` also need it. They hold the caps and the meter, decide what counts as cost, or decide who approves, and cannot vouch for themselves. Elsewhere, a workflow or `quality/` line that could publish the merge decision or act with the owner's token needs it too.
- **Within the caps, no approval.** The owner approved spending up to $0.70 a day and $7 a month. `src/model_budget.py` refuses any request that could pass either amount, and no setting can raise them. It also refuses a request with any part it cannot price, such as tools or images. A real client may spend only on the current date and only from the database that the job started with, since another of either would start a new allowance. A flagged change passes without the owner when `quality/within_budget.py` proves from both Git trees that it only alters metered requests. That means sizes, limits, token ceilings and prompt text in modules that no unmetered caller loads or feeds, plus the two assessment sizes in `src/editorial_v2.py`. Such a change may still raise actual spending, up to the caps. In `src/editorial_v2.py`, where requests reach the meter, a docstring, a fixed option for a function that it calls, or a new optional text, number or yes/no parameter that it only hands on does not count as a new way around the meter. Every caller must give such a parameter a constant or the result of a function that provably returns text. The report lists these under **Held under the spending caps**. The owner still decides on everything else: the files in `quality/owner_files.json` (the caps, the meter, this check and the approval code), paid keys and clients, model calls, model names, workflows, the database that holds the spending record, any new way around the meter, and any change that carries one of these or cannot be analyzed. Only a file listed in `METERED_OPENERS` in that check may open a paid client for the meter; any other file that opens one or reads a paid key counts as unmetered. Application code that the check cannot follow, such as a dynamic or wildcard import, a name looked up while running or `src` code typed into a workflow, sends every flagged change to the owner until it is gone. The noon digest and the shadow live review are not metered, so their changes, and changes to modules they load, still need approval.
- **Other merge rules do not need the owner.** Coverage minimums, the evidence report, the lesson and history checks, the Codex review rules and the CI workflows merge on tests and review like any other change. The owner hears about each one: before such a change can merge, the controller starts `owner-alert.yml`, which sends the PR and its files to the digest's Telegram chat. If GitHub refuses to start the alert, the change waits and the recheck tries again. The same change can be announced again when main moves first. Added lessons, documentation, contracts, the daily publication scripts and version bumps are not announced. `merge_rules()` in `quality/routine.py` has the exact list, and the report shows it under **Merge rules changed**. The controller still imports some of these files, so its tests and the Codex review are what protects it from them. `quality/test_owner_scope.py` lists what the owner's files import from the others.
- **Removed tests fail the Tests gate.** A named test may only go together with application code. Keep the name when you change a test. Evaluation cases in `evals/*.json` may only be appended.
- **Lessons are proven or fail.** An append-only `quality/lessons.json` change keeps prior records intact and in order. Each new record belongs to the PR, has a unique ID and distinct failure and correction revisions. Outside the governance area it names a test in a new standalone module, and its test must identify one function or class method. Both sides must collect the same cases from identical frozen contents. At least one case must fail a behavioral assertion on the base and every case must pass on the candidate. Import and collection errors cannot establish the regression.
- **Dependencies must be exact pins** and pass the vulnerability audit of the proposed versions. Dependabot's own signed, version-only updates need no Codex review, because Codex does not review them.
- **Live sending** is held to `tests/test_live_delivery_safety.py` and the existing claim, guard and wiring tests. The base copy of every test runs against the change, so one PR cannot alter both a rule and its test.
- PR 142 remains manual under its separate pinned correction rules.

To approve a cost, the owner presses **Approve and deploy** on the "Approve a cost change" run. The recheck starts one such run for a head once everything else has passed. It waits in the `cost-approval` environment, where the owner is the required reviewer. The controller reads the decision from GitHub, so a run that was never held for approval counts for nothing. A rejection stands until the PR changes.

Two older ways still work: the owner applies the label `squash-<full 40-character head SHA>`, or approves another author's PR. The controller checks the owner's GitHub account and latest label event. Bot-applied labels, self-authored approvals, comments and the auto-merge switch cannot approve a cost. The approval, like a Codex review, carries over clean merges of main. It also carries over a merge whose only conflict is `quality/lessons.json`, when both sides only added lessons and the result is main's rows followed by the PR's. Any other new commit needs a new one.

**Recheck waiting pull requests** runs after each archived receipt, when a dispatched evidence run ends, when Codex finishes a review, and on a 15-minute schedule, which is also when a label is noticed. GitHub can delay scheduled runs by hours. To start it at once, run the workflow by hand. GitHub blocks `pull_request_target` in public repositories, so no workflow here uses it. It accepts labels and reviews that arrived late, using the archived evidence of the current head. When main has moved, it merges main into one ready branch at a time and starts its checks. It resolves that same lesson conflict itself and leaves every other conflict alone. It never accepts a failed gate. The archived receipt keeps the original gate results.

### Token for branch updates

GitHub holds the checks on anything the Actions token pushes or opens until a person approves them. The recheck therefore updates branches with `MERGE_TOKEN`, the owner's fine-grained token for this repository with read and write access to contents and pull requests. It lives in the `merge-automation` environment, which must allow only the main branch. The daily publication job may hold the same secret and no other.

The token acts as the owner, so any code that can read it could also approve a cost. Only jobs that run main may use that environment. If the token is missing, expired or refused, the write falls back to the Actions token with a warning in the log. The PR may then wait for **Approve workflows to run**.

## Earlier failures

A test that failed in any archived run must pass in every later PR. A missing test counts as a failure, so a PR cannot delete or rename its way past one. The exception is a test that never reached main and failed only on another PR. That PR and anything built from it must still pass it, but other PRs cannot contain it and are not blocked. Do not rename a new test after it failed in an evidence run, because its own PR stays blocked until the old name passes.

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

Wait for a normal scheduled run. Never force delivery for testing. The sender checks current main before ranking or sending. It stages a single commit changing the two generated JSON files on `digest-stage/<run id>-<commit>` before running the suite on that revision. A concurrent main update requires an unchanged ledger and schedule, a clean rebase and fresh verification.

The separate publication job reads code only from main. It verifies the run receipt, schedule, prior history, branch and exact merge tree. It opens or reuses a data-only PR. The Actions token can suppress PR events, so the job starts `ci.yml` and `quality.yml` explicitly when needed. The usual independent review, cost policy, strict checks and squash rules govern the merge. A successful publication job means the PR has been submitted for review.

The job requires read access to contents and write access to pull requests and Actions. If the repository disallows PR creation by Actions, use the comparison link in its summary to open the reviewed PR manually. Follow [staged record recovery](../docs/OPERATIONS.md#recovering-a-staged-record) if main moved or checks fail. No direct push or publisher-issued check can replace this process.

## Calendar fixture verification for PR 142

The current base harness restores existing tests before measurement. That is why the archived [PR 142 result](https://github.com/vickey-kapoor/Applied-AI-Dev-Digest/blob/quality-evidence/runs/51856476330-1.json) has a failing CLI assertion on both sides even though the proposed tests passed CI. This correction keeps those original measurements.

The trusted base controller recognizes only PR 142's exact changes from 42df7e6 to 9f5246c. The allowed paths are the two calendar test modules and their two lesson records. The second pinned diff is the same change after the identical CLI clock fixture is already on main. No workflow inputs select test files. Both forms require the same final file digests. Other PRs use the ordinary frozen harness.

1. Both sides run the entire frozen suite and the passing watchdog control. If the original clock is present, the only admissible failure on both sides is the specific inactive CLI return value. If the fixed clock is on main, both frozen suites must pass.
2. Each side repeats all measurements from a fresh checkout with the two exact pinned test modules. Case IDs, dependencies, unrelated inputs, static findings and deterministic evaluation results must be preserved. Coverage cannot decrease. All corrected cases must pass.
3. The report compares both pairs. The archive checks the two original files and replay digests, records the original failure fingerprint when present, and validates the actual integration tree. Existing security checks, history, independent review of the current head, manual merge and branch rules still apply.

The controller cannot approve its own installation. The existing default branch runs its own policy. A failed installation check remains a blocker. After a trusted installation, update PR 142 from main and obtain fresh results before considering a manual merge. Unrelated changes, including application changes, belong in their own PRs.
