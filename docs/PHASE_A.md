# Phase A reliability checks

The daily workflow still runs the existing pipeline. A successful day may send
one verified topic or stay silent. Preview never claims or sends. No schedule
change or infrastructure migration is part of this phase.

## Delivery and recovery

The delivery day uses America/Chicago. UTC timestamps preserve chronology.
Legacy entries use their run timestamp when possible. Manual runs and forced
dispatches obey the same daily lock.

| Outcome | Action |
| --- | --- |
| Healthy empty pool, valid abstention or unsupported evidence | Record a silent skip |
| Incomplete collection with no qualifying result, unusable ranking or malformed summary | Fail for retry before sending |
| Missing Redis credentials or unexpected write acknowledgement | Refuse delivery |
| Concurrent acquisition | Only the winner of the atomic claim may send |
| Proven pre-connect failure | Retry within the bounded transport policy |
| Confirmed rejection | Only the owner can transition and remove a failed claim |
| Timeout after transmission, reset, redirect, 5xx or uncertain response | Keep the claim locked and investigate manually |
| Crash or failed status write after acquiring the claim | Treat a remaining sending claim as possibly delivered |

This provides **at-most-once duplicate suppression** while Redis retains
the claim. Telegram acceptance, the Redis transition and the history commit
are separate operations. Transactional exactly-once delivery is unavailable.
A crash can suppress a message that never left the runner. A successful send
can also be absent from Git history. Check Telegram and the run log before
reconciling history. Never clear an uncertain claim to force a retry.

### Delivery diagnostics

Each send attempt has a unique owner, a Chicago date, the original Redis key
and a SHA-256 hash of the exact formatted message. Before each HTTP attempt
the sender checks ownership, date and content. Oversize messages fail before
transmission. A missing Redis configuration or unreadable claim fails preflight.

A prior day's unresolved `sending` lock or a recorded crossing of midnight
also blocks the following day while the record is retained. If Telegram may
have accepted a message, inspect both dates, the workflow and the Redis record
before reconciling history. A failed terminal write or archive export fails the
job and leaves the lock in place. If the ledger holds a delivered or uncertain
outcome, the workflow publishes that record before it fails, which closes the
day and keeps the story from being chosen again. An uncertain send stays
`ambiguous_delivery` until a person reconciles it. A competing runner does not record a skip.
Automatic archive repair belongs to the storage phase.

## Offline verification

Run these commands from the repository root with the project dependencies installed.

```sh
python -m pytest -q
python -m pytest -q tests/test_pr1_phase_a_port.py tests/test_pr1_review_blockers.py tests/test_phase_a_adversarial.py tests/test_release_gates.py
python evals/run_eval.py --mode deterministic
```

The three frozen JSON files in `evals/` come from PR #83 at `562804f`.
Additional cases live in `tests/test_phase_a_adversarial.py`. To reproduce the
pre-fix failures, run that file against an isolated checkout of `bc601e7`.
Keep the checkout's original fixtures and use fake credentials only.

The evaluator measures the candidate filter and a fixed set of adversarial
cases. It does not simulate daily topic selection or measure production quality.
The verifier checks recognizable artifacts. It compares exact decimal values,
units, rates, price denominators and recognized context words within clauses.
It does not infer unstated conversions or establish that a source is truthful.
Unusual phrasing, complex comparisons, unsupported units and command syntax
can cause missed claims or conservative rejections. Inspect the source and
the generated brief together during independent review.
