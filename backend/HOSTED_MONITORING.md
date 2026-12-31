# Production monitoring

`python -m app.hosted.monitoring` looks at production once, says what changed
and exits. It only runs when something schedules it (see below), and it sends
nothing unless started with `--deliver email`.

```bash
PYTHONPATH=.:backend python -m app.hosted.monitoring --state /data/monitor.json
```

## What it watches

| Concern | Finding keys | Rule |
| --- | --- | --- |
| Missing or failed runs | `collection.missing` `.failed` `.stuck` | no success for 3 h; latest import failed; an import left running over 1 h |
| Runtime | `collection.slow` | the last two imports started over 40 min after their `:17` slot (usual 13–34) |
| Silent loss of rows | `collection.volume` | a run received under half the usual rows |
| Abnormal growth | `collection.surge` `.flood` | a run received over twice the usual rows, or stored over 500 and ten times the usual new postings (alerts may burst) |
| Stale active matches | `matches.closed_job` | matches still active an hour after their posting closed |
| Source coverage | `coverage.source.*`, `coverage.adapter.*`, `coverage.widespread` | a source that used to deliver is suspect, failing or unattempted; three or more of one adapter are one incident; 15% of all is another |
| Provider failing in part | `coverage.failure_rate.*` | five or more sources of one adapter, and a fifth of its attempts, failed in the last two collections that tried that adapter; sources already reported above are not counted |
| Silent zero rows | `coverage.never_delivered`, `.never_succeeded` | a week of empty successes, or of attempts with none succeeding |
| Notification worker | `notifications.overdue` `.lease` | a batch 15 min past due, or held by an expired lease |
| Delivery failures | `notifications.undelivered` `.attempts` | failed or uncertain batches and attempts in 24 h |
| Email quota | `notifications.quota` | alerts are waiting for the provider's daily or monthly quota. Silent until the worker records quota refusals (the quota change); before that a refused send appears under delivery failures |
| Alert burst | `notifications.burst` | one import created over 40 alerts in the last day, which is how repeated postings showed on 2026-12-25 |
| Repeat alerts | `notifications.repeat` | in 24 h, an alert for a page and posting number the same user was already alerted about, on another row: duplication, however small the volume |
| Unexpected suppression | `suppression.missing_item` | a new opening matched an eligible user, was not held for an unconfirmed US place, and has no notification item |
| Locks and deadlocks | `database.deadlocks` `.blocked` `.idle_transaction` `.unreachable` | any new deadlock; a lock wait over 60 s; a transaction idle over 30 min |
| Database size | `database.growth` | 30% in about a week |
| Connection pressure | `database.connections` | client connections over 70% of `max_connections` (critical over 90%) |
| Memory | `memory.peak` | collector over 7.5 GB once, or 7.0 GB median of three (needs a Railway token) |
| Spend | `spend.level.<period start>` | accrued $10; accrued or projected $12 warning, $13.50 critical (needs a Railway token) |
| The monitor itself | `monitor.gap` `.check_failed_*` `.state_reset` | it did not run for 90 min; a check could not run; its state was unreadable |

Employers marked `collection_suspended` are left out of the coverage rows.

## Spend

Four numbers, reported on every look as `HOSTED-MONITOR kind=spend`:

