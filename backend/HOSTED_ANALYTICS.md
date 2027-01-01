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
accounts.

## Definitions

Reporting timezone: `America/New_York` (`HOSTED_ANALYTICS_TIMEZONE`). A day runs
midnight to midnight there. Ranges include today; "last 7 days" is today and the
six days before. The previous period is the same number of days just before.

### What was watched

When recording was on comes from the switch itself
(`hosted_analytics_recording`), not from the events, and is cut off where events
are no longer kept. A window is **watched** when all of it up to now lies inside
one such span. A count of nothing is reported only for a watched window;
otherwise it is a dash, never zero. A count above zero from a partly watched
window is a minimum. A range with anything unwatched is "partly recorded" and is
not compared with the previous period. A write that fails while recording is on
(logged `outcome=skipped`) cannot be detected from these records.


- **Activity**: any event above. **Active day**: a day with activity.
- **Session**: activity with no gap over 30 minutes.
- **Active users**: accounts with activity in the day, 7 days or 30 days ending
  on the range's last day (DAU, WAU, MAU).
- **Returning**: active in the range on a day after the registration day.
- **Completed onboarding**: recorded `onboarding_completed`, or preferences
  saved and a watchlist held now (no date).
- **Interacted with a job**: viewed, clicked, saved, dismissed or marked applied.
- **Day N retention**: of accounts registered on day *s* with day *s+N* fully
  past and recorded, the share active on day *s+N*.
- **Week k retention**: active on any of days 7k-6 to 7k after registration,
  among accounts for which those days are fully past.
- **Interacted once, never returned**: exactly one active day, 7 or more days ago.
- **View to click**: of (account, posting) pairs viewed in the range, the share
  also clicked in the range. Card clicks without a view are counted separately.
- Percentages are shown only when the denominator is at least 5; counts always.

### Metric dictionary

"All history" means it is read from product tables. "From recording" means
nothing exists before `HOSTED_ANALYTICS=on`, and at most 90 days are kept. The
dashboard shows such a figure as unavailable, never as zero.

| Metric | Definition | Available |
| --- | --- | --- |
| Registered / new signups | accounts by creation time | all history (deleted accounts are gone) |
| Verified | `email_verified_at` set | all history |
| Completed onboarding | above | derived for old accounts |
| Onboarding started | first `onboarding_started` | from recording |
| DAU / WAU / MAU, returning, sessions, active days | above | from recording |
| Matches generated | matches by `matched_at` | all history |
| Users receiving matches | distinct accounts of those | all history |
| Job detail views, application clicks | events | from recording |
| Saved jobs | still saved, by `saved_at` | all history, current state |
| Marked applied | still applied, by `applied_at` | all history, current state |
| Alert emails accepted | batches `sent` by `sent_at`; provider acceptance, not delivery | all history |
| Notifications paused | global pause or frequency `paused`, now | current only |
| Funnel | registration cohort of the range; each stage also needs every earlier one | views and clicks from recording |
| Time to first match | first `matched_at` minus registration | all history |
| Time to first interaction | first interaction minus registration | accounts registered since recording |
| Day N / week k, view to click | above | from recording |
| Discovery to acceptance | item `sent_at` minus job `first_seen_at`, import alerts | all history |
| Collection time | import finish minus its scheduled 2-hour `:17` slot | all history |
| Source states | latest observations and `coverage_report.standing_states` | current |
| Delivery, opens, email clicks | not collected | **unavailable** |
| Monitor runs | kept on the monitor's own volume | **unavailable here** |
| Duplicate suppressions | logged only, never stored | **unavailable** |

Test and owner accounts are excluded from every account metric unless "include
test accounts" is chosen. System health is operational and covers everything.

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
