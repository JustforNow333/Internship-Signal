# Hosted product analytics

First-party, privacy-conscious usage analytics and a private owner dashboard.
No third-party service, tracking pixel, email-open tracking or rewritten link.

## Architecture

```
browser ──POST /api/activity──▶ FastAPI ──▶ hosted_analytics_events
product routes ──after commit (background task)──▶ hosted_analytics_events
owner ──GET /api/admin/*──▶ FastAPI ──▶ read-only aggregates over
        product tables (authoritative) + analytics tables
```

- Only the web service records. The scheduled collection also deletes expired
  events. Notification delivery and the monitor are unchanged.
- Instrumentation is **off unless `HOSTED_ANALYTICS=on`** on the web service.
- A failed analytics write is logged as its exception type and ignored. It
  never changes a product response.

### Sources of truth (not duplicated)

| Fact | Source |
| --- | --- |
| Registered, verified | `hosted_users` |
| Followed and paused companies | `hosted_user_company_watches` |
| Matches; saved, dismissed, applied | `hosted_user_job_matches` |
| Alert emails and items | `hosted_notification_batches` / `_items` / `_attempts` |
| Unsupported employer requests | `hosted_unsupported_company_requests` |
| Collection and coverage | `hosted_job_import_runs`, `hosted_source_observations` |

### New tables (revision `20261231_0017`, additive)

`hosted_analytics_subjects`, one per account: a random code (`FS-7KQ2M`), the
test-account flag and the first time of `onboarding_started`,
`onboarding_completed`, `first_interaction` and `first_apply_click`.

`hosted_analytics_events`: `user_id`, `event_type`, server `occurred_at`,
optional `job_id`, `company_id` and a short `detail` from a fixed list.
`job_id` is deliberately not a foreign key: checking one locks the job row, and
an import holds every listed row until it commits.

Recording runs after the response, and the request gives its database
connection back first, so it never holds one while waiting for another.

Both cascade from `hosted_users`, so deleting an account removes its events and
its code.

`hosted_analytics_recording`: when recording was switched on and off, noted as
the web service starts. Switching off always closes the open span, a process
being replaced does not reopen one closed after it started, and expiry cuts these
times at the same age as the events. If the database is failing while recording
is switched off, a process being replaced could still leave a span open, so check
this table afterwards. It holds no account data. Events alone cannot tell "did nothing" from "was not being recorded".

### Events

| Event | Recorded by | `detail` |
| --- | --- | --- |
| `visit` | browser: signed-in app opened, or returned to after 30 min | |
| `onboarding_started` | browser: setup shown to an account watching nothing (once) | |
| `onboarding_completed` | server: first time saved preferences and a non-empty watchlist both persist | |
| `company_followed` / `unfollowed` / `paused` / `resumed` | server: watchlist diff | |
| `job_viewed` | browser: job detail drawer opened | |
| `apply_clicked` | browser: employer link clicked | `card`, `drawer`, `drawer_source`, `drawer_sticky`, `preview` |
| `job_saved` / `unsaved` / `dismissed` / `restored` / `applied` / `unapplied` | server: state actually changed | |
| `preferences_changed` | server: matching preferences changed | categories changed, never values |
| `alert_frequency_changed` | server | new frequency |
| `alerts_paused` / `alerts_resumed` | server: global pause changed | |
| `company_requested` | server | |

The browser may send only `visit`, `onboarding_started`, `job_viewed` and
`apply_clicked`, with at most a match id (ownership checked; the job and company
are derived from it) and a surface. No identity, URL, time or text is accepted.

Duplicates: an unchanged state writes nothing; a repeated `visit` or
`job_viewed` (same job) within 30 minutes, or `apply_clicked` (same job) within
1 minute with the job not opened in between, is dropped; `onboarding_started` is recorded once. Browser events are
capped at 300 per account per 24 hours.

Never counted as activity: collection, reconciliation, notification delivery,
session checks, `/api/me` or any polling.

### Retention and deletion

- Events: deleted after `HOSTED_ANALYTICS_RETENTION_DAYS` (1 to 90, default
  90: the privacy page promises no longer). The web service deletes them when it
  starts and then hourly, and every scheduled collection does too, so this needs
  neither visitors nor, on its own, a running web service. Each pass clears the
  whole backlog in batches of 5,000 (the collection spends 10 seconds at most); a
  failed web pass is retried after a minute. Recording on or off makes no
  difference. `python -m app.hosted.analytics.accounts prune` runs it now. If
  both services are stopped, deletion waits until one runs again.
