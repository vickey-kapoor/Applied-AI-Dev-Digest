# Go-live and rollback checklist

Use this to move the daily digest from the noon sender (`daily-news.yml`) to the 07:30 pipeline (`morning.yml`), and to move back if needed. At most one path may be able to send at any time. A missed day is acceptable. A duplicate is not.

Merging code or this document does not authorize go-live. The noon sender stays selected until every item in section 1 is checked and the owner approves.

## The switch

The repository variable `DIGEST_ACTIVE_SENDER` selects who may act. GitHub fixes its value when a job starts, so a new value never stops a running job.

| Value | Noon sender | Morning stages | Archive stage |
|---|---|---|---|
| Unset or `legacy` | on | off | off |
| `morning` | off | on | on |
| `paused` | off | off | on |
| Anything else | off | off | off |

Both senders also compete for one Redis claim per date, so a mistake with the switch still cannot send twice on one day.

## 1. Gates before go-live

Record a link or commit beside each item. An unchecked item stops the cutover.

### Code and sources

- [ ] `python -m pytest` and the deterministic evaluations pass on the exact commit going live.
- [ ] The source list in `morning_adapters()` is accepted. Any source the noon sender reads that is being dropped is named and accepted.
- [ ] Trial mornings have confirmed every source, and the newest post in each listing matches the live page. A successful fetch does not prove a listing is current.
- [ ] The trial briefs have been reviewed for selection, accuracy and length.

### Records

- [ ] Every past send is in `data/digests.json`, and no staged noon record is outstanding.
- [ ] `digest-state` has been brought up to date from GitHub Actions. Run **Refresh the records branch** (`refresh-records.yml`) once without input to preview, then again with the `state` commit it printed. It must end with `refreshed`. That also proves that the morning jobs can save, because they use the same permission. `up_to_date` wrote nothing and proves nothing. [DIGEST_ARCHIVE.md](DIGEST_ARCHIVE.md) describes the refresh.
- [ ] `python -m src.morning_status --day <date>` exits with 0 for yesterday and today.

### Platform

- [ ] Both paths use the same Redis database. Its owner, free memory and persistence are confirmed, and eviction is off, because losing a claim removes the duplicate protection.
- [ ] `DIGEST_DAILY_MODEL_BUDGET_USD` and `DIGEST_MONTHLY_MODEL_BUDGET_USD` hold the approved amounts. Without both, nothing is prepared.
- [ ] The external scheduler has a known owner, a credential limited to dispatching workflows, and a recorded expiry date. It follows America/Chicago through daylight saving changes. GitHub's own schedule has run hours late and cannot meet a morning window.
- [ ] Scheduler entries for `morning.yml` exist and are disabled: `collect` every four hours from 00:00 and at 04:30, `prepare` at 05:00, `recover` at 06:30, `deliver` at 07:30 and 07:45, `archive` at 08:15.
- [ ] A check at 07:10 runs from another clock than the external scheduler, such as a Claude scheduled task. It runs `python3 -m src.morning_watch`. If the result has an `alert`, it sends that text with the **Alert the owner** workflow.
- [ ] Someone is available from 07:15 to 08:15 Central on the first three mornings.

### Approval

- [ ] The owner has approved go-live in writing, naming the commit, the first delivery date, the source list and the monthly spending limit.

## Trial mornings

A trial prepares the brief the 07:30 digest would have sent, while the noon sender keeps working. `morning-trial.yml` uses the rehearsal database, holds no Telegram credential and has read-only repository access. It cannot send, claim a day or write the archive.

- It makes paid model calls, so the owner approves the trial first. It needs the same two spending variables, unchanged. A trial can spend at most the daily limit in a day and $1.50 in a month.
- Trials and the live morning digest stay within $7 a month together. They record spending in different databases, so `src/trial_share.py` gives trials $1.50 and leaves the live digest the rest, in December 2026 and January 2027 only. Trials are refused in later months, when the live digest has the whole limit.
- Never switch senders between 05:00 and 07:30. A trial and a live preparation on one morning could each use the daily limit. After 07:30 neither can start a paid preparation.
- Set the repository variable `DIGEST_MORNING_TRIAL` to `on`. Dispatch `collect` at the times above from the evening before, `prepare` at 05:00 and `recover` at 06:30. `prepare` refuses to run outside 05:00 to 06:30.
- The *Run the stage* log shows the report, its cost and the brief. The repository is public, so the log is public too.
- `not_the_rehearsal_store` means that the database lacks the marker described in [SHADOW_RUNBOOK.md](SHADOW_RUNBOOK.md) or that the secret differs.
- Delete the variable when the trial ends. Selecting the morning sender also stops it.