- **accrued**: what this billing period has cost so far (the provider's figure);
- **projected**: accrued plus the last seven days' daily rate for the days left
  in the period (computed here);
- **headroom**: the $15 hard limit minus accrued, with the days until it at the
  current rate when the projection passes it;
- **provider estimate**: Railway's own period estimate, shown for comparison
  only, because it has read far below the spend actually running.

The calculation (usage times list prices, projected from the last seven days)
was checked against earlier invoices. A warning about a *projected* $10 would
fire every period, so $10 is announced only once the money is spent. One
incident per billing period, escalated as it rises, withdrawn only $0.50 below
its threshold, and reminded daily only when critical.

## How it speaks

One digest per look. A problem is announced when it starts, when it grows by a
quarter (at least three), once a day while a critical one stays open, and after
two clean looks that it is over. `--ack KEY` or `HOSTED_MONITOR_ACKNOWLEDGED`
stops the daily reminder. A check
that could not run never closes what it opened. Nothing counts as said until
delivery succeeds, and nothing is dropped before it has been said, even if it
has cleared by then; an escalation that could not be delivered is retried at its
worst severity. Messages carry counts and source keys, never user data.

A provider's failure rate that returns within a day of recovering is treated as
one intermittent problem: it is said once more, only a higher peak is news after
that, and it is over after a full quiet day.

Recovery is only claimed for what was seen to recover. A problem stays open while
any of its sources is still in some finding, however they are grouped by then,
and while its check did not run or saw nothing: a provider's failure rate is
not over until enough of its sources were tried again. A source that is suspended is
closed without a message. Only one look runs at a time, by a lock beside the
state file.

State is one JSON file outside the database (at most 200 closed incidents, a
month of daily size samples), so a database outage can still be reported.

## Where to run it

Figures are estimates from list prices, not a bill. A look took about 1.5 s and
80 MB locally.

| Option | Monthly cost | Notes |
| --- | --- | --- |
| **Railway cron service (recommended)** | under $0.10 | private database network; runs without any laptop; shares Railway's fate, so pair it with a heartbeat |
| Cron on the owner's computer | $0 | only while it is on; needs database access from outside; not recommended |
| Hosted monitoring product | depends on plan | cannot see the database without exposing it; useful only as the heartbeat receiver |
| GitHub Actions schedule | free tier | would need a public database path and the database password in GitHub |

A look takes about a second, so 48 a day should cost a few cents a month at
most, plus a state file of a few kilobytes on a volume billed by use.

### Service settings

| Setting | Value |
| --- | --- |
| Name, source | `hosted-monitor`, this repository, the branch the other services deploy |
| Start command | `PYTHONPATH=.:backend python -m app.hosted.monitoring` |
| Cron schedule | `*/30 * * * *` |
| Restart policy | never (the next run is the retry) |
| Volume | mounted at `/data` |
| Variables | see Activation |
| Public networking, healthcheck | none |

An alert email that fails is sent again unchanged, under the same key, for 23
hours, and nothing newer is emailed until it goes; a provider that had accepted
it does not deliver it twice.

Incidents persist in that one file. Losing it is safe: the next look reports
`monitor.state_reset` and everything still wrong. Back it up only if its history
matters. Alert email uses the same Resend quota as job alerts, at most a few a
day.

**Heartbeat.** A free receiver outside Railway is enough: Healthchecks.io's free
plan allows 20 checks (read 2026-12-23). Create one check with a 30-minute
period and 30-minute grace, and set its ping URL as
`HOSTED_MONITOR_HEARTBEAT_URL`. It needs an account, which is the owner's step.

A monitor cannot report its own death. `HOSTED_MONITOR_HEARTBEAT_URL` is
fetched after each completed look, whether it prints or emails; a receiver elsewhere raises the alarm when
the fetches stop. That needs an account, so it is unset. Until then, `--check-stale
HOURS` exits 1 when the state file is old or unreadable, or when deliveries have
been failing for that long. It only reads the state file.

Free platform alerts worth enabling regardless: Railway's usage soft-limit
email, and its deployment failure emails.

## Activation (needs the owner's authorization)

The code has to be on `product-mvp` first (a pull request with both checks).
Then, in the production Railway project:

0. **Create its database role.** The monitor must not use the database owner's
   URL. Signed in as the owner, with a new random password in
   `HOSTED_MONITOR_DB_PASSWORD`:

   `PYTHONPATH=.:backend python -m app.hosted.monitoring.reader_role`

   It creates `findsooner_monitor`, which can read the posting and collection
   tables and the few account and notification columns the checks use (no
   address, password hash or session), and can write nothing. Running it again
   resets the password and the rights; do that after a check starts reading a
   new column, or the check reports that it could not run.

1. **Create the service.** New service from this repository, name
   `hosted-monitor`, branch `product-mvp`. Set these before its first deployment:
   - Start command `PYTHONPATH=.:backend python -m app.hosted.monitoring`. It
     must be set: without it `railpack.json` starts the web server.
   - Cron schedule `*/30 * * * *`, restart policy "Never".
   - No pre-deploy command (only the web service migrates), no domain, no
     healthcheck, root directory left empty.
2. **Attach a volume** to it, mounted at `/data`.
3. **Set variables.** Printing needs only the database and the state file:

   | Name | Value |
   | --- | --- |
   | `HOSTED_MONITOR_DB_PASSWORD` | the role's password (a secret) |
   | `DATABASE_URL` | `postgresql://findsooner_monitor:${{HOSTED_MONITOR_DB_PASSWORD}}@${{Postgres.RAILWAY_PRIVATE_DOMAIN}}:5432/${{Postgres.PGDATABASE}}` |
   | `HOSTED_MONITOR_STATE` | `/data/monitor.json` |

   Email also needs these, set when step 5 is taken:

   | Name | Value |
   | --- | --- |
   | `HOSTED_RESEND_API_KEY` | `${{hosted-notifications.HOSTED_RESEND_API_KEY}}` |
   | `HOSTED_RESEND_FROM_EMAIL` | `${{hosted-notifications.HOSTED_RESEND_FROM_EMAIL}}` |
   | `HOSTED_MONITOR_ALERT_TO` | the address that should receive alerts (typed in the dashboard) |

4. **Print only for a few days.** Each run logs one `kind=summary` line, and
   `status=ok` with `checks=` listing collection and coverage is the sign that it
   reads production. To stop the daily reminder for a problem already known,
   add its key to `HOSTED_MONITOR_ACKNOWLEDGED` (comma separated), and remove
   it once resolved, or it stays quiet when it next recurs.
5. **Turn email on** by appending `--deliver email` to the start command.
6. **Heartbeat (when an account exists).** In Healthchecks.io create one check,
   period 30 minutes, grace 30 minutes, email integration on. Put its ping URL
   in `HOSTED_MONITOR_HEARTBEAT_URL` in the dashboard (treat it as a secret).
   The check should turn "up" after the next run; its "send test notification"
   button confirms the alarm reaches you.
7. **Optional, later:** `HOSTED_MONITOR_RAILWAY_TOKEN`, with
   `HOSTED_MONITOR_COLLECTOR_SERVICE_ID` for memory and
   `HOSTED_MONITOR_RAILWAY_WORKSPACE_ID` for spend. Billing is read from the
   workspace, which needs an account or workspace token; such a token can do far
   more than read, so start without it. Railway's own soft-limit email covers
   the simplest case meanwhile.

**Rollback:** delete the `hosted-monitor` service and its volume, then
`DROP OWNED BY findsooner_monitor; DROP ROLE findsooner_monitor;`. Nothing else
depends on them and the monitor writes nothing to the database.

The other services cannot host it as well: a monitor inside the collector or the
notification worker stops when the thing it watches stops, the web service has
no disk for its state, and keeping the state in PostgreSQL would need a
migration and would hide a database outage.

## Before a heartbeat account exists

Deploy it anyway. Every check above works without one, and Railway's deployment
failure emails cover a run that crashes or exits 2. The one gap is silence: a
schedule that stops, or Railway being down, is noticed only when the monitor
next runs (`monitor.gap`).

## At activation

The first look with `--deliver email` sends everything still open in one
message, including what earlier print-only looks had logged: printing is not
telling. A problem listed in `HOSTED_MONITOR_ACKNOWLEDGED` is left out, so
list the known ones first. Acknowledge later ones the same way.

## Limits

- Errors raised inside the web or notification services are not visible from
  the database. Failed imports and deliveries are; for the rest rely on
  Railway's deployment failure emails and the logs.
- A source counts as failing only after a day without success; the failure-rate
  rule covers a provider that refuses part of its requests.
- Worker health is inferred from overdue work, so a dead worker with nothing due
  is not noticed until something is.
- Runtime is measured up to the start of import, on the `:17` two-hour
  schedule; change `Limits` if the schedule changes.
- Coverage checks need source observations (identity tracking on).
- `suppression.missing_item` expects no suppression. Enforcing the guard would
  need an allowance for it first.
- Its database role is granted column by column; a check that needs more says
  it could not run until the role is provisioned again.