- Subject rows (code, flag, four first-time stamps): kept while the account
  exists.
- Account deletion removes both at once. Backups keep them until the backup is
  removed.

### Pseudonymous, not anonymous

Each row belongs to one account. The dashboard shows only the random code and
hides names, addresses, database ids, preferences, employers followed by a
person and the postings a person opened. Anyone with database access can still
join a code to its account, and with a handful of users the owner may recognise
a person from behaviour alone. Treat the dashboard as personal data.

Posting-level and role-level rankings hide rows reached by fewer than two
accounts, and an employer's views, clicks, saves and applications show only when
two or more accounts did them. Follower counts by employer are shown from one,
because they decide which coverage to repair; with only a few accounts the owner
could work out from them who follows what.

## Definitions

Reporting timezone: `America/New_York` (`HOSTED_ANALYTICS_TIMEZONE`). A day runs
midnight to midnight there. Ranges include today; "last 7 days" is today and the
six days before; a custom range covers at most 366 days. The previous period is
the same number of days just before.

Percentages are shown only when the denominator is at least 5; counts always.

### What was watched

When recording was on comes from the switch itself
(`hosted_analytics_recording`), not from the events, and is cut off where events
are no longer kept. A window is **watched** when all of it up to now lies inside
one such span. One rule follows everywhere:

- A count of nothing is reported only for a watched window. Otherwise it is a
  dash, never zero. A count above zero from a partly watched window is a minimum.
- A range with anything unwatched is "partly recorded" and is not compared with
  the previous period.
- A day, week or account enters a rate only if all of the time it needs was
  watched. **Lifetime** figures (came back after signup day, never engaged,
  active one day only, time to first interaction) take only accounts watched
  from the moment of registration to now, or to when recording stopped.

With recording off, these are as of the day it stopped, and the page says so.

Two limits. Turning recording off and on again removes every account registered
before the gap from the lifetime figures, and older days and weeks that touch the
gap from retention. A write that fails while recording is on (logged
`outcome=skipped`) cannot be detected from these records.

### Terms

- **Activity**: any event above. **Active day**: a day with activity.
- **Session**: activity with no gap over 30 minutes, counted within the range.
- **Completed onboarding**: recorded `onboarding_completed`, or preferences
  saved and a watchlist held now (no date), since setup can finish while nothing
  is recording it.
- **Interacted with a job**: viewed, clicked, saved, dismissed or marked applied.

### Overview

| Metric | Definition | Available |
| --- | --- | --- |
| Registered, verified, completed setup, paused | counts now | all history (deleted accounts are gone) |
| New signups | accounts created in the range | all history |
| DAU / WAU / MAU | accounts active in the 1, 7 or 30 days ending on the range's last day | from recording |
| Active users | accounts active in the range | from recording |
| Returning users | active in the range on a day after the signup day | from recording |
| Matches generated, users who got one | matches by `matched_at`; distinct accounts | all history |
| Job detail views, application clicks | events in the range | from recording |
| Jobs saved / marked applied | still saved or applied, by when it was set; not compared with the previous period | current state |
| Alert emails accepted | batches `sent`, by `sent_at`; **not** delivery | all history |
| Funnel | accounts registered in the range: registered, verified, completed setup, got a match, interacted, clicked or marked applied; each step also needs the ones above | views and clicks from recording |

### Users

One row per account, by code. Active days, sessions, views and clicks cover the
range (with active days against the previous period); companies followed,
matches, saved, dismissed, applied and emails accepted are current totals.

### Retention and conversion

Retention covers all accounts whatever range is chosen.

| Metric | Definition (of accounts …) | Available |
| --- | --- | --- |
| Day 1 / 7 / 30 | registered on day *s*, where day *s+N* is over and was all recorded: active on day *s+N* | from recording |
| Signup week cohorts | grouped by Monday-start signup week (last 12); week *k* is days 7k-6 to 7k, counted once that window is over and fully recorded | from recording |
| Came back after signup day | watched since registration, registered before today: any later active day | from recording |
| Got matches, never engaged | watched since registration, first match at least a day old while recording: no interaction | from recording |
| Active one day only | watched since registration, first active day a week or more ago: exactly one active day | from recording |
| Time to first match | all: first `matched_at` minus registration, median and bands | all history |
| Time to first interaction | watched since registration: first interaction minus registration | from recording |
| View to application click | (account, posting) pairs viewed in the range: clicked at or after the first of those views, in the range. Other clicked pairs (straight from a card, or viewed only before the range) are counted separately. In a partly recorded range the share reflects recorded activity only and may be incomplete: missing views or clicks can move it either way | from recording |
| Active users who saved or applied | active in the range: saved or marked applied in the range | from recording |

