# Shadow preparation inputs

Select a filename stem from `responses/` and one from `history/` when dispatching **Prepare digest in shadow**. Use the history file that reflects the verified delivery state of `digest-shadow-v1`. The `initial-empty-v1` fixture applies to a fresh shadow history.

Response fixtures are keyed by exact evidence revision. `checkpoints-v1` corresponds to the single checkpoint case in the offline rehearsal. Actual collection revisions need their own recorded assessments, including explicit rejects. Unknown revisions fail assessment so a rehearsal result cannot stand in for readiness on real collected evidence.

Supply the Chicago cutoff with the local offset. For example, `2026-12-15T05:00:00-06:00` specifies 5:00 AM Central Standard Time. The workflow reports the preparation outcome and fixture call counts.
