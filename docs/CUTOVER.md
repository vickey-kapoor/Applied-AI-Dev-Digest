# Go-live and rollback checklist

Use this once to move the daily digest from `daily-news.yml` to the staged pipeline (collect, process, recover, deliver), and to move back if needed. At most one path may be able to send at any time. A missed day is acceptable. A duplicate is not.

**Current state:** this checklist cannot be completed yet. The staged workflows only observe, and no workflow calls the staged sender (`src/fenced_delivery.py`). `daily-news.yml` stays the only sender until every item in section 1 is checked. Merging code or this document does not authorize go-live.

## 1. Gates before go-live

Record a link or commit beside each item. An unchecked item stops the cutover.

### Code

- [ ] A production delivery workflow calls the staged sender from `main` only. It ships disabled, in its own GitHub environment, and has no model credentials.
- [ ] Production stages use a production namespace and store. None of them reads a `SHADOW_*` secret or variable, or the five-day rehearsal window.
- [ ] The delivery window is 07:30 to 08:00 America/Chicago. The backup runs in the same window through the same sender.
- [ ] After a proven non-delivery the backup can try again. After a delivered, ambiguous or unknown attempt it cannot. Tests cover each case.
- [ ] The staged sender and `daily-news.yml` use the same Redis database, so both compete for the same `digest:claim:<date>` key. A test shows only one of them can win a date.
- [ ] Coverage of one event from several sources counts as one event, both within a day and against past deliveries.
- [ ] A day that passes 08:00 without a send is recorded as missed.
- [ ] Model usage is recorded for each run, and an approved spending limit stops further calls.
- [ ] Tests and deterministic evaluations pass on the exact commit going live.

### Sources

- [ ] The approved source list is written down and matches the production registry. Any source the current sender reads that is being dropped is named and accepted.
- [ ] A non-sending run on GitHub Actions confirms every source, including the GitHub release listings, which need a read-only token.
- [ ] Each listing's newest post is compared with the live page. A successful fetch does not prove the listing is current.
- [ ] A non-sending preparation run on the full source list has been reviewed for selection, accuracy and length.

### Records

- [ ] Every past send is present in `data/digests.json`. Missing records are repaired first.
- [ ] The archive is migrated and verified using [DIGEST_ARCHIVE.md](DIGEST_ARCHIVE.md), up to the point of switching readers.
- [ ] No past date has an unresolved delivery attempt or pending archive batch.

### Platform

- [ ] Redis ownership, plan limits, free memory, eviction policy and persistence are confirmed in the provider dashboard. Eviction must be off, because losing a claim or intent removes the duplicate protection.
- [ ] The external scheduler has a known owner, a credential limited to dispatching workflows, and a recorded expiry date. It follows America/Chicago through daylight saving changes.
- [ ] The external scheduler dispatches every stage. GitHub's own schedule has run hours late here and cannot meet a morning window.
- [ ] Someone is available from 07:15 to 08:15 Central on the first three mornings.

### Approval

- [ ] The owner has approved go-live in writing, naming the commit, the first delivery date, the source list and the monthly spending limit.

## 2. Cutover

Start after today's noon digest has finished, so the new path's first date is tomorrow.

1. Confirm today's outcome in the `daily-news.yml` run and in `data/digests.json`. If it is ambiguous or unrecorded, stop and resolve it.
2. Stop the external scheduler from dispatching `daily-news.yml`.
3. Disable the old sender: `gh workflow disable daily-news.yml`.
4. Check for runs that already started. Disabling does not stop them, and a run can hold for up to three hours before sending. Wait until each of these lists nothing:

   ```bash
   gh run list --workflow daily-news.yml --status in_progress
   gh run list --workflow daily-news.yml --status queued
   gh run list --workflow daily-news.yml --status waiting
   ```

5. Repeat the archive comparison with `data/digests.json`, because today's digest was added after the preview. Then switch readers and writers to the archive.
6. Set `PHASE4_SHADOW_ENABLED` to `false`, so rehearsal reports cannot be mistaken for production.
7. Enable the production collect, process and recover workflows. Leave delivery disabled.
8. Check that collection completes and that no stage holds a credential it should not have.
9. Confirm the old sender is still disabled with `gh workflow list --all`. Only then enable production delivery and its scheduler entries.

If any step fails before step 9, leave delivery disabled and use section 4.

## 3. First mornings

| Central time | Check |
|---|---|
| 05:00 to 06:30 | Every source is accounted for. The day is `ready`, or `skipped` with a reason. |
| 07:15 | The prepared brief matches its primary source. If not, disable delivery. |
| 07:30 | At most one message arrives. The run reports delivered, skipped or a named refusal. |
| 07:45 | The backup sends nothing if the day is already settled. |
| 08:00 | No further sends. A day without a send is recorded as missed or skipped. |
| After 08:00 | The archive has the day's record, and no batch is pending. |

Keep `daily-news.yml` in the repository, disabled, for 14 days after the first successful delivery. Its secrets must stay valid for that time. Remove it in a separate change.

## 4. Rollback

Roll back for a duplicate, a wrong or unsupported brief, a send outside the window, lost records, or two missed days in a row. One quiet or missed day is not a reason.

1. Disable production delivery first, then its scheduler entries. Wait until it has no running, queued or waiting runs.
2. Work out what happened today from the run log, the Redis claim and intent, and the Telegram chat:

   | Today's state | Action today |
   |---|---|
   | Delivered | Do not send again. |
   | Sending, ambiguous, or unknown | Do not send again, even if the chat looks empty. Investigate. |
   | Proven non-delivery | The old sender may run today, once step 3 is complete. |
   | No claim and no intent | The old sender may run today, once step 3 is complete. |

3. Copy every delivery made by the new path into `data/digests.json` through a reviewed pull request, keeping dates and item identities. The old sender reads only that file, so without this step it can repeat a story. If the history cannot be reconciled, keep both senders off.
4. Confirm the old sender still points to the same Redis database. Do not delete or edit claims to make it run.
5. Re-enable the old sender: `gh workflow enable daily-news.yml`, then restore its scheduler entry. If today must not send, wait until tomorrow. Its hourly schedule becomes active as soon as it is enabled.
6. Watch the next noon run. Confirm one message, one record and a completed push.
7. Keep the new path's Redis records and archive branch for the investigation. Collection may keep running only if it cannot send.

The **force** option on `daily-news.yml` skips the time check. It does not bypass the daily claim, and it is not a recovery tool.

## 5. Record

Keep these with the go-live approval: commit, first delivery date, source list, spending limit, time each sender was disabled or enabled, first three outcomes, and any rollback reason. Leave out credentials, chat identifiers and private URLs.