A trial does not know about its own earlier briefs, because nobody received them. The same story can win on two trial days if the noon digest never sent it.

## 2. Cutover

Start after today's noon digest has finished and its record is on `main`. The first morning date is tomorrow.

1. Confirm today's outcome in the run and in `data/digests.json`. If it is ambiguous or unrecorded, stop and resolve it.
2. Set `DIGEST_ACTIVE_SENDER` to `paused`, and disable the noon entry in the external scheduler. Do not delete it.
3. Wait until no *Daily Applied AI Dev Digest* run is in progress, queued or waiting. A run that started earlier keeps the old value and can hold for up to three hours before sending.
4. Run **Refresh the records branch** once more, preview and publish, so `digest-state` holds today's record. If it cannot publish, stop: the morning jobs could not save either.
5. Set `DIGEST_ACTIVE_SENDER` to `morning`, and enable the scheduler entries.
6. Check the first collection run. Each source is listed with its status.

If any step fails, set the switch to `paused` and use section 4.

## 3. First mornings

| Central time | Check |
|---|---|
| 05:00 to 06:30 | Every source is accounted for. The day is `ready`, or `skipped` with a reason. |
| 07:10 | The independent check found that the 06:30 recovery succeeded. |
| 07:15 | The prepared brief matches its primary source. If not, set the switch to `paused` before 07:30. |
| 07:30 | At most one message arrives. The run reports delivered, skipped or a named refusal. |
| 07:45 | The backup sends nothing if the day is already settled. |
| 08:00 | No further sends. A day without a send is recorded as missed or skipped. |
| After 08:15 | `python -m src.morning_status` exits with 0. |

A delivery run that fails, or that ends with the day missed or unclear, sends an alert to the digest's Telegram chat. So does a failed 06:30 recovery, through `morning-recover-alert.yml`. Neither can report a run that never started. The 07:10 check covers the recovery, but check the 08:00 row yourself.

A failed stage prints a `Cause:` line for each error beside its report: the type, any HTTP status, and the lines of code it came from. Error messages are left out, because the log is public.

Delivery runs the commit that prepared the brief, so a merge after 05:00 cannot change or block it. A fix merged that morning therefore reaches delivery only the next day. To stop a bad brief, set the switch to `paused`.

Keep `daily-news.yml` for 14 days after the first successful delivery. Its secrets must stay valid for that time. Remove it in a separate change.

## 4. Rollback

Roll back for a duplicate, a wrong or unsupported brief, a send outside the window, lost records, or two missed days in a row. One quiet or missed day is not a reason.

1. Set `DIGEST_ACTIVE_SENDER` to `paused`, then disable the morning scheduler entries. Wait until no morning run is in progress, queued or waiting.
2. Work out what happened today with `python -m src.morning_status`, the run log and the Telegram chat:

   | Today's state | Action today |
   |---|---|
   | Delivered | Do not send again. |
   | Sending, ambiguous, or unknown | Do not send again, even if the chat looks empty. Investigate. |
   | Proven non-delivery, or no claim and no intent | The noon sender may run today, once step 4 is complete. |

3. Dispatch `morning.yml` with stage `archive` until it succeeds. It cannot send.
4. Copy the morning deliveries into the noon sender's ledger with `python -m src.rollback_ledger` and a reviewed pull request. The noon sender reads only that file, so without this step it can repeat a story. If the command refuses or a day is uncertain, stay on `paused` until a person has settled it.
5. Confirm the noon sender still points to the same Redis database. Do not delete or edit claims to make it run.
6. Set `DIGEST_ACTIVE_SENDER` to `legacy`, then enable the noon scheduler entry. If today must not send, wait until tomorrow.
7. Watch the next noon run. Confirm one message and one record on `main`.
8. Keep the morning Redis records and `digest-state` for the investigation.

The **force** option on `daily-news.yml` skips the time check. It does not bypass the daily claim, and it is not a recovery tool.

## 5. Record

Keep these with the go-live approval: commit, first delivery date, source list, spending limit, time of each switch change, first three outcomes, and any rollback reason. Leave out credentials, chat identifiers and private URLs.