### Employers and jobs

| Ranking | Definition | Available |
| --- | --- | --- |
| Most followed | watchlists now, with paused | current |
| Weak coverage | followed employers that are delayed or only partly read (the site's seven-day rule) or have no direct source | current |
| Followed, never matched | followers with no match from that employer | all history |
| Requested | distinct accounts per requested name, ignoring case; anything containing `@` is shown as "[address removed]" | all history |
| Role categories | saved preferences now; withheld under 2 accounts | current |
| Employers by matches and engagement | matches, users matched, views, clicks, saves, applied in the range; the last four only when two or more accounts did them | views and clicks from recording |
| Viewed / clicked postings | distinct accounts in the range; withheld under 2 | from recording |
| Saved / dismissed postings | still saved or dismissed, set in the range; withheld under 2 | current state |

### Notifications

| Metric | Definition | Available |
| --- | --- | --- |
| Accepted | batches `sent` by `sent_at`: the provider took it. **Not** delivery | all history |
| Failed / uncertain / cancelled | by last change / cancellation time | all history |
| Queued, queue age | pending or processing now; age of the oldest due | current |
| Jobs in emails, recipients, opening vs catch-up | items and batches accepted in the range | all history |
| Location alerts released / held | confirmed in the range / held within 7 days and unconfirmed | all history |
| Frequency distribution, paused now | preferences now | current |
| Paused in range | `alerts_paused` plus changes to "off" | from recording |
| Discovery to acceptance | item `sent_at` minus job `first_seen_at`, opening alerts only, median and 9th decile by frequency | all history |
| Delivery, bounces, opens, email clicks | not collected | **unavailable** |

### System health

Covers every account; never filtered. Collection runs by start day; "slot to
finished import" is the delay from the two-hour `:17` slot plus the import time
(the monitor's assumption, `monitoring.checks.Limits`). Source counts are of the
latest run that recorded sources; problems are
`coverage_report.standing_states` other than trusted. Last monitor run
(kept on the monitor's volume) and duplicate suppressions (logged only) are
**unavailable**.

Test and owner accounts are excluded from every account metric unless "include
test accounts" is chosen.

## Performance and cost

Measured 2027-01-01 on a developer laptop (local PostgreSQL, one API process)
with invented data: per account, 600 events, 60 matches and 40 alert emails over
90 days, plus 36,000 source observations. Production hardware differs.

| Median for a 90-day range | 10 users | 100 users | 1,000 users |
|---|---|---|---|
| Overview | 22 ms | 94 ms | 830 ms |
| Users | 16 ms | 73 ms | 682 ms |
| One user | 14 ms | 17 ms | 38 ms |
| Retention | 17 ms | 102 ms | 825 ms |
| Employers and jobs | 130 ms | 170 ms | 646 ms |
| Notifications | 15 ms | 29 ms | 162 ms |
| System health | 326 ms | 326 ms | 343 ms |

- **Student requests:** saving a job takes 8 to 9 ms with recording off and about
  10 ms with it on, with the write after the response. Reporting an event takes
  6 ms. Collection and alert delivery load no analytics code.
- **Storage:** about 260 bytes an event with indexes. Assuming 10 events per
  user per day: 5 MB at 20 users, 23 MB at 100 and 230 MB at 1,000. Each database
  backup grows with it.
- **Cleanup:** the web service deletes expired events when it starts and every
  hour, and every scheduled collection does too, in batches of 5,000 until none
  are left (a collection spends at most 10 seconds on it).
- **Cost:** at Railway's published volume rate ($0.15 per GB-month), 230 MB is
  under $0.04 a month. Event writes at 1,000 users are about a minute of one
  process a day. No new service, worker or subscription. Expected total: under
  $0.10 a month even at 1,000 users, if the event-rate assumption holds.
- The dashboard does not poll or cache; a tab queries when opened. Well past
  1,000 users, cache the overview and retention results for a few minutes.

## Delivery events from Resend (assessed, not built)

Today "accepted by the provider" is all that is known. Resend's webhooks could
add delivery, delay, bounce, spam-complaint and suppression events. Checked
against Resend's documentation and pricing page on 2026-12-31:

- One signed webhook endpoint is included on the free plan, with all events and
  no listed fee.
- It needs a public `POST` route that answers 200. Signatures arrive in the
  `svix-id`, `svix-timestamp` and `svix-signature` headers and must be verified
  over the raw body (the `svix` library does it).
- Delivery is at least once and unordered: deduplicate on `svix-id`. Failed
  calls are retried for about 27 hours; an endpoint that keeps failing is
  disabled and the team is emailed.

What building it would take:

1. Link events to sends. The mailer currently discards the send response and
   sends no tags. Either add a `tags` entry with the batch id to the send, or
   store the returned email id. Resend's pages do not say that the event's
   `data.email_id` equals the send response's id, so a tag is safer.
2. An additive table: event id (unique), batch (cascading delete), type, time.
   Nothing else from the payload, which also carries the address.
3. The route, exempt from the browser origin and CSRF checks, with the body
   size limit, a signature check that fails closed, and its own tests.
4. Owner configuration: create the webhook in Resend, set its signing secret on
   the web service.
5. A privacy page update: delivery status of your alert emails.

Rolling back such a release means removing the webhook in Resend first.

Opens and clicks are a separate, per-domain Resend setting and stay off: they
are the tracking this dashboard deliberately does without.

## Owner access

Stage 2 adds the dashboard; stage 1 only records.

- `HOSTED_OWNER_USER_ID`: one account id. Unset, malformed or more than one:
  nobody is the owner. The account must be verified and active. Email strings
  are never compared.
- The session must be newer than `HOSTED_OWNER_SESSION_MAX_AGE_HOURS`
  (default 12); older sessions are told to sign in again.
- Signed out: 401. Anyone else: 404, as for a missing page.
- Every `/api/admin/*` route is a `GET` that changes no product data, and every
  API response is `Cache-Control: no-store`.

Recommendation: before more people get access to anything here, add a second
factor (TOTP) for the owner. The 12-hour limit only bounds a stolen cookie.

## Configuration procedure

Run on the web service (`railway ssh`), which already has the database URL. The
address is typed at a prompt, so it reaches neither shell history nor logs.

```bash
python -m app.hosted.analytics.accounts owner-id    # prints your account id
python -m app.hosted.analytics.accounts exclude     # prompts for an address
python -m app.hosted.analytics.accounts list        # codes, flags, dates only
python -m app.hosted.analytics.accounts include FS-XXXXX
```

Set `HOSTED_OWNER_USER_ID` to the printed id. The owner account is always
treated as a test account; exclude every other test account explicitly. Nothing
is inferred from aliases, domains or inactivity.

## Rollout and rollback

1. Back up the database. Deploy with `HOSTED_ANALYTICS` unset. The pre-deploy
   step applies the additive revision (5 s lock timeout); nothing is recorded.
2. Exclude every test account (see above), before anything is recorded.
3. Set `HOSTED_ANALYTICS=on` on the web service only.
4. From stage 2, for the dashboard: set `HOSTED_OWNER_USER_ID`, sign in again,
   open `/admin`.

The privacy page ships with stage 1 and is dated 2026-12-31: move the date to
the day it is deployed.

Check after each step: sign-in, saving a job and an application link still work,
and the web logs show no `HOSTED-ANALYTICS outcome=skipped` lines.

To back out, least first. Never downgrade the database in production.

- **Stop recording:** unset `HOSTED_ANALYTICS`. Expiry and deletion continue.
- **Close the dashboard:** unset `HOSTED_OWNER_USER_ID`.
- **Return to an earlier stage:** merge `rollback/task026-r2-to-stage2` or
  `rollback/task026-r2-to-stage1`. Later stages add no revision, so nothing else
  is needed.
- **Remove analytics entirely:** merge `rollback/task026-r2-remove`. Redeploying
  the release from before stage 1 instead fails at pre-deploy, because that code
  does not know the revision. The rollback keeps the revision, the models,
  account deletion and the 90-day expiry.

Use a merge commit, not a squash, for releases and rollbacks. Only one rollback
merge may be in effect: to go further back, revert it (`git revert -m 1`) and
then merge the other rollback branch, since merging a second one on top of the
first conflicts. After a rollback, merging a stage branch again changes nothing:
bring the code back by reverting the rollback merge.
