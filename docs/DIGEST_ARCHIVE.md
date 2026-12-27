# Digest archive rollout

This adapter is opt-in. The scheduled writer still owns the main ledger. No migration, scheduler, credential or delivery changes run when these modules are imported.

## Preview and cutover

Use a clean checkout of reviewed code. Fetch main and preview with read access.

```powershell
git fetch origin main
$pin = git rev-parse origin/main
$repo = 'https://github.com/vickey-kapoor/Applied-AI-Dev-Digest.git'
python -m src.git_digest_archive --remote $repo --main $pin
```

Compare source commit, SHA-256 of the exact Git blob, record count and distinct delivered IDs with the source. Discard stale previews. A checkout with newline conversion can have a different checksum.

Only after owner approval, freeze legacy writers and verify no runs are in flight. Repeat the preview. Add `--create-with-sha256 <verified-hex>` to that command with narrowly scoped write access. The lease requires an absent digest-state branch. An identical existing root is a no-op. Different history requires investigation. Git cannot freeze main across the two refs. Recheck main after creation and stop if it moved.

Fetch digest-state independently. Verify a parentless commit, byte-identical digests.json, identical sent IDs, explicit reasoned skips in abstentions.jsonl and empty digest_history.jsonl and delivery_audit.jsonl. Legacy unsent records remain intact. Never infer delivery, reconstruct historical briefs or discard unknown fields. Before switching readers, test a known historical match and an unseen control. If validation fails leave readers on the legacy ledger and keep the state branch for investigation. After any new state writes, reconcile both histories before rolling back.

Days that the noon sender records on main after the migration are not in digest-state. Preview them with `--refresh`. It prints the days it would add or upgrade and the current state commit. After owner approval, repeat with `--refresh --state <commit>` to publish an ordinary child commit. Existing rows are never dropped or weakened. A day with two different items that may both have been sent stops the refresh for a person to settle.

## Integration contract

- Use DigestArchive.read_delivered_identities with canonical IDs mapped to original source items before snapshot selection. It combines legacy top-paper matches with newly delivered canonical IDs. An item carrying only the collected evidence URL also matches the legacy Hugging Face or changelog entry ID. An event with an uncertain delivery is excluded too, because it may have arrived. Abort on read failure. An empty persisted ledger or a confirmed audit delivery without a matching delivered day and canonical ID blocks selection. Replay missing batches or reconcile the ledger under operator review before resuming. Never treat unavailable history as empty.
- Add `event_fingerprint`, built by `archive_print` in `src/event_match.py`, to the delivered or uncertain candidate only. It holds the title, two hashes and at most 192 hashed words of the public article, never its text. `DigestArchive.read_delivered_copies` then finds the same story at another address with the rule used inside the pool. Combine its result with the delivered identities. Rows without a fingerprint, including every legacy row, cannot reveal copies.
- Supply the pinned Chicago day, run metadata and only public candidate metadata. Use the preparation evidence revision as the candidate ID, separate from the canonical event ID. The winning candidate’s canonical URL must match the brief’s primary source after [URL normalization](../src/grounding.py). The archive checks the revision and URL together before staging and publication. Monthly candidates_archive/YYYY-MM.jsonl files are created on demand. Keep credentials, raw evidence and private URLs out of every field. The caller owns source verification and grounding. Delivered history requires the prepared sections, domain, provenance, evidence revision and a matching audited payload hash.
- Stage the immutable terminal bundle with src.archive_batch.enqueue_day. Use a distinct stable namespace per environment and repository and the same trusted remote for replay. Persist the source inputs until enqueue succeeds. Delivery and enqueue are separate operations. Recover missing work from durable terminal state before enabling new sends.
- Run replay_day for outstanding dates, including past dates. Redis NX keeps pending data without expiry. One leased Git commit updates the files. Concurrent changes cause up to three attempts. Confirmation uses compare-and-set with a 14-day receipt. On timeout, retry the identical batch. Never send from recovery. On conflicting evidence, retain the pending data and investigate.
- A skipped day records a reason and pool size. It can also record which sources were read. A missed day, when no attempt could have arrived, records `missed_reason` in the ledger only, because it is not an abstention. Ambiguous delivery records audit evidence without a brief or abstention. Stop for manual reconciliation of an ambiguous attempt. The daily writer does not rewrite terminal outcomes. Resolve all pending work before using the archive alone for exclusion.

## Redis readiness

Confirm the actual endpoint binding, headroom, eviction settings, durability and recovery expectations before cutover. Check [billing limits](https://upstash.com/docs/redis/overall/billing) and [durability](https://upstash.com/docs/redis/features/durability) against the active plan. Include unconfirmed backlog and receipt sizes in measurements. Provider metadata and successful delivery logs alone cannot establish isolation or failover safety.

Follow the [shadow runbook](SHADOW_RUNBOOK.md) with a separate verified endpoint and scoped credentials. Keep the probe disabled without isolation and approval. Never use the production endpoint for rehearsal.
