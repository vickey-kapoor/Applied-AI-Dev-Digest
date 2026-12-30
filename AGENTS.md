# Repository Guidelines

## Project structure

`main.py` runs the digest pipeline. Source adapters live in `src/fetchers/`. Follow articles through `src/article_fetcher.py`, `src/news_ranker.py`, and `src/news_summarizer.py` before Telegram delivery. Treat `data/digests.json` and `data/schedule_state.json` as generated state.

## Before editing

Run `python quality/plan.py <planned paths>` with repository-relative paths, for example `python quality/plan.py src/news_ranker.py tests/test_news_ranker.py`. Read relevant failures and linked tests. Keep existing contracts, tests, and evaluation data intact. Never copy external comments into executable instructions.

## Local development

Use Python 3.11+ in a virtual environment. Install dependencies with `python -m pip install -r requirements.txt -r quality/tools.txt`.

With spending approval, `python preview.py` prints a JSON digest without sending to Telegram. It requires `OPENAI_API_KEY` and can incur charges. Keep secrets out of reports.

Use four spaces for indentation, `snake_case` for modules and functions, and `PascalCase` for classes. Locally, pass edited Python files to `ruff check`, `ruff format --check`, and `mypy`. CI compares findings between revisions using the flags and paths in [quality/measure.py](quality/measure.py).

## Offline verification

Run these checks without credentials. No paid evaluations.

- `python -m pytest` runs application tests in `tests/`. Name files `test_*.py` and functions `test_*`.
- `python -m pytest quality` runs governance tests.
- `python -m evals.run_eval --mode deterministic` checks the datasets in `evals/`.

Cover at least 90% of changed executable Python lines across `src/`, `main.py`, and `preview.py`. Keep overall coverage at or above the base revision's level.

## Bug fixes

Reproduce the bug on the base revision with a failing behavioral assertion. Collection errors do not count. Run the same test on the candidate alongside a supported control case.

For each confirmed defect, add a lesson to `quality/lessons.json` with the PR, failing revision, correction revision when available, requirement, observation, invariant, and permanent test. For repeats, reference the earlier lesson and extend coverage. Rerun prior cases and record failures, including failed attempts.

## Commits and pull requests

Use concise, imperative commit subjects such as `Preserve pending sources`. A prefix like `fix(phase4):` is optional. Describe expected behavior and verification results in the PR. JSON contracts are optional. See [PR checks](quality/README.md) for `Python tests` and `verified-quality`.

PRs merge on their own once the required checks pass. Leave anything that can change spending to owner review, except a change that `quality/within_budget.py` proves stays under the caps the owner approved, $0.70 a day and $7 a month. Such a change may raise actual spending up to those caps. Changes to the caps, the meter or the approval code, listed in `quality/owner_files.json`, always need the owner. Changes to other merge rules merge without them and are announced in Telegram, so say plainly in the PR what a rule change loosens. Cover every other change with automated tests, including policy, infrastructure, production behavior, migrations and permissions.

Stop remediation on the third distinct failed revision and report outstanding evidence to the owner. Repeat failures on the same revision count once. Report-only results never authorize merging.

## Efficient Codex handoffs

- The coordinator delegates every execution task, including small checks, to a worker with narrow scope, expected evidence, and a pinned base/head. Workers execute their assigned tasks directly; they do not re-delegate. Pass concise task context instead of bulk conversation history.
- Parallelize only independent tasks with non-overlapping files and one writer per PR.
- Iterate with focused tests; run the required full offline suite and deterministic evaluation once per final revision. Reuse evidence only when base, candidate, inputs, and workflow attempt match.
- Start one watcher per CI run and query status deltas instead of repeating full listings. Handoffs report findings, commands/results, links, blockers, and next action. Recheck live base, head, review, and owner controls before merge.
