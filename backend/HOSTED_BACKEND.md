# Hosted backend through Phase 3A

Phase 1 adds persistent multi-user accounts, preferences, company watchlists,
verification/reset tokens, and unsupported-company requests. PostgreSQL is the
authoritative datastore. Phase 2A adds central final-job persistence and
idempotent offline snapshot imports. Phase 2B adds durable per-user matching
and authenticated match APIs. Phase 3A adds transactional notification work,
rolling digests, and reliable one-shot hosted SMTP delivery. PostgreSQL remains
separate from watcher SQLite state. Automated watcher execution, scheduled
imports, and worker scheduling remain unimplemented until Phase 3B.

## Storage design

SQLAlchemy 2.x models live in `app/hosted/models.py`; Alembic revisions live in
`alembic/versions`. UUIDs identify users and opaque records. All timestamps are
timezone-aware UTC. Raw session, verification, and reset tokens are returned
only through a cookie or email link; PostgreSQL stores SHA-256 token hashes.
Passwords use Argon2id.

Preference lists use PostgreSQL JSONB because each bounded list belongs to one
user, is replaced as a unit, and is not queried relationally in Phase 1. API
validation enforces supported enum values, uniqueness, list sizes, and string
lengths before persistence. Company watches use normalized rows with a unique
`(user_id, company_id)` key because they are independently paused and replaced
transactionally.

## Hosted jobs and import tracking

Alembic revision `20260802_0002` adds:

- `hosted_jobs`, with a UUID primary key and unique immutable
  `watcher_job_id`. The ID names a company, title and city, so it is a hint and
  not an opening's identity; see
  [Which row a posting updates](#which-row-a-posting-updates).
- `hosted_job_import_runs`, with one unique SHA-256 `source_fingerprint`,
  nonnegative outcome counters, and checked
  `running`/`succeeded`/`failed` completion state.
- `hosted_job_import_attempts`, linked to its source run by a cascading foreign
  key and unique `(import_run_id, attempt_number)`. This preserves failed-attempt
  history when an operator explicitly retries a source.

Posting text uses PostgreSQL `TEXT`; bounded public provenance uses JSONB.
Only an allowlist of adapter type, direct/backstop type, public requisition ID,
the source's own posting scope (tenant or site), merged public adapter labels
and alternate posting pages is retained. Watcher `extra` objects, source
URLs, credentials, headers, health data, alumni data, and raw payloads are never
copied into provenance.

`first_seen_at` and `created_at` are set only on first hosted insertion.
`last_seen_at` and `updated_at` advance on every later observation, including an
otherwise unchanged job. `closed_at` records the first observed open-to-closed
transition, remains stable across repeated closed observations, clears on
reopen, and is set again if the reopened posting later closes. An observation
older than the stored `last_seen_at` is rejected transactionally rather than
rewinding lifecycle state.

Company names resolve through the same watcher-derived canonical names and
aliases used by `GET /api/companies`, including the watcher's corporate-suffix
normalization; unsupported or unselectable companies are skipped. Before role
mapping, the hosted mapper classifies the career level (see
[Career levels](#career-levels)) and stores only `internship`,
`new_grad_junior`, and `senior_plus` jobs; `mid_level` and `unknown` jobs are
skipped as `career_level_mid_level` and `career_level_unknown`. It still maps
closed jobs so existing hosted jobs can transition to closed. Watcher role
classifications are converted in one hosted mapper; `invalid_role` therefore
means a job of a stored career level could not be safely mapped. The broad
`other_engineering` role stays internship-only, because the role classifier is
still tuned for internships. Recognized relative Workday
posting labels such as `Posted Yesterday` are retained as an unknown
`posting_date` rather than guessed or treated as malformed. Malformed isolated
jobs are skipped with bounded reason codes, while a malformed final-job
collection fails the import.

The mapper also keeps the existing classifier's `student_eligibility` verdict
from each final job as a bounded `hosted_jobs.student_eligibility` object (see
[Education eligibility](#education-eligibility)). It is part of the mapped
business values, so a re-import that changes the verdict updates it through the
ordinary change detection; job identity, lifecycle, and dedupe are unchanged.

Structural final-job failures remain a broad `invalid_final_jobs` CLI error.
Operator failure records append only an allowlisted structural subreason and
never posting data or source identifiers.

### Which row a posting updates

An import looks among the rows of the posting's ID family
(`hosted/row_ownership.py`) and writes into one only on **positive proof** that
it is the same opening:

- an ID both name: a requisition or posting ID in both URLs, or an employer
  source's own ID within one tenant or site;
- the same posting page;
- an identity tracking recorded for that row (requisition or list listing ID)
  that the row's present content can still be;
- or, when neither side has any ID or posting page, the same company, title and
  complete location (there is nothing else to tell them apart by).

A contradiction (two requisition numbers, two posting pages of one site, two
separately posted places) always wins. The one exception: a list that keeps a
listing ID may change its link, but never across an ID contradiction or two
places with none in common.

**What a sighting leaves out stays.** A later sighting of a row replaces what it
states and keeps what it omits: the source's own ID (with its adapter and scope,
for a sighting by the same adapter; the scope alone when the same adapter repeats
the same number without it, however it now spaces or capitalizes the number),
the posting page, and a merged copy's iCIMS number. What comes back takes the
room of other places and pages, so a row's provenance still fits its 4,096
bytes. So a surviving link cannot erase the evidence that would expose a
different opening next time. Finding neither proof nor contradiction
is **not** a match: the posting gets its own row, under a suffixed ID, so it
cannot rewrite another opening, inherit a user's saved, dismissed or applied
state, or go unannounced. The new row holds that posting's own evidence, so the
next sighting matches it instead of adding another.

The cost is deliberate: a posting whose evidence changes beyond recognition (a
move to a new domain or ATS, a job list linking a different site, a sighting that
lost its link) can appear twice and alert twice. The
`HOSTED-JOB-OWNERSHIP ... unproven=N` summary counts such inserts.

A limit nothing in the evidence can remove: a row that never held a source
number is matched by its page alone, so a different opening later reported on
that same page takes the row over. That is the same event as a job-list copy
first, then the employer's own number, which must match. It needs a sighting
whose own number differs from the number its page names, and a numbered row is
never taken over this way.

A source's own ID is scoped by the tenant or board of its page
(`workday:<tenant>`, `greenhouse:<board>`), else by the site of its page (the
host with a leading `www`, `careers` or `jobs` label dropped; a landing or
search page is not a posting page of that site), and by `source_scope` when the
source states one. A scope only one side states is ignored only where a board
or posting page already places the number. Equal numbers in
two scopes are two openings, in collection dedupe as in the importer.

What stored evidence cannot decide, and what happens then:

- Two openings of one company, title and place, neither with an ID nor a
  posting page, are one row.
- Two sightings with the same source ID and adapter and no differing
  `source_scope`, both without a link or both showing the same site's landing
  page, are treated as one.
- A source ID the importer does not store (anything but letters, digits and
  `_.:-`) on a posting with no page leaves its row looking unidentified.
- A list that keeps a listing ID while linking somewhere else is believed to
  mean the same opening, unless IDs or places contradict.
- A sighting with no ID, on a page that two rows show, updates one of them; the
  page cannot say which. Neither row's ID changes.
- A company moved to another adapter numbers its openings anew: a sighting by the
  new adapter without an ID does not keep the old adapter's number.
- Greenhouse, Lever, Ashby, SmartRecruiters and Workable posting IDs are taken
  to be unique across that vendor's boards when two links name the same one.
- What a row showed before an earlier release overwrote it, and what a sent
  alert said, are not stored.
- Collection, before import, still folds a sighting with no ID and no posting
  page into a same-titled posting at the same place; it carries nothing that
  could keep it apart.

#### Rolling back to a release without this rule

Releases up to `e153c88f` find a row by `watcher_job_id` alone, so **any import
they run can overwrite one opening's row, and with it users' saved and applied
states, with another**. No migration separates the releases and the old web and
delivery code read the newer rows unchanged, so the order is:

1. Pause every import entry point: the `hosted-collection` cron (change its
   schedule; never clear it) and any operator run of
   `python -m app.hosted.import_snapshot` or `collect_and_import`. Nothing else
   writes job rows.
2. Wait until no import is running:
   `SELECT count(*) FROM hosted_job_import_runs WHERE status = 'running';`
3. Redeploy the earlier release to every service, still with collection paused.
4. Keep it paused until a fixed release is deployed; then resume.

While paused no new openings arrive; the site and already queued alerts keep
working. An import that did run under the old release is not undone by rolling
forward: restore the affected rows from a backup taken before the rollback.

### Identity and source-evidence shadow tracking

Alembic revision `20261011_0008` adds `hosted_job_identities`,
`hosted_source_observations`, and five `hosted_jobs` lifecycle columns. They
are written only when `HOSTED_IDENTITY_SHADOW_ENABLED` is explicitly true;
unset, blank, false, or any unrecognized value leaves the import path exactly
as before, and it never reads or writes these structures.

When enabled, a separate transaction after each successful import records:

- each job's strong identities: the source-scoped requisition key (a native
  requisition ID and a different URL-derived one are both kept), the
  posting-specific URL, and a GitHub listing ID scoped to its feed. Company,
  title, and location are never an identity, and a URL shared by distinct
  requisitions is not one either. An identity two jobs claim in one import is
  not written, and an identity another job already owns keeps its owner;
- `hosted_jobs.source_key` (a backstop never takes it from a direct-source job)
  and `hosted_jobs.last_direct_seen_at`, never moved backwards or past the
  import time;
- one `hosted_source_observations` row per source attempt. Missing or
  contradictory completeness is stored as unknown (`NULL`), never complete.

It also compares the job the recorded identities would select with the job the
legacy `watcher_job_id` path selected, and reports agreement, disagreement,
and conflicts as counts in bounded `HOSTED-IDENTITY-SHADOW` lines. Nothing is
applied: job IDs, business values, open/closed state, `updated_at`, matches,
and notification work are unchanged. A shadow failure rolls back only the
shadow transaction and prints `HOSTED-IDENTITY-SHADOW status=failed`; the
committed import still succeeds. Shadow work locks job rows with `SKIP LOCKED`,
so it never waits for a concurrent import.

### Analysis only where the mapper needs it

Most collected rows are full-time postings the hosted catalog never stores
because their title gives no stored career stage. The importer dedupes and
assigns IDs over every row, then analyzes and caches only the rows the job
mapper could store: `job_mapper.requires_analysis` runs the mapper's own
row-level checks, so the rule cannot drift from it. Skipped rows stay in the
collection with every collected field, and are counted and skipped for the
same reason as before. Industry and role are decided after analysis, never by
this filter. The `HOSTED-TIMING kind=cache` line adds `prefiltered=N`; `rows`
counts analyzed rows only. `HOSTED_ANALYSIS_PREFILTER=off` analyzes every row.

### Source coverage and observation retention

These read `hosted_source_observations`, so they see nothing new while identity
shadow tracking is off.

A result is **suspect** when it claims a full inventory that the source's own
history contradicts: empty after the source ever returned rows, or under 30% of
its 14-day mean of full results when that mean is at least 10. A suspect result
never confirms that a posting is gone and never keeps a source or listing
healthy. It closes and deletes nothing. The notification guard is the one
exception, on purpose: it still counts a suspect result as an absence, because
an absence only stops an alert being withheld and applying the rule there would
withhold more.

After each import the collector prints one `HOSTED-COVERAGE kind=summary` line
and a `kind=change` line only when a source (or three or more of one adapter)
starts or stops being `suspect_empty`, `suspect_collapse`, `failing` or
`unattempted`, compared with the previous collection. One suspect result is
never counted as trusted; it is counted as `unconfirmed` and announced only if
repeated. A report failure never fails the run. To list every source that is
not currently trusted, including one not collected for up to 30 days:

```bash
python -m app.hosted.coverage_report
```

A board that was already empty before recording began cannot be detected, and a
genuinely emptied board is reported as suspect until it has rows again.

Observation retention is manual. It counts unless `--apply` is given, keeps at
least 35 days (90 by default) measured from the newest observation, plus each
source's last row with postings and every backstop-feed row:

```bash
python -m app.hosted.observation_retention --keep-days 90
```

Deleting does not return space to the operating system; freed pages are reused.
Export the table before the first `--apply` if older history should be kept.

### Suspending a source

`collection_suspended` in `watcher/watchlist.yml` stops every request to one
employer's own source. The value records why: `terms_prohibit_automation`,
`terms_require_permission` (written permission is needed to copy content),
`terms_unverified` (nobody has read the site's terms) or `robots_disallow` (the
collection path is disallowed). The source is recorded as unattempted, so its
stored jobs are neither closed nor called recovered, and they age into "stale".
The catalog shows the employer as backstop coverage; job-list feeds still cover
it. The run line reports `sources_suspended=N`. Lift it by deleting the line;
keep `talentbrew_listing: sitemap` so a disallowed search path is never used
again.

robots.txt permission is not permission to reuse content. Read a site's terms
before adding or restoring a source.

### Resting a source that keeps failing

With `HOSTED_FAILING_SOURCE_REST=on` (off by default), a direct source whose
last six attempts all failed is attempted again only about every 12 hours. In
between it is recorded as not attempted, exactly like a suspended or held one:
nothing is requested, nothing stored is closed or called recovered, and the run
line reports `sources_resting=N`. One successful attempt ends the rest, so a
recovered source can be picked up to 12 hours late. The history comes from the
source observations, so it needs identity shadow tracking. If the history cannot
be read, every source is collected.

### Guarded identity resolution

`HOSTED_IDENTITY_RESOLUTION_ENABLED` (off unless explicitly true, parsed like
the shadow flag) lets an import update the existing job a posting's strong
identities name instead of inserting another copy when its `watcher_job_id`
churns (collision suffixes, retitles, location edits). It is enforced only
when `HOSTED_IDENTITY_SHADOW_ENABLED` is also true; set it on every process
that imports, never on some only.

The resolver uses only identity ownership recorded before the import, and
never title, location, or description. A row resolves to job X only when all
of its owned identities belong to X, X is not its legacy target, and every
guard passes: no identity of the row is claimed by another row in the batch,
none was rejected or unscoped, its native and URL-derived requisitions do not
disagree within one provider scope, X owns its primary identity (the native
requisition when present, so a URL never overrides one), X is open and not
superseded, X owns at most one requisition per provider scope and none that
the row contradicts, X owns no requisition unless the row carries one (a
backstop sighting of a direct job excepted), and no other row in the batch
resolves to X or carries X's `watcher_job_id`. An enforced import also requires
X to pass the importer's own proof that the posting may be written into it
([Which row a posting updates](#which-row-a-posting-updates)); the resolver
chooses among proven rows and never writes past that rule
(`reject_target_unproven`). Anything else takes ordinary placement.

A resolved row goes through the ordinary update branch for X, including
backstop-over-direct precedence and its verified-closure rule. X keeps its
`id` and `watcher_job_id`, so its matches and notification items stay
attached and no new alert is created. The legacy twin, if any, is left
untouched; Phase 3 never merges, deletes, supersedes, closes, or reopens
historical duplicates. An enforced import first takes
`pg_advisory_xact_lock(hashtextextended('hosted-job-import', 0))`, waiting at
most 300 seconds before failing with `hosted_import_lock_unavailable` (retry
with `--retry-failed`). It locks candidate targets and writes identity
ownership in the same transaction, so decisions, job updates, and ownership
commit or roll back together. Ownership is never reassigned.

With shadow tracking on and resolution off, the shadow pass computes the same
decisions read-only and the import transaction is unchanged. Every import with
shadow tracking prints one bounded line of counts:

```text
HOSTED-IDENTITY-RESOLVE mode=shadow status=ok rows=... would_resolve=...
resolved=0 agree=... unowned=... no_strong_identity=... fallback=...
reject_<reason>=... legacy_requisition_mismatch=...
legacy_requisition_collision=... legacy_requisition_stale_same_posting=...
legacy_requisition_unowned_replacement=... legacy_requisition_uncertain=...
legacy_requisition_mismatch_updated=... legacy_requisition_collision_updated=...
```

(shown wrapped; it is one line). `mode=enforced` reports applied decisions
(`resolved` is `would_resolve` less `reject_target_unproven`; shadow mode does
not apply that last check). `legacy_requisition_mismatch` counts rows
whose legacy target (the job their `watcher_job_id` names) owns a requisition
the row does not carry, in a provider scope where the row carries one. It
counts a state observed in this import, usually one an earlier import left,
whether or not the row then resolves elsewhere. Four classes partition it,
using only identity ownership recorded before the import:

- `collision`: another job owns the row's requisition in that scope, and the
  target owns none of the row's: the legacy ID names two distinct postings.
- `stale_same_posting`: the target already held the row's requisition when
  every key the row lacks was first recorded, and the target's own URLs derive
  those keys. The target is on its own posting and only stale URL-derived keys
  remain.
- `unowned_replacement`: no other job owns the row's requisition, and the
  target did not hold it before the keys the row lacks. A different
  requisition took over the legacy ID; a repost and a distinct posting look
  the same here.
- `uncertain`: anything else, such as a row whose requisitions name both the
  target and another job, an older held requisition beside a lacking key no
  owned URL derives, or provider scopes that classify differently.

`legacy_requisition_mismatch_updated` counts mismatched rows whose legacy
update changed the target's stored values in this import, and
`legacy_requisition_collision_updated` the collisions among them: overwrites
performed now, not ones observed again. A resolved row updates another job and
never counts. A diagnostic failure prints `status=failed` and changes nothing
else. Unsetting the variable returns the next import to the legacy path with
no data repair.

## Per-user matching

Alembic revision `20260803_0003` adds `hosted_user_job_matches`, with one
historical row per `(user_id, job_id)`. Import reconciliation creates and
refreshes matches inside the job-import transaction. Preference and watchlist
changes reconcile the affected user's existing jobs but never delete match
history. `matched_at` is the first match, `last_matched_at` is the latest
meaningful match observation, and `no_longer_matches_at` records inactive
history. Saving and dismissing are independent user actions.

Matching is deterministic and requires a watched, unpaused company, open job,
selected role, selected career level, compatible location/remote preference,
and, for internships only, a compatible internship season. Jobs of any other
career level are never season-filtered and carry no season reason. The stored
reason list is ordered company, role, `career_level_selected`, location, then
season, and uses a bounded allowlist. It contains no descriptions,
raw preferences, source metadata, scores, resumes, or generated ranking data.

Authenticated endpoints are `GET /api/matches`, `GET /api/matches/{id}`, and
`PATCH /api/matches/{id}`. Every lookup is ownership-scoped; another user's ID
returns the ordinary not-found response.

`GET /api/match-explanation` takes exactly one of `company_id` or `role` (a
catalog company or taxonomy track, else 422) and says why it has no match. It
is read only and counts each open stored posting in scope once, under the first
rule that keeps it out: `role`, `career_level`, `location`, `season`,
`education`, then dismissed, matched, `not_watched`, `paused`, `not_recent`, or
`pending`. A role covers watched, unpaused companies, and names up to three
other companies with recent openings for it (only while recent openings are
included).

Match responses include nullable `saved_at`, `dismissed_at`, and `applied_at`.
`GET /api/matches` accepts `view` = `active` (default: current, undismissed),
`saved`, `dismissed`, `historical`, `applied`, or `all`; any other view is HTTP
400. `view=applied` lists every owned match with `applied_at` set, including
dismissed, closed, and no-longer-matching ones. Every view uses the same
`matched_at DESC, id DESC` order, `limit` (1–100, default 50) and `offset`
(0–10,000) bounds, and `{items, limit, offset, total, has_more}` envelope.

`PATCH /api/matches/{id}` accepts strict-boolean `saved`, `dismissed`, and
`applied` (strings and numbers are rejected), plus optional `applied_at`. At
least one of `saved`, `dismissed`, or `applied` is required. `applied=true`
sets `applied_at` to server time when it is unset and keeps the original date
on repeat marking; `applied=false` clears it. Undo restores the exact date by
sending `applied=true` with the original `applied_at`, which must be a
timezone-aware ISO 8601 datetime string no later than server now. It is
accepted only with `applied=true` and cannot be `null`. Invalid payloads return
HTTP 422 and change nothing. Alembic revision `20261119_0011` adds the nullable
`applied_at` column and the partial index
`ix_hosted_user_job_matches_user_applied`.

**Listing freshness (display only).** Match responses carry
`listing_freshness`, `null` for a closed listing (or if reading it failed),
else `state` (`recent`/`stale`/`unknown`), `seen_at`, `seen_via`
(`employer`/`job_list`/`null`), and `employer_check_degraded`. `recent` means
this posting was collected within 48 hours (collection runs about every two
hours). An employer listing is dated only by the employer source's own
sighting (`last_direct_seen_at`): a job-list row never counts for it, even one
that moved `last_seen_at`, since the two can share only the legacy ID. A
job-list listing is dated by the collection time of the run that last saw it,
so a replayed snapshot keeps its date. `last_seen_at` alone can show a listing
is old, never that it is recent. Coverage is degraded when every recorded
attempt on the listing's current employer source in the last 24 hours failed,
was skipped, or was partial. The evidence is written only while identity
shadow is enabled; without it the answer is `unknown`. At most two extra
queries per page; no writes. Nothing in matching, ranking, notifications,
lifecycle, or import reads it (`app/hosted/listing_freshness.py`).

**No longer listed.** Match responses also carry `no_longer_listed`: the job is
open and its `source_key` has a later successful, complete, non-suspect
observation, twice over (`catch_up.proven_gone`, the rule catch-up already uses
on one). A failed,
partial, unexpectedly empty or unrecorded source proves nothing, however old the
sighting. It is display only and closes nothing; matches, alerts and stored rows
are unchanged. One extra query per page.

**Company suggestions (read only).** `GET /api/company-recommendations`
(`app/hosted/company_recommendations.py`) counts, per chosen role, the distinct
openings (title and place) each unwatched selectable company would match under
the matching rules. "Listed now" needs `catch_up.listing_confirmed`; companies
with none but at least two such postings listed in 90 days are reported apart as
history. Rank weighs the share of the company's early-career postings that are in
the role, and halves a failing source. No model, popularity or user data beyond
the requester's own choices is used.

Saved, Dismissed, and Applied are independent. Applied changes never touch
`saved_at`, `dismissed_at`, `matched_at`, `last_matched_at`,
`no_longer_matches_at`, or reasons, and save/dismiss never touch `applied_at`.
An applied match that is still active and undismissed stays in the active view.
Applied status never creates, cancels, or changes notifications and never
affects matching or reconciliation, which preserve `applied_at`.

### Role tracks (disabled by default)

Professions beyond the nine `role_id` categories (finance, marketing,
non-software engineering, business and consulting) are *tracks*. Their one
definition is `internship_signal/domain/role_taxonomy.json`; the API, mapper and
matching read it and `GET /api/taxonomy` serves it, so the frontend hardcodes no
track. Alembic revision `20261224_0014` adds `role_tracks` (JSONB, default `[]`)
to `hosted_jobs` and `hosted_user_preferences`, adds `legacy_first_seen_at`
and `legacy_first_seen_in_backfill` to `hosted_jobs`, and allows
`role_id = 'expanded'`. The schema release carries the whole revision; an
applied revision is never re-run, so it must not be edited afterwards.

- Legacy `role_id` values are assigned as before, except for the title check below. A row only the new
  taxonomy can place gets `role_id = 'expanded'`, which nobody can select.
- Tracks come from the title alone and the employer's industry is never used.
  A title may carry several tracks; the posting is still stored once. Ambiguous
  titles (Analyst, Associate, Engineer, Operations Intern) get none. A word
  naming the job's function wins over a word naming its team or field
  ("Aerospace Finance Intern" is finance, not aerospace).
- Extra stage wording ("Summer Analyst", "Graduate Program") applies only to
  rows the new tracks alone can place, so no existing user receives more. A
  title naming two stages or a number of years has no stage, and gets no track.
- A user receives a track only after choosing it. Nothing is preselected.

With the taxonomy on, the title has its say over a legacy technical category
(`job_mapper.title_checked_role`): a profession the title names outright or
another engineering discipline decides for every verdict, and a verdict that
rests only on the description (or on "Engineer" plus the body) also needs a
title that agrees, else the posting is `'expanded'`. It places new postings only:
a stored row keeps its category. On the Task 012 labelled set this changed 358 of 1,155 early-career
categories, 11 of them wanted. Turning the variable off restores the old verdicts
for new rows.

Stored rows are protected from the new rules:

- A posting stored under a legacy category is never turned into an `'expanded'`
  one. When an `'expanded'` posting first earns a legacy category, that time is
  kept in `legacy_first_seen_at`: for the category it is first seen then, so
  legacy users are told about it as they would have been; for the tracks it
  keeps the date it was stored.
- A stored track matches only while the current title still names it.
- A source marking a posting inactive closes its `'expanded'` rows (same company
  and address, and the same source ID or title) even when the row would no
  longer be stored.

Families are released one at a time with `HOSTED_ROLE_TRACKS`, a comma-separated
list of family and track ids (`engineering,accounting_audit`). Unset offers every
new track; a list naming nothing known offers none. It limits what is listed, what
can be newly chosen and what matches, never a legacy category. Set it to the same
value on the collection, web and notification services. Postings are tagged
regardless, so releasing a family needs no new collection, and nobody is alerted
until they choose a track.

Leaving a family out of the list **suspends** it: users' stored choices stay
visible and removable, existing matches stay, and nothing from it is sent. Its
queued alerts wait in batches marked `family_suspended`, apart from the rest of
each user's mail, and are sent once it is offered again, unless they have passed
the 14-day limit or the user or employer has since ruled them out (dismissed,
applied, closed, unwatched, paused, opted out, or no longer matching). An email
whose answer was lost is never rebuilt: it waits whole, and is not sent again if
the provider may have forgotten its key. A posting first collected while a
family is off is not matched then, and switching it on sends no alert for it, so
a suspension builds no backlog.

`HOSTED_ROLE_TRACKS_REMOVED` takes the same ids and **removes** them for good:
they are not offered, their matches end when next reconciled, and their queued
alerts are cancelled. Set both variables alike on the collection, web and
notification services, and set a removal before clearing the suspension list.

`HOSTED_ROLE_TAXONOMY=on` enables it, separately per service. First release the
schema on its own (revision `20261224_0014` with a preferences response that
accepts an empty `role_ids`). Then release this code, turn the variable on for
collection (rows are tagged while no user has a track, so nothing is announced),
and then for the web service, which offers the choice.

Two further switches are off unless "on", so that an optional beta leaves people
who follow today's categories as they were:

- `HOSTED_ROLE_TITLE_CHECK` (collection): a newly collected posting whose title
  contradicts a technical verdict is no longer filed under that category. Stored
  rows keep theirs. Release it on its own; it changes what current users get.
- `HOSTED_ROLE_TRACK_EMAILS` (collection and web, which queue alerts): a match
  that only a new track made may be emailed. Off, it appears in the app and is
  never queued, and turning the variable on later does not send it. A match
  through a category the user follows today is emailed as before.

## Openings posted more than 90 days ago

Watching a company shows its matching openings from the last 90 days. Many
employers keep postings open longer: recruiting for a summer often opens in
August. `HOSTED_CATCH_UP_LISTED_DAYS` (web and collection; 91 to 365, unset by
default) also shows an older opening that was posted within that many days, that
the employer's own site listed in the last 48 hours, and that no later complete
collection of that site has left out (failed, partial, unknown and suspiciously
empty collections prove nothing). A job list still carrying it counts for
neither. It reads `last_direct_seen_at`, which only identity shadow tracking
writes, so with tracking off it admits nothing extra.

An older opening is never "new", so no import alerts for it, and the catch-up
email stays at 90 days. Posting and detection dates are unchanged. `/api/taxonomy`
and `/api/match-explanation` report the window as `listed_window_days`, which the
setup and settings wording follows.

A new watch or a preference change applies the window by itself. People already
watching get it from one run of `python -m app.hosted.admit_listed` (a report;
add `--apply` to write), which only inserts matches: it changes no existing row
and queues nothing. Turning the variable off hides nothing already matched.

Turning the variable off, or rolling back, moves no row stored as `'expanded'`
into a legacy category: it may have been kept out of one by the title check, and
moving it back would announce it as new.

Rollback, smallest first:

1. Unset the variable (web first). No new role can be chosen and no new posting
   is tagged. Chosen roles stay visible and removable, and postings already
   tagged keep matching them.
2. Redeploy the schema-only release. It reads neither column and `'expanded'`
   matches no preference, so no new role-track alert is queued; choices stay
   stored. It does not process closures of `'expanded'` rows, so first cancel
   what is already queued for them:

   ```sql
   UPDATE hosted_notification_items i
      SET status = 'cancelled', cancellation_reason = 'match_inactive',
          cancelled_at = now(), updated_at = now()
     FROM hosted_user_job_matches m JOIN hosted_jobs j ON j.id = m.job_id
    WHERE i.user_job_match_id = m.id AND i.status = 'pending'
      AND j.role_id = 'expanded';
   ```

   Do not go further back: an older release cannot run its pre-deploy migration
   against this database and fails to load a user who has only new roles.

Downgrading below `20261224_0014` locks both tables and refuses while any
posting or preference uses a track.

To change the rules, edit the JSON, add cases to
`backend/tests/test_hosted_role_tracks.py`, and measure on saved titles that
were not used while editing. Adding a track needs no migration.

From this release on, a stored posting keeps its category while its title does:
a re-import with a different analysis or release does not move it (and so does
not announce it again). A changed title is classified afresh.

### Career levels

Alembic revision `20260926_0007` adds `hosted_jobs.career_level` (NOT NULL,
checked against `internship`, `new_grad_junior`, `mid_level`, `senior_plus`,
`unknown`, and deliberately without a server default so every insert must be
classified), `hosted_jobs.first_seen_in_backfill`, and
`hosted_user_preferences.career_levels` (JSONB, default `["internship"]`). It
replaces `ix_hosted_jobs_company_id` with
`ix_hosted_jobs_company_career_level_role (company_id, career_level, role_id)`,
whose leading column serves every per-company lookup the old index did. Every
existing job and user backfills to internship: all hosted rows were admitted by
the internship-only gate, which a read-only production check confirmed predates
every import run.

`app.hosted.career_level.classify_career_level` is a pure, title-only
classifier; descriptions, requirements, years of experience, and ATS metadata
never change its result. It keeps the watcher internship/co-op semantics, maps
explicit new-grad, entry-level, junior, `Engineer I`, and associate-engineer
titles to `new_grad_junior`, and senior, staff, principal, distinguished,
fellow, and tech/lead-engineer titles to `senior_plus`. `Engineer II` and the
`Senior Associate`/`Principal Associate` ladder are `mid_level`. Management
titles, `III`/`IV`/`V`, `L`-levels, generic titles such as `Software Engineer`,
and contradictory titles such as `2026 New Grad Software Engineer Intern` are
`unknown`. Precision wins over recall.

A second set of wording fills gaps that rule leaves: a dated graduating cohort
(`2027 Grads`, `Software Engineer Graduate - 2027 Start`, `Graduate Software
Engineer`, `Campus Full Time 2027`, `Graduate Programme`) and first rungs
(`Software Engineer 1`, `Data Analyst I`, `Junior Quantitative Trader`). It does
not read graduate assistantships or admissions, degree requirements, graduate
recruiting or programme staff, talent pools, placements, apprenticeships,
experienced hiring, postdoctoral or MBA programmes, `Engineer 2`, or a level
range. A season stays an internship's (`Software Engineer, Summer 2027 (2028
Grads)`) unless the title says it is when a full-time hire graduates or starts
(`Summer 2027 Graduates`, `2027 Summer Start`, `Full Time`, `New Grad`); apart
from `New Grad`, that reading needs a title with one season. The one
source field read is the ByteDance/TikTok portal's `recruit_type`: `Intern` is
an internship and `Regular` settles a season. The wording only adds a posting or
moves an internship to new graduate; it never takes one out of the catalog, so
stored rows stay maintained. A posting it alone admits takes a technical
category only when its title names technical work, with or without
`HOSTED_ROLE_TITLE_CHECK`, and other engineering is not filed as software.

Such postings have usually been on the board for weeks, so they are stored as
history: shown, never announced. `HOSTED_STAGE_ALERTS_FROM` (collection,
`YYYY-MM-DD`, UTC) sets the first day on which newly stored ones can alert.
Unset or unreadable keeps them quiet, and a stored posting the wording gives a
new stage is never announced, whatever the date. From the date on:

- A posting with a date alerts like any other: the date says how old it is.
- One with no date but a stated age ("Posted 3 Days Ago", Workday) is held when
  that is over a week, and alerts when it is a week or less.
- One with neither alerts only when its own source has had a whole, believable
  reading since the date, in an earlier collection. Until then everything that
  source brings may be backlog: a partial reading shows nothing about what it
  did not reach. Other sources are unaffected.

The readings are the identity shadow's, so without
`HOSTED_IDENTITY_SHADOW_ENABLED` undated postings of this kind stay quiet. A
board that is never read whole and states no age never alerts on them (most
Workday boards are never read whole, but state an age).

A reading is proof only for the wording that took it. Every observation is
recorded with `source_recovery.ADMISSION_STAMP` in `config_fingerprint`; a
reading without it (before the deployment, or during a rollback) proves
nothing and voids the source's earlier proof until it is read whole again. So
nothing has to be checked by hand, and any date from the deployment on is
safe. Change the stamp whenever the wording widens again.

**Before rolling back** past this wording or the new graduate degree rule,
pause collection, run this once, then redeploy. The earlier code rewrites the
verdicts to none, which would give undergraduate and master's students "new"
matches for postings they were never shown:

```sql
UPDATE hosted_jobs SET recovery_history_at = now()
WHERE career_level = 'new_grad_junior'
  AND student_eligibility->>'exclusion_reason' IS NOT NULL
  AND recovery_history_at IS NULL;
```

Keep the identity shadow on while rolled back: the earlier code's readings are
what void the proof. If it was off, move `HOSTED_STAGE_ALERTS_FROM` to a day
after the redeploy.

Job-list labels claimed recently (`job_mapper._RECENT_LIST_LABELS`) have a
backlog too: a posting listed under one and already over a week old when first
stored is history, by its posting date or else the day the list says it added
it; with neither it is held. A label added later needs an entry there.

Users may select only `internship`, `new_grad_junior`, and `senior_plus`, at
least one and without duplicates. A `PUT /api/preferences` that omits
`career_levels` stores `["internship"]`, so older clients stay internship-only.
The frontend does not expose career stages yet. User reconciliation prefilters
candidate jobs in SQL by watched company, selected career levels, selected
roles, and open status before the pure matcher applies location and season, and
it loads posting text only when a United States location preference needs it.

### Education eligibility

Alembic revision `20261121_0012` adds `hosted_user_preferences.education_level`
and `class_standing` (NOT NULL, server default `not_specified`, checked against
the allowed ids) and nullable JSON `hosted_jobs.student_eligibility`. Existing
accounts read as `not_specified` and keep their match results.

Preferences: `education_level` is `not_specified`, `undergraduate`, `masters`,
or `doctoral`; `class_standing` is `not_specified`, `first_year`, `sophomore`,
`junior`, or `senior`. Both are self-reported only and never inferred from
email, school, graduation dates, or any other signal. Every preferences
response includes both. On `PUT /api/preferences` both are optional: an
omitted field keeps the stored value, so older clients never erase it, except
that when the resulting level is not `undergraduate` and `class_standing` is
omitted, the stored standing becomes `not_specified`. Wrong types, `null`,
unknown ids, or an explicit standing other than `not_specified` with a
non-undergraduate level (including a standing-only update against a stored
non-undergraduate level) are HTTP 422 and change nothing. Changing either
value reconciles the user like the other matching preferences.

Import: the mapper stores `{exclusion_reason, degree_level, evidence_source,
evidence}` (strings or `null`; control characters replaced by spaces; `evidence` at most
300 characters) when the final job's `student_eligibility` is a valid mapping
with a recognized or `null` reason, and NULL otherwise. The classifier reads a
bare `MS` in phrases such as `MS SQL Server` or `MS Office` as a Master's
requirement. Only when the stored verdict is `graduate_only`, the hosted mapper
rewrites `MS` before SQL, Server, Office, Excel, Azure, Teams, Dynamics,
Windows, Access, Exchange, SharePoint, Outlook, or 365 to `Microsoft` in a copy
of the title, requirements, and description and re-runs the existing
classifier on that copy; a genuine Master's requirement in the same posting
still yields `graduate_only`. The shared classifier itself is unchanged, so the
watcher keeps its own behavior.

Matching applies education to jobs whose `career_level` is `internship` (after
the season check) or `new_grad_junior`, and adds no reason codes. Class
standing (`freshman_only`) is read for internships only.

An internship's verdict is the shared classifier's. A new graduate posting's is
`app.hosted.degree_requirements`, because there "graduate" names the hire and a
degree is named without intern wording. It records the lowest degree the
posting accepts, from the title ("(PhD)", "PhD New College Grad", "Master's
University Grad") and from mandatory requirements (the description when a
source has none). These keep it open: a bachelor's named anywhere mandatory
(dotted forms included) or an unqualified "degree in ... or a Master's";
experience offered instead ("or equivalent practical experience", "or 2+ years
of experience") in a sentence naming a degree, or in a bullet starting "or"; a
general offer anywhere ("equivalent experience will be considered"); the degree
said not to be required; preferred or optional wording and sections ("a plus",
"Ways to stand out:"); "Non-PhD" titles; and "Pre-Doctoral". A preferred line's
"or equivalent experience" does not loosen a minimum requirement. "Master's or
PhD" is `graduate_only`. This is pattern matching: a phrasing it does not know
can err either way, and a correction applies at the next collection. A sighting with no text at
all keeps the verdict already read. A classifier verdict from a source's
structured degree fields is kept. Some plain statements are still not read
("PhD, Computer Science"): those postings stay visible. Using the
`exclusion_reason`:

| Education level | Excluded reasons |
| --- | --- |
| `not_specified` | none |
| `undergraduate` | `phd_only`, `graduate_only`; also `freshman_only` when standing is `sophomore`, `junior`, or `senior` |
| `masters` | `phd_only` |
| `doctoral` | none |

Undergraduates with `first_year` or `not_specified` standing keep
`freshman_only` postings. `returning_intern_only` never excludes, because
FindSooner has no employment-history profile to compare it with. A NULL,
malformed, or unknown verdict is unknown and always permissive, and preferred,
mixed, negated, and ambiguous evidence is already eligible in the classifier.
The classifier still reports some mixed postings as restricted ("Master's or
PhD" and "MS/PhD" as `phd_only`, "BS, MS" as `graduate_only`), so a
`phd_only` or `graduate_only` verdict never excludes a level that its stored
`evidence` names (bachelor's/undergraduate terms for `undergraduate`, master's
terms such as MS, MBA or MFE for `masters`). Senior and other career levels are
never filtered by education. Reconciliation only loads
the column; it adds no query scans.

Losing education eligibility behaves like any other lost match: the row is
kept, only `no_longer_matches_at` is stamped, and `saved_at`, `dismissed_at`,
`applied_at`, `matched_at`, and reasons are untouched; regaining eligibility
reactivates the same row. The active view drops ineligible rows, while saved,
dismissed, applied, and historical views keep their documented behavior.
Notification guarantees are unchanged: preference reconciliation never
enqueues, and a re-import that only adds or changes a verdict, or repeats the
same postings, creates no items; genuinely new eligible openings still notify
once.

No backfill command is provided. The next ordinary import repopulates every
posting it observes; rows it does not touch keep NULL and stay permissive.

### Career-stage shadow backfill

The first import that stores non-internship levels discovers many postings that
existed long before FindSooner stored them. They must not alert anyone merely
because they became storable, so that first import is an explicit backfill.
`--career-stage-backfill` stores and reconciles jobs normally, so Matches are
accurate, but creates no notification work at all, records
`source_type = 'hosted_collection_backfill'`, and marks every job it inserts
with `first_seen_in_backfill` so an undated posting never later looks newly
posted. It is never inferred from dates, and it is reusable for any later
controlled catalog expansion or reclassification. A dated posting a backfill
stored more than seven days after its posting date is never announced later
either. Because the backfill is
silent for every job, an internship first detected during that one run reaches
Matches without an email.

Run it exactly once, as the first hosted collection after this revision is
deployed, by temporarily setting the `hosted-collection` service's start
command to:

```bash
PYTHONPATH=.:backend python -m app.hosted.collect_and_import --career-stage-backfill
```

After that run succeeds, restore the ordinary start command:

```bash
PYTHONPATH=.:backend python -m app.hosted.collect_and_import
```

Inspect the shadow run with read-only SQL before exposing career stages:

```sql
SELECT source_type, status, jobs_received, jobs_inserted, jobs_skipped,
       matches_created
FROM hosted_job_import_runs ORDER BY started_at DESC LIMIT 5;

SELECT career_level, role_id, count(*) FROM hosted_jobs
GROUP BY career_level, role_id ORDER BY career_level, role_id;
```

The run's `HOSTED-JOB-IMPORT-SKIPS` line reports `career_level_mid_level` and
`career_level_unknown` counts. An operator snapshot replay accepts the same
flag: `python -m app.hosted.import_snapshot --snapshot <file>
--career-stage-backfill`.

### Recovering boards

A direct board with no believable whole reading in the last seven days, unless it
has been delivering for longer than that without a seven-day gap, is a
**baseline** (`app/hosted/source_recovery.py`); so is one a newly configured
adapter reads. Its undated postings are stored like a backfill and never
announced.

A baseline posting whose age is over seven days when read is **history**. Age is
the posting date, or for an undated posting the day it was first stored, counted
in calendar days back from the UTC date of the collection; exactly seven days is
still fresh. The import sets `hosted_jobs.recovery_history_at` (revision
`20261230_0015`) on each, whether the row is new or already stored. History still
matches and still appears on the dashboard, including for users with recent
openings off when it was posted after their watch began; it is never a new
opening, so no later collection, changed title or re-dated posting emails it. A
quietly stored row whose date is learned later, over seven days before it was
first stored, counts as history too. The requested recent-openings digest is not
affected.

A row's ID comes from company, title and city, so a retitled or moved posting
can arrive as a new row. It inherits the mark when it has a history row's
requisition number and either that address, or the same adapter, the same title
or location, and a posting date over seven days back. An undated or freshly
dated row at a new address is
not recognized (stable identity is not enforced). A reused requisition number at
the same address stays quiet, as an unchanged row would. The monitor's
missing-alert check leaves history out.

This needs the identity shadow, which records the history read here. If nothing
at all was recorded for seven days (the collector was stopped), no board is
judged. A board never read whole is a baseline for its first week of deliveries
only; older postings it reaches after that are treated as on any healthy board.

To roll the feature back, revert the code and keep the revision file: an image
that predates the revision cannot run `alembic upgrade head` against it. The
revision waits five seconds for its lock and then fails, leaving the old release
running: pause collection while deploying it.

### Listings that only count their locations

Workday lists some postings as `2 Locations`; only the posting's detail names
them, and detail requests are often refused or not made. Such a posting matches
and is shown, marked "not confirmed". When its address
(`/job/<place>/<title>`) names a first place that is clearly outside the United
States (`watcher.eligibility.primary_location_abroad`) and the listing states no
US location, it is not emailed to someone who asked for the United States, on
import or in a recent-openings digest (`matching.us_location_unconfirmed`).

What states a US location (`watcher.eligibility.us_location_stated`): the
location rule's country evidence; a US city or state name; a state code that is
not also a country code, `NH` or `WA`, beside no listed foreign city; a state
code with a ZIP (not `DE`); and, only where the places settle nothing, a
description sentence about the role that names the country and does not deny
it. A place with a foreign country code (`San Francisco,CRI`) never counts.
Company prose does not count. Eligibility itself is unchanged: none of this
rejects a listing.
Someone with no location preference, or one naming that place, is emailed as
before. An alert already queued is sent: withdrawing it would be permanent, as
a match has one alert item for life. Nothing extra is requested.

**The one later chance** (`location_holds`, revision `20261230_0016`). A match
whose alert was withheld only for this, from someone who would otherwise have
been emailed, records `location_held_at`. The first import that changes its
posting and finds explicit US evidence sets `location_confirmed_at` and decides
once. The alert is queued when the match is still active and not saved, applied
or dismissed; the account may be emailed now; the posting is at most seven days
from its posting date or first discovery, whichever is earlier; and no other row
for the opening (the same page however its link is decorated, or the same
requisition number with the same title or place) already alerted them. It keeps
the user's frequency. One left out of a
digest follows in a digest, if recent openings are still on. Matches stored
without the reason are never alerted late. A description that states the US can
vanish when a later detail request is refused; the alert stays.

The monitor's missing-alert check skips exactly the matches with
`location_held_at`; the revision grants its role that column when the role
exists. Places the location rule already reads as foreign (`China-Lake`, `Panama-City-Beach`) are
held too. Many addresses that add a region or site to a foreign city
(`Pune-Maharashtra`, `CA-ON-Toronto`, `Shanghai-Office`) are emailed, as before.

### Recent openings (`include_recent_openings`)

Alembic revision `20260919_0005` adds `hosted_user_preferences`
`include_recent_openings`, NOT NULL with a `true` server default, so accounts
that predate the migration keep the product default. Signup initializes it
explicitly, and `GET`/`PUT /api/preferences` expose it. A `PUT` that omits the
field is accepted and stores `true`, so clients predating it keep working.

When it is on, a job the platform already collected may be admitted as a *new*
match row for a company the user has just started watching, or after a matching
preference changes, provided its posting is no older than a fixed 90 days.
The window is a product rule, not a setting; it lives in one place as
`match_service.RECENT_OPENING_WINDOW_DAYS`.

Admission for a job with no existing match row:

1. The job must be open and must satisfy every ordinary matching rule —
   watched, unpaused company, selected role, selected career level, compatible
   location/remote, and compatible internship season. The catch-up relaxes
   nothing.
2. `posting_date` is authoritative whenever the source supplied one. A
   `posting_date` on or after the watch's start date is an ordinary post-watch
   opening and is admitted regardless of the setting. Only when `posting_date`
   is absent does `first_seen_at >= watch.created_at` serve as the fallback
   post-watch signal, and never for a job first stored by an explicit backfill
   import (`first_seen_in_backfill`), which was posted before it was stored.
3. Otherwise, with the setting off, no new row is created.
4. Otherwise the 90-day catch-up applies, inclusive at the boundary:
   `posting_date >= (now - 90 days).date()`, or for postings with no date,
   `first_seen_at >= now - 90 days`. A known-but-old `posting_date` is never
   overridden by a newer `first_seen_at`, and no date is ever rewritten or
   invented.

The same gate runs in both `reconcile_user` and `reconcile_jobs`, so a
pre-watch posting cannot become a match merely because a later import edits the
hosted job row.

**Admission is not expiry.** The gate is consulted only when no `UserJobMatch`
exists. Existing rows bypass it entirely and keep following the ordinary rules,
so a match admitted on day 90 is not deactivated when the posting turns 91 days
old. Turning the setting off never removes matches that were already admitted;
turning it on reconciles the watched companies so eligible openings appear
immediately.

Reconciliation never calls `enqueue_import_notifications`, and an import
enqueues import alerts only for genuinely new openings (rule 2): a catch-up
admission was merely discovered late, so it never becomes a "new job" alert.
The one email a catch-up can produce is the separate, explicit
[recent-openings catch-up digest](#recent-openings-catch-up-digest), earned only
by newly watching a company. Preference edits, including turning the setting
on, populate Matches without any email. `matched_at` stays the time the match
was actually made and is never backdated.

`PUT /api/watchlist` applies a transactional diff rather than deleting and
recreating every row, because `UserCompanyWatch.created_at` is the watch-start
boundary the gate reads. An unchanged entry keeps its row and `created_at`; a
pause or resume updates `paused` and `updated_at` only; a removed company's row
is deleted; and re-adding a removed company starts a new watch with a new
`created_at`.

## Durable notifications and delivery

Alembic revision `20260803_0004` adds:

- `hosted_notification_batches`: user/frequency/due state, a deterministic
  Message-ID, attempt count, processing token and 10-minute lease, submission
  marker, terminal timestamps, and a bounded status/error code. Partial indexes
  serve due pending work and expired leases; user history has a separate index.
- `hosted_notification_items`: one lifetime notification per match row, linked
  to its batch and to exactly one provenance: the source import run, or (since
  `20261022_0009`) the catch-up request that queued it. Items are pending,
  sent, or cancelled.
- `hosted_notification_attempts`: unique positive attempt numbers per batch,
  start/completion timestamps, typed outcome, and bounded error code. Recipient
  addresses, message bodies, credentials, and raw provider errors are never
  stored.

Notification creation is part of the successful import transaction. It accepts
only match rows newly inserted by that import when the user is active, verified,
not globally paused, and has `as_detected`, `three_hour`, or `daily` delivery.
The match must be active and undismissed and its job open. Existing matches,
reactivations, job-only updates, preference reconciliation, watchlist changes,
paused users, and repeated succeeded fingerprints do not create import alert
work (newly watching a company may separately earn the one
[catch-up digest](#recent-openings-catch-up-digest)). If
notification persistence fails, the jobs, matches, notification work, and
reported import success roll back together.

Batch windows are deterministic and UTC-based:

- `as_detected`: one user batch per source import run, due immediately.
- `three_hour`: the first item opens a batch due three hours later; later import
  items join it until it is claimed.
- `daily`: the same rolling behavior with a 24-hour delay.

Only an unclaimed pending batch accepts new rolling items. Phase 3A has no user
timezone or preferred delivery-hour fields.

### Recent-openings catch-up digest

Import alerts cover genuinely new openings only. Separately, a user who newly
watches companies while `include_recent_openings` is on is owed **one**
consolidated email of the recent matches that watch admitted: the first-run
"here is what is already open" digest. Alembic revision `20261022_0009` adds:

- `hosted_catch_up_requests`: one row per newly watched company (`user_id`,
  `company_id`, `requested_at`, `status`, `wait_expires_at`, `completed_at`).
  A partial unique index allows one unresolved request per company. Statuses:
  `awaiting_verification` and `awaiting_jobs` (unresolved), then `enqueued`,
  `empty`, `suppressed` (inactive, paused, or setting off when resolved),
  `cancelled` (company removed first), or `expired`.
- `hosted_notification_batches.kind`: `import` (every existing row, through
  the server default) or `catch_up`. A catch-up batch never references an
  import run; import batches keep their original frequency/run rule.
- `hosted_notification_items.source_catch_up_id`, with
  `source_import_run_id` now nullable and a check that exactly one provenance
  is set. No fake import run is ever created.

`PUT /api/watchlist` records a request only for a company that was not on the
watchlist before and is saved unpaused. Unchanged saves, retries, pauses,
resumes, and preference edits record nothing; removing a company cancels its
unresolved request. A request is resolved, in the same transaction, by
`app.hosted.catch_up`:

1. on the watchlist save itself, for a verified account;
2. on `POST /api/auth/verify-email`, for an account that finished onboarding
   first (the request waits durably; an unverified account is never emailed);
3. on the first later non-backfill import that stores jobs for a company the
   catalog did not yet hold. The wait is bounded by `catch_up.JOB_WAIT`
   (7 days), after which the request expires instead of becoming a backlog.

Resolution re-checks the account: inactive, globally paused, `paused`
frequency, or the setting turned off resolve the request as `suppressed`, so
resuming alerts later never resurrects it. Otherwise it queues every match the
request admitted (created at or after `requested_at`, so a re-added company
never resurfaces an earlier watch's matches) that is active, undismissed, open,
still inside the inclusive 90-day window by the same `posting_date` /
`first_seen_at` rule, and never notified before. Items are inserted with
`ON CONFLICT DO NOTHING` on the lifetime `user_job_match_id` key, so a job that
already had an import alert, or any earlier email, is never sent again. With
nothing eligible no batch is created; an empty company that the catalog
already holds resolves as `empty`, otherwise it waits for jobs.

A catch-up presents postings as currently open, so it also requires each one to
be confirmed current (`catch_up.listing_confirmed`). A posting is excluded when
a successful, complete observation of its own source
(`hosted_source_observations` keyed by `hosted_jobs.source_key`) was made after
the posting was last seen, which proves the source no longer lists it. Failed,
incomplete, and unknown-completeness collections never prove that, so a source
outage alone excludes nothing until the posting has gone unseen for
`catch_up.UNCONFIRMED_LISTING_MAX_AGE` (7 days); healthy sources are collected
every few hours, so the bound only binds when completeness cannot be proven.
The delivery worker re-checks the same rule before sending a catch-up batch and
cancels a posting that stopped being confirmed while the digest waited with
`job_unconfirmed`. None of this closes a job or changes matching: an excluded
posting still appears on the dashboard. Import alerts are unaffected, since an
import only notifies postings it has just seen.

Catch-up items for one user join a single pending, never-attempted `catch_up`
batch for their frequency (serialized by a per-user advisory lock), so
activating or adding several companies yields one email. Timing follows the
user's frequency exactly like import alerts: `as_detected` is due immediately
(the next scheduled delivery run, never during the API request), `three_hour`
and `daily` are due three or 24 hours after the first item. Frequency changes
re-home a pending catch-up batch onto a catch-up batch for the new frequency;
pausing cancels it at delivery, and turning the setting off before delivery
cancels it with `recent_openings_disabled`. Request rows are locked
`FOR UPDATE`, so concurrent verification, watchlist saves, and imports resolve
each request once.

The worker renders a catch-up batch with the same digest renderer, privacy
rules, and 25-job display cap, under the subject `Your recent job matches (N)`
and an introduction stating that the roles are from the last 90 days and that
later alerts cover only newly detected openings. Jobs are ordered most recent
first: dated postings by `posting_date`, then undated ones by `first_seen_at`,
with company, title, and item ID tie-breakers. Import alert subjects and
rendering are unchanged.

Deploying `20261022_0009` creates no request rows, so it queues nothing for
existing accounts; they earn a catch-up only by watching a new company. The
downgrade refuses to run while any catch-up batch or item exists rather than
delete notification history.

### Duplicate-notification guard

One posting can be stored as several `hosted_jobs` rows, and each row earns its
own match and lifetime notification item. `app.hosted.notification_guard` stops
the repeat **email**. It does not stop the duplicate **rows**: it never writes a
job, match, identity, or existing notification, and a suppressed match keeps its
row and stays visible. Preventing the rows is identity resolution's job.

The guard runs on both item-creating paths, import alerts and catch-up digests
(`enqueue_import_notifications`, and `enqueue_catch_up_items` reached from
`resolve_user_catch_ups` on email verification and watchlist save, and from
`resolve_import_catch_ups` on import). It compares a new item's job with the jobs
that user already holds a notification for at the same company, and with earlier
candidates of the same evaluation, using only stored fields. It withholds an item
only when strong stored evidence shows it repeats a notification that user was
already **sent** for the same company. This is a conservative decision from current
stored evidence, not proof of what the user received.

**Decision rule.** Rows are the same posting on one of these, strongest first:

1. `requisition`: equal *namespaced* native requisition IDs. A native ID
   (`source_metadata.requisition_id`) has a reliable namespace only on a direct row
   that records exactly one adapter and no `merged_adapters`; the key is
   `(adapter, normalized ID)`. Different IDs in one namespace are distinct
   postings, even on one URL. Equal IDs in different or unreliable namespaces
   (another adapter, a backstop row, no adapter, merged adapters) are neither proof
   nor conflict, and the pair falls through to rule 2. Equal native keys are
   vetoed when both rows also carry URL-derived requisitions in one provider scope
   that differ.
2. `derived_requisition`: equal requisitions derived from both URLs in one
   provider scope (`scope|id`), including iCIMS `/jobs/<id>/<slug>/job` on one
   portal host, when each is a posting ID of a recognized hiring system (below).
   Different IDs in one scope are distinct.

**A URL by itself never proves a posting**, however specific it looks: there is no
URL-only rule. A URL-derived requisition proves only when its hiring system is
recognized, its ID is read from that system's posting route, never from a query
value or a fragment, and the ID has the format that system issues and at least
three digits once year-like numbers are removed:

| Hiring system | Posting route | ID format |
|---|---|---|
| Ashby | `jobs.ashbyhq.com/<org>/<id>` | canonical UUID |
| Lever | `jobs.lever.co/<company>/<id>` | canonical UUID |
| Greenhouse | `(job-)boards.greenhouse.io/<board>/jobs/<id>` | digits |
| SmartRecruiters | `jobs.smartrecruiters.com/<company>/<id>[-slug]` | 12 or more digits |
| Workable | `apply.workable.com/<account>/j/<id>/` | 10 hexadecimal characters |
| Workday | `<tenant>.myworkdayjobs.com/<site>/job/.../<slug>_<id>` | letters then digits |
| Oracle HCM | `.../CandidateExperience/.../sites/<site>/job/<id>` | digits |
| Google Careers | the segment after the `results` route word: `<id>[-slug]` | digits |
| iCIMS | `https://<portal>.icims.com/jobs/<id>/<slug>/job` | digits |

Any other requisition still conflicts with a different one in its scope, but never
proves: a listing route (Ashby `/acme/openings`, `/acme/openings-500`), a year, a
short or alphabetic code, an ID read only from a query (`gh_jid`), a fragment ID
(`#job/123456`) on a site whose hiring system is not recognized, or an ID in a
format the table does not list (a numeric Workday ID such as `_2134448-2`).
Custom career sites, unrecognized hiring systems and unlisted ID formats therefore
never withhold, whatever their URLs carry; those repeats notify.

Rule 2 rests on URLs, so it proves nothing when the URL of either row is *shared*
or the derived requisition is *shared* (`reject_shared_url`). A URL is
shared when two stored rows of the company on it carry conflicting identifiers in
a comparable namespace: different native IDs in one native namespace, or different
derived IDs in one provider scope. A derived requisition is shared when the
company's rows carrying it, on one URL or several, carry different native IDs in
one native namespace. Identifiers in different namespaces are not compared, a
row's own native and derived identifiers count as one requisition, and rows with
no identifier do not count. Rule 1 (equal native keys) is unaffected.

**Scope and location (conservative vetoes).** A requisition number is only
meaningful inside its provider and tenant, and one posting page names one
location, so equal numbers stop proving a pair, under either rule, when positive
evidence conflicts. This only ever adds alerts; nothing it decides is a proof.

- `reject_scope_conflict`: both rows' URLs name a hiring-system tenant, and not
  the same one. The tenant is the provider's account or board in the URL; for
  Workday it is the first label of a `myworkdayjobs.com` host or the path segment
  after `/recruiting/` on `myworkdaysite.com` (so a different career site or
  locale prefix of one tenant is not a conflict, and data-centre labels such as
  `wd1` and `wd5` are not compared). Rule 1's equal native IDs are then the same
  number in two ID spaces. A URL whose hiring system is not recognized (a custom
  careers site, a fragment ID) names no tenant and cannot conflict, and neither
  does an ID that only a query value supplies (`?gh_jid=`): the scope of such a
  URL is its host, not a board.
- `reject_scope_unknown`: equal native numbers with nothing showing one scope.
  The two rows must show one posting page, or state no differing `source_scope`
  and either name one tenant in both URLs or come from one configured direct
  source, stating one scope or none, with both links on one board or one
  employer site. A hiring platform's host with no board in the link is nobody's
  site. A source key is a company and an adapter and can cover several tenants
  and sites (`greenhouse_tokens`, a changed board), so it proves no scope alone.
- `reject_location_conflict`: the two rows are not on one page, and every entry of
  both location texts reads as `City, Region` and no place of one is a place of
  the other. A place is its city (all its words, in their order) plus its
  region; the same place has the same city and a region that is equal or missing
  on either side (`Miami, FL`, `Miami` is unreadable, `Miami, USA` and
  `Miami, FL, United States` match; `North Miami, FL`, `Miami, OH`,
  `Forest Lake, IL` against `Lake Forest, IL` and `Richmond, Virginia` against
  `Richmond, West Virginia` do not). A third part is usually a country, so
  `Toronto, Ontario, Canada` is `Toronto, Ontario` but not `Toronto, Quebec`. One requisition posted for
  Westlake, TX and Covington, KY is two postings. Entries are separated by `;`,
  `•`, `|`, a line break, ` / ` or ` & `; ` and ` / ` or ` split an entry only
  when each piece reads as a place on its own (`Austin, TX and Dallas, TX`), not
  inside a place name that contains the word (a closed list: `Trinidad and
  Tobago`, `Brighton and Hove`, `Saint Kitts and Nevis`, `Newfoundland and
  Labrador` and similar; any other conjunction inside a location, such as the
  region `WA or OR`, is unreadable). Spacing, including non-breaking spaces, is
  normalized before any of this. A
  location that is missing, a placeholder (`2 Locations`, `Remote, US`), carries
  digits, starts with an abbreviation (`SF, NYC`, `nyc, NY`, `US, NC, Durham`),
  has a region that is only punctuation (`Miami, ---`), or lists any entry that
  does not read as a place is no evidence: it neither conflicts nor adds proof, and the
  pair stays on its requisition proof. `Texas` and `TX` are not matched, so a
  spelling difference alerts.
- One page is one posting, whatever its location text says. A URL is one page
  only when it names the posting itself: a recognized posting route (the table
  above, including iCIMS), or a posting-specific URL that carries the row's own
  requisition (in its path, or as its Greenhouse `gh_jid` parameter), and an iCIMS
  route whose number is the row's own requisition even when it looks like a year.
  A search or landing URL shared by two rows is not one page, and neither is a
  route under a search path (`/search/<term>`) whose last segment merely equals
  the requisition.

Title, location and company never prove anything. A URL contradicted by the row's
native ID is no evidence, a URL alone is no evidence (`reject_generic_url` counts a
pair that shares one without rule 2 proof), and a job owning
two requisitions in one provider scope (`hosted_job_identities`) proves nothing.
Anything unproven or contradictory notifies as before. No fuzzy matching or title
similarity scores are used.

**Retitles and reuse.** The title has *changed* when the normalized title token
sets differ by more than added or dropped words (neither contains the other);
location is never considered. A token (in titles and text) is a maximal run of
letters, combining marks and digits of any script after Unicode NFKC
normalization and case folding. No word segmentation is guessed: scripts written
without spaces give one token per unbroken run, so their text rarely reaches the
comparable-text threshold and such retitles notify. A title without any token
counts as changed unless it is identical. For a proven pair:

- Title not changed: the same posting; it may be withheld, with or without text.
- Title changed: it may be withheld only with positive continuity evidence: both
  rows have comparable text (at least 25 distinct word tokens each across
  description and requirements) whose Jaccard overlap is at least 0.5, and no
  reliable absence lies between the rows. Otherwise it notifies: overlap under 0.5
  or a reliable absence counts as `reject_requisition_reused`; a row without
  comparable text counts as `reject_retitle_unconfirmed`.

A *reliable absence* between an older row O and a newer row N (ordered by
`first_seen_at`, then id) is a `hosted_source_observations` row with `source_key`
equal to O's (O must be direct and have one), `source_kind = 'direct'`, attempted,
succeeded and complete, with `incomplete`, `truncated` and `degraded` each not
true, and `observed_at` strictly after O's `last_direct_seen_at` (none: no
absence) and strictly before N's `first_seen_at`. N may be direct or backstop.
Failed, incomplete, truncated, degraded or unknown-completeness observations,
backstop-feed observations and observations at either boundary instant are not
absence. An absence only ever makes a pair notify.

**What was sent must be known.** Job rows are mutable and a sent alert keeps no
copy of what it said, so a sent prior withholds only when identity tracking shows
what its row held: every requisition recorded for the row is one the row still
names, in the same provider and tenant (never the bare number), every recorded
URL is the row's current page or shares a linked ID, and at least one record was
made before the send. Anything else notifies (`reject_unverified_history`).
This is evidence about the row, not proof of the message's content: a sighting
that left no identity record cannot be ruled out.

**Only a notification already sent withholds an item.** Sent is terminal, so no
later cancellation can leave the user with neither email. A pending notification
can still be cancelled, and nothing would then recover a withheld twin, so proven
repeats of a `pending` or same-run item still notify and are reported as
`deferred_pending` / `deferred_same_run` (pending before same-run), in every mode.
"Same run" means earlier candidates of the same `evaluate` call that the guard
does not withhold; a candidate withheld in enforced mode, or one shadow mode
would withhold, is not compared with later candidates, so shadow counters
forecast enforcement exactly (shadow mode still creates that item). Items created
by an earlier call in the same transaction are ordinary pending priors. A pending
item the worker would not deliver (a batch that is not pending or processing, a
match no longer matching or dismissed, a closed job, an unconfirmed catch-up
listing) counts as `ignored_undeliverable`, and a cancelled one as
`ignored_cancelled`. Failed and uncertain batches never withhold: an item counts
as sent only when its batch is sent too, and a sent item in a failed or uncertain
batch counts as `ignored_undeliverable`. The worker emails a batch's user, so an
item counts as sent to its match's user only when its batch belongs to that same
user; an item in another user's batch counts as `ignored_undeliverable`. Account-level or
preference changes at send time are not modelled by the diagnostic counters.

**Flags and modes.** A flag is true only when its trimmed, case-insensitive value
is `1`, `true`, `yes` or `on`; anything else, including unset and empty, is false.

- Off (default, both flags unset or false): the import and catch-up paths never
  call the guard and issue no guard SQL; created jobs, matches, items, batches,
  catch-up states and summary lines are exactly the base's. The one output
  difference is the always-present audit field `new_opening_guard_suppressed=0`.
- Shadow (`HOSTED_NOTIFICATION_GUARD_SHADOW_ENABLED` true): evaluates and counts,
  and creates exactly the items off mode creates.
- Enforced (`HOSTED_NOTIFICATION_GUARD_ENABLED` and the shadow flag both true):
  applies the decisions. The enforce flag alone is off.

Flags are read from the environment by the guard module (`settings.py` is not
involved). Set them on every process that creates items: `hosted-collection` and
the API service (watchlist saves and email verification resolve catch-ups).
`hosted-notifications` creates none and is untouched. Explicit backfill creates no
alerts and performs no guard evaluation.

**Effects.** A withheld item is simply not created: no batch is created for it
(a catch-up request whose items are all withheld leaves no empty batch and
completes as `empty` when its company is stored), the match row is kept and stays
visible, and no job, match, identity or existing notification row is written. A
later import does not create an alert for that match, since matches alert once.

**Locks, transactions and failure.** The guard takes no row-level
(`FOR UPDATE`/`FOR SHARE`), advisory or explicit table lock, so it never waits on
concurrent row writes (its plain reads take the ordinary `ACCESS SHARE` lock every
query takes; waiting behind DDL is not in scope). Fail-open is per evaluation:
before opening its savepoint the guard flushes the caller's pending writes outside
its error handling, so a caller flush error propagates exactly as it would without
the guard, with the same exception and transaction state. Errors raised creating or
rolling back or releasing the savepoint are also not guard failures and propagate.
Only an exception raised by the guard's own work inside the savepoint is a
recoverable failure: the savepoint is rolled back, only the exception type name is
logged, `status=failed` is set, nothing is withheld from that call or any later call
of the same instance, and the surrounding transaction commits the caller's work as
before. Decisions of earlier successful calls stand. A failed import still rolls
back its guarded notification work as a whole. Two concurrent paths cannot see each
other's uncommitted items and at worst both notify.

**Rows replaced during an evaluation.** The guard's reads are separate `READ
COMMITTED` statements, so another transaction can commit new job rows between them.
Its last read returns each compared job's row version (`xmin`) again, together with
the ambiguity check. A job whose version is no longer the one first read, or that
is gone, proves nothing for any pair it is in: the candidate notifies unless
another pair of unchanged rows proves the repeat. No counter marks this case, and a
rewrite that changes no compared field still counts as replaced. The check takes no
lock and adds no statement.

**Cost.** The guard issues no per-candidate or per-prior statements. Per evaluation
the statement count is a constant (savepoint, release, candidates, prior items,
pending catch-up check, ambiguity) plus one statement per 500 IDs or keys in each
list it binds (candidate match IDs, `(user, company)` keys, job IDs, companies, and
source keys). The reuse check issues no statement when no potentially repeated pair
has a changed title. Statement count does not bound rows read, memory or CPU: the
shared-URL check reads the stored rows of the companies whose URL-derived proof it
needs.

**Diagnostics.** Imports print one line of integer counts; the API logs the same
line at WARNING only when it evaluated at least one candidate or failed:

```text
HOSTED-NOTIFICATION-GUARD mode=shadow status=ok existing_would_notify=...
proposed_would_notify=... would_suppress=... suppressed=... catch_up_candidates=...
catch_up_would_suppress=... evidence_requisition=... evidence_derived_requisition=...
deferred_pending=... deferred_same_run=...
reject_requisition_conflict=... reject_derived_conflict=...
reject_native_url_disagreement=... reject_generic_url=... reject_title_only=...
reject_shared_url=... reject_ambiguous_requisition=... reject_requisition_reused=...
reject_retitle_unconfirmed=... reject_scope_conflict=... reject_location_conflict=...
reject_scope_unknown=... reject_unverified_history=...
ignored_cancelled=... ignored_undeliverable=...
no_prior=... retitled=...
```

(shown wrapped; it is one line). On failure the line is only
`HOSTED-NOTIFICATION-GUARD mode=... status=failed`, plus a separate warning that
carries only the exception type name. Guard-owned log output never contains an email
address, name, title, URL, requisition, job or match identifier.

Counter precedence: each evaluated candidate counts once in
`existing_would_notify` and in exactly one outcome. Withheld against a sent prior:
`would_suppress` (and `suppressed` when enforced) with the strongest `evidence_*`.
Otherwise, if any prior is a proven repeat, `deferred_pending` or
`deferred_same_run`. Otherwise it notified without a proven repeat, and
`ignored_*` / `reject_*` count the reasons per prior (several may apply to one
candidate, and a prior with no evidence at all adds none), or `no_prior`. All
`deferred_*`, `ignored_*` and `reject_*` counters are diagnostic only; they never
change whether an item is created. `retitled` counts suppressions across a changed
title, the decisions worth sampling. The post-import audit reports enforced
suppressions as `new_opening_guard_suppressed` (always present, 0 when off), not
`new_opening_missing_notification`, which still reports every other missing alert.
The credit comes from the withholding the import itself recorded, so it holds
even when the user paused alerts, dismissed the match, or the job closed between the
import's commit and the audit's read; a match that is no longer eligible is
otherwise still counted as `new_opening_suppressed`, as before.

**Rollout (performed by humans, never by agents).** Deploy with both flags unset (no
behavior change); set the shadow flag on `hosted-collection` and the web service;
review the counters, especially `would_suppress`, `retitled` and
`evidence_derived_requisition`,
and re-measure the historical audit figures; then set the enforce flag on both.
**Rollback:** unset the enforce flag (or both). Rollback stops *future* suppression
only: an alert already withheld is not replayed, because its match has no item and
later imports do not re-alert it, and a catch-up request whose items were all
withheld stays `empty`. There is no data to undo and no migration.

**Known limitations.**

- Evidence is read from each row's current fields. A row a legacy update
  overwrote compares as its newest posting; its sent alert withholds nothing if
  identity tracking recorded the older posting, and can cover the newer one only
  if it did not. An immutable copy of what each alert said, captured when it is
  rendered (a nullable column, unknown meaning notify), would close this; it
  needs a migration that has not been made.
- A reused identifier whose two openings keep the same title (modulo added or
  dropped words), or whose changed-title rows still share at least half their text,
  is withheld (the residual false-suppression risk). A substantive retitle without
  comparable text now notifies instead, which may repeat some alerts for genuine
  retitles.
- "Sent" means the worker recorded a successful transport outcome; inbox delivery
  is not known.
- One posting on two iCIMS portals or two Workday sites, or under two adapters, is
  not proven the same and repeats; so do pending and same-run repeats, concurrent
  twins, and an `uncertain` email that did arrive.
- Without a namespaced native requisition, only the recognized hiring systems and
  ID formats listed above can withhold. Repeats on custom career sites, on
  unrecognized hiring systems, through fragment or query IDs, or with unlisted ID
  formats (including numeric Workday IDs) are delivered. This reduced coverage is
  the accepted cost of never letting a URL alone withhold an alert.
- The pre-existing import/catch-up deadlock (an import holding an uncommitted item
  versus an API catch-up holding the request row and inserting the same item;
  PostgreSQL aborts one transaction, which rolls back whole) is unchanged; the
  guard's extra reads lengthen those transactions slightly.
- The guard prevents repeat emails, not duplicate rows; duplicates remain visible
  in the app. The duplicate-row resolver, identity resolution and `watcher_job_id`
  generation are unchanged.

### Changing alert frequency

Switching between the active delivery frequencies never discards a pending
alert. `hosted_notification_items` is unique on `user_job_match_id` for the
row's whole lifetime, so a cancelled item can never be replaced; pending items
are therefore **re-homed** - the existing row keeps its identity,
`user_job_match_id`, and `source_import_run_id`, and only its `batch_id` moves
to a batch for the user's current frequency. No second item is created, and a
re-homed item keeps `status = 'pending'` with no `cancellation_reason`.

The new window is measured from the moment the change is processed, using the
ordinary batch rules above: `as_detected` is due immediately, `three_hour` and
`daily` join or open a rolling batch due three or twenty-four hours later. An
existing unclaimed pending batch for the target frequency is reused. Because
`(user_id, source_import_run_id)` is unique for `as_detected`, a round trip back
to `as_detected` reclaims the slot it previously retired rather than duplicating
it; that is only ever done for a batch this mechanism itself emptied and that
never reached a mail provider.

Both sides are covered. `PUT /api/preferences` re-homes the user's pending
batches; a batch a worker has already claimed is `processing` rather than
`pending`, so the request leaves it alone and the worker re-homes it inside the
transaction holding its lease. The worker does this before `send_started_at` is
written, so a move can never duplicate a message, and the lease-recovery path
still routes an already-submitted batch to `uncertain`. Once a batch's pending
items have left, that batch alone is cancelled with `frequency_changed`; the
moved items are untouched.

Pausing is unchanged. `paused` is not a delivery frequency, so moving to it
re-homes nothing and the worker still cancels the batch and its items with
`frequency_paused`. Returning to an active frequency re-homes whatever is still
pending, and never revives an item that was already cancelled.

Run one bounded delivery pass from the repository root:

```powershell
$env:HOSTED_DATABASE_URL = "postgresql+psycopg://internship_signal:internship_signal_dev@localhost:55432/internship_signal"
$env:PYTHONPATH = ".;backend"
backend\venv\Scripts\python.exe -m app.hosted.deliver_notifications --limit 25
```

The limit must be 1 through 100. The command recovers expired leases, then
claims due pending rows with `FOR UPDATE SKIP LOCKED`, a random token, and a
10-minute lease. It commits the claim before rendering or network I/O and never
holds a database transaction open during transport. Immediately before transport
it revalidates the account, current frequency, matches, dismissals, and job-open
state; writes `send_started_at` plus the new attempt; and commits again. Token
verification protects every result update.

Job-alert delivery picks its transport with `configured_notification_transport`,
which follows the same precedence as hosted account mail and reads the same
settings:

1. **Resend HTTPS** when `HOSTED_RESEND_API_KEY` and `HOSTED_RESEND_FROM_EMAIL`
   are both set.
2. **SMTP** when Resend is absent and `HOSTED_SMTP_HOST` plus
   `HOSTED_SMTP_FROM_EMAIL` are set.
3. **Unavailable** otherwise: every batch records a bounded permanent
   `mail_not_configured` rather than appearing delivered.

There are no separate job-alert mail variables, so account mail and job-alert
mail cannot drift onto different providers, and a half-configured Resend pair is
still rejected when settings load. Railway Free, Trial, and Hobby plans block
outbound SMTP, so those deployments must configure Resend for job alerts exactly
as they already must for verification mail.

An expired lease without `send_started_at` safely returns to pending. An
expired lease after that marker completes the in-flight attempt as `uncertain`
and never retries automatically because provider acceptance cannot be proven.
Explicit retryable failures wait 1 minute, 5 minutes, 15 minutes, then 1 hour.
The fifth failed attempt becomes `permanent_failed` with `retry_exhausted`.

A used-up Resend sending quota is different. The batch stays pending with
`resend_daily_quota_exceeded` or `resend_monthly_quota_exceeded`, waits until
00:05 UTC (daily) or six hours (monthly, or just after the month turns if that
is sooner), and the refusal does not count toward the five attempts. The rest of that pass is put back without being submitted.

The batch is no longer abandoned after a week. Each posting expires instead:

- a posting queued 14 days ago is dropped (`alert_expired`);
- an email going out late drops postings the user has since marked applied
  (`match_applied`). Late means held for quota or retried, due before today's
  daily limit started, more than three hours past due, or holding a posting queued more than 30 minutes longer than
  its frequency's window (nothing, three hours or a day), however that came
  about: the daily limit, an outage or a frequency change. A frequency change
  made once a batch is due drops those postings at the move, and one made
  more than a day past due drops unconfirmed postings there too;
- an alert more than a day past due also drops postings no longer confirmed
  listed (`job_unconfirmed`); closed, dismissed, no-longer-matching and
  unsubscribed alerts are dropped as before. An alert sent on time is
  unchanged: it still includes a posting marked applied after it was queued;
- a batch left with nothing is cancelled as `no_valid_items`.

When the oldest due batch was held for quota, was due before today's daily limit
started, or is more than three hours past due, the user's other due batches of the same kind and frequency go in the same
email. Each keeps its own rows and attempts and records the same result, so an
ambiguous or permanent failure is never resent from any of them. An email
whose answer was lost (408, 5xx, a key still in progress) may have been
accepted: its postings move to the batch whose key it used, and it is retried
alone, so the same key is never dropped for a new one. A frequency change leaves
such a batch where it is. Once its first unanswered attempt is 23 hours old the
provider may have forgotten the key, so the batch ends as `uncertain`
(`idempotency_window_passed`) instead of being sent again. If the batch whose key
was used has already run out of attempts, the others end as `uncertain` too.

Alerts are capped at `HOSTED_NOTIFICATION_DAILY_SEND_LIMIT` emails per UTC day
(default 80). Delivery passes take turns (a PostgreSQL advisory lock; a second
pass logs `held reason=another_pass` and does nothing). An email whose result is
not recorded yet already counts, and so does one the provider may have accepted
without answering. One user takes at most a tenth of the limit
(8 by default); the rest of their mail leaves combined the next day. Users who
have had fewer alert emails that day go first. A backlog that keeps growing
means demand is above the plan's quota.

The count comes from the attempts on record, so deleting an account also drops
the emails it received that day: each deletion can let up to one user's share
more go out. The provider's own limit still holds. A pass checks its lock
session again after recording an attempt and submits nothing if it is lost
(`pass_lock_lost`).

The 20 left of Resend's 100 a day (at least 520 of 3,000 a month) is what alerts
do not use, not a reservation at the provider: verification and password-reset mail
is not capped by it and draws on the same quota, as does anything else on the
same Resend account. It is limited per address only. When the quota is gone a
reset or verification request fails and has to be made again.

The notification guard applies the same expiry rules, so it never withholds an
email on the strength of one the worker would drop. It cannot foresee an alert
that expires later, which matters before enforcement is ever considered.

Both transports classify conservatively and by phase, so the retry and
uncertainty guarantees are identical:

- **SMTP.** Authentication, sender rejection, definitive recipient rejection,
  and SMTP 5xx data rejection are permanent. Safe pre-submission connection
  failures and SMTP 4xx rejection retry. Disconnects, timeouts, and unexpected
  errors after submission may have begun become terminal `uncertain`. An error
  while closing the connection after the server accepted the message is still
  `sent`.
- **Resend.** Every attempt at one batch carries the same `Idempotency-Key`,
  so a retry within 24 hours of an accepted request is not sent again. A 409
  `concurrent_idempotent_requests` retries; `invalid_idempotent_request` (the
  body changed since a request with this key) becomes terminal `uncertain`
  (`resend_idempotency_conflict`). A 2xx is `sent`. 401/403 is permanent
  (`resend_authentication_failed`); other 4xx is permanent
  (`resend_request_rejected`). 408, 429, and 5xx retry
  (`resend_request_timeout`, `resend_rate_limited`, `resend_server_error`).
  Connect and pool failures, which are known to precede submission, retry as
  `resend_connection_failed_before_submission`. Any other transport failure may
  have reached the wire and becomes `resend_uncertain_after_submission`; an
  unrecognized status becomes `resend_response_unknown`.

Only the exception type, the HTTP status and, on a 429 or 409, an error name
compared with a fixed list are ever consulted. API keys,
recipient addresses, message bodies, and provider response bodies never reach a
log, an exception message, or a persisted error code.

Every attempt reuses the batch's Message-ID; the Resend transport forwards it as
a custom `Message-ID` header, so it is stable over HTTPS too. Mail resolves the
current verified
account email only at send time and includes plain text plus escaped, simple
HTML. It shows company, role, location, remote status, posting date/deadline,
human-readable allowlisted match reasons, application URL, matches dashboard,
and notification settings. At most 25 jobs are rendered; a remaining count
links to the dashboard, while success marks all valid batch items sent. Mail
contains no description, requirements, raw source metadata, internal IDs,
tracking pixels, or external images. Logs contain only bounded batch IDs,
counts, outcome codes, and timings.

Delivery is deliberately one-shot. It does not run the watcher, import on a
schedule, or loop as a daemon, and this repository still installs no deployment
scheduling: nothing here invokes `app.hosted.deliver_notifications`. Batches
stay pending until an operator, or a scheduler an operator configures by hand,
runs the command. See [Scheduled hosted pipeline](#scheduled-hosted-pipeline).

## Account deletion and data retention

`DELETE /api/me` permanently deletes the signed-in account; it is not a
deactivation. The account is always the session's own, never one named in the
request. In order, the request must pass:

1. **CSRF validation** (`dependencies.require_trusted_origin`). The production
   session cookie is `SameSite=None`, so the cookie alone proves nothing. The
   `Origin` header must exactly equal one of `HOSTED_ALLOWED_FRONTEND_ORIGINS`
   and the request must carry `X-FindSooner-CSRF: 1`, a custom header that a
   cross-site page cannot send without a CORS preflight the API refuses for
   other origins. Failure is HTTP 403.
2. **An authenticated session** (HTTP 401 otherwise).
3. **Re-authentication**: the body is exactly `{"password": "..."}`, checked
   with the existing Argon2id verifier. A wrong password is HTTP 403
   `Password was not recognized.` and writes nothing (the authentication
   dependency's `last_used_at` touch is the only change).

Deletion then runs in one PostgreSQL transaction (`app.hosted.account_deletion`)
that deletes the `hosted_users` row; every account-owned table reaches it
through `ON DELETE CASCADE`, so no hand-ordered delete list exists to drift.
HTTP 204 and the cleared session cookie (same `Secure`/`SameSite` policy as
logout) are returned only after the commit. A database failure rolls the whole
deletion back and returns the generic HTTP 503 storage error. Passwords,
hashes, tokens, request bodies, and account data are never logged.

**Removed from the active database:** the user row (email, normalized email,
password hash, verification state); every authentication session, so every
existing cookie stops working; email-verification and password-reset tokens;
preferences; company watches; unsupported-company requests; all job matches
(active, saved, dismissed, and historical); recent-openings catch-up requests
in any state; and every notification batch (pending, processing, sent, failed,
uncertain, or cancelled) with its items and attempts. The email address can
sign up again immediately and starts with a fresh account.

**Preserved:** hosted jobs, job identities, source observations, import runs
and attempts, the company catalog, every other user's rows, and all watcher
SQLite state. None of these reference a user.

**Concurrency.** Deletion locks the account's company watches, then its
catch-up requests, then its notification batches, then the user row, the order
the other writers use. Import reconciliation holds `FOR KEY SHARE` on the
watches and existing matches it reads until it commits, so a deletion waits for
an in-flight import (and then deletes what it created), and an import that
starts during a deletion waits and then no longer sees the account. A delivery
worker holds a batch only during its short prepare and record transactions:
a batch deleted before preparation is skipped, and one deleted while its email
is being submitted is recorded as nothing. That message may still be delivered,
because mail accepted by the provider cannot be recalled. No new notification
work or catch-up request can be created afterwards, since every path that
creates one needs the account's session or watches.

**Retention outside the active database.** Deletion does not recall emails
already sent, and it does not rewrite backups. Database backups (currently
operator-made `pg_dump` files, and any offsite copies made from them) keep the
deleted rows until those backups expire or are removed under their own
retention policy; this repository has no automatic backup purge. Restoring a
backup taken before a deletion would restore the account, so deletion must be
re-applied after any restore. The mail provider (Resend, or the SMTP relay)
keeps its own delivery logs, including recipient addresses and subjects, under
its retention settings. Application logs never contain account data, but the
hosting platform's HTTP access logs record request paths and client IP
addresses under the platform's log retention.

## One-off data cleanups

`python -m app.hosted.data_cleanup` (not scheduled, never run by a deploy):

| Command | Changes | Leaves alone |
| --- | --- | --- |
| `foreign-matches` | retires active matches the location rule refuses as outside the US | saved, applied, dismissed |
| `stale-postings --evidence FILE` | closes postings the employer is shown to have dropped and retires their untouched matches | saved, applied; seen again since; dismissed matches |
| `restore --manifest FILE` | undoes one applied run where its stamp remains | anything changed since |

Without `--apply` a command only reports, in a read-only transaction. `--apply`
also needs `--reviewed` with that saved report, and changes exactly the records
it lists or nothing: equal counts of different records are refused. It also
refuses while an alert for any of them is queued or being sent. An alert in a
failed or uncertain batch is neither: delivery never returns to it.

Evidence is `{"gathered_at": ISO time, "job_ids": [...]}`, at most 24 hours old.
List a posting only when its own public endpoint answers 404, or a **complete**
read of the employer's current board lacks its number. A failed, challenged or
partial read, an empty board and a job-list row prove nothing: that posting's
availability is unknown and it stays.

To run it:

1. Take and verify a fresh backup. Pause collection
   (`cronSchedule "0 0 1 6 *"`; never clear it). Leave delivery running, so that
   queued alerts drain; a daily digest can take a day.
2. Gather evidence, report, and save the report outside the container. Review
   the count, `matches`, `skipped` and `pending_alerts`.
3. Apply with `--reviewed`. A stale-posting report carries its evidence time, so
   `--evidence` is not given again. Save the printed JSON outside the container;
   it is the rollback manifest. It is written before the commit, and
   `data_cleanup committed` on standard error confirms the change.
4. Verify: `restore --manifest FILE` without `--apply` must report the
   manifest's `count` (and `matches`), and a new dry run must report nothing.
5. Resume collection.

A manifest lost with a dropped connection is the reviewed report with
`"applied": true` and `"stamp"` set to the `closed_at` (or, for matches,
`no_longer_matches_at`) those records now share.

To undo, run `restore --manifest FILE`, then again with `--apply`. A later
import reopens a closed posting its source still lists, and a later
reconciliation retires a restored match the rules still refuse.

## Offline snapshot import

From the repository root, after applying migrations:

```powershell
$env:HOSTED_DATABASE_URL = "postgresql+psycopg://internship_signal:internship_signal_dev@localhost:55432/internship_signal"
$env:PYTHONPATH = ".;backend"
backend\venv\Scripts\python.exe -m app.hosted.import_snapshot --snapshot watcher\collection-snapshots\capture.json.gz
```

The command uses the official snapshot loader, checks collection-configuration
compatibility, and runs the snapshot rows through the existing watcher
deduplication and analysis pipeline using the captured UTC date. It does not
collect from the network, open watcher SQLite, send email, mark watcher-seen
jobs, persist health/comparison state, or prime watcher notifications. It does
create Phase 2B matches and eligible Phase 3A notification work transactionally.
There is no HTTP import route. This CLI and the scheduled
`app.hosted.collect_and_import` command share one implementation,
`import_snapshot.import_snapshot_into_hosted`; this one replays a snapshot file
an operator already has, while the scheduled command collects one first.

Collection snapshots do not currently contain a unique content fingerprint;
their existing digest covers collection configuration. Phase 2A therefore uses
SHA-256 of the exact validated compressed snapshot bytes, checked before and
after loading. Reusing a succeeded fingerprint is an idempotent no-op. A
`running` fingerprint is rejected. A failed fingerprint requires the explicit
`--retry-failed` flag; the same run is reused and a new attempt row preserves
the prior failure audit trail. Use `--allow-collection-config-mismatch` only for
an intentional replay under changed collection configuration.

Inspect recent import outcomes without exposing posting text or raw sources:

```sql
SELECT source_identifier, source_type, status, started_at, completed_at,
       jobs_received, jobs_inserted, jobs_updated, jobs_unchanged,
       jobs_skipped, matches_created, failure_summary
FROM hosted_job_import_runs
ORDER BY created_at DESC;
```

## Scheduled hosted pipeline

The hosted product runs as **two independent one-shot commands**. They are
never merged into a daemon and never run inside Uvicorn, so a collection
failure can never stop already-created notification work from being delivered,
and a mail-provider outage can never stop new postings from being collected.

```
A: collect_and_import    sources -> snapshot -> hosted jobs -> matches -> notification work
B: deliver_notifications due batches -> Resend/SMTP -> email
```

### A. Hosted collection and import

```bash
PYTHONPATH=.:backend python -m app.hosted.collect_and_import
```

```powershell
$env:PYTHONPATH = ".;backend"
backend\venv\Scripts\python.exe -m app.hosted.collect_and_import
```

It collects once with the existing watcher source adapters, freezes the result
as a validated collection snapshot in a private temporary directory, and
replays that snapshot through the same `import_snapshot_into_hosted` path the
operator CLI uses. There is one hosted import path, not two, so job identity,
deduplication, snapshot validation, matching, and notification enqueueing
cannot drift between them.

`--watchlist` overrides the watcher configuration, and
`--career-stage-backfill` runs one explicit silent backfill (see
[Career-stage shadow backfill](#career-stage-shadow-backfill)); there are no
other options. Runs are recorded in `hosted_job_import_runs` with
`source_type = 'hosted_collection'` (or `hosted_collection_backfill`), which
distinguishes scheduled collection from an operator's manual
`collection_snapshot` replay. The summary line reports `mode=standard` or
`mode=backfill`.

**Workday hold.** `WATCHER_WORKDAY_ACCESS=hold`, set on the collection service
only, stops every Workday request from the next run; removing the variable
restores them. Do not leave it blank: an empty or unknown value fails the run
with `invalid_workday_setting`. During a hold the summary line reports
`workday_attempted=0` and `workday_held=N`. Nothing is closed because of the
hold, and GitHub feeds keep supplying the employers they list. Postings seen only
through Workday stop being refreshed, so after seven days recent-openings
catch-up no longer presents them; they remain on the dashboard.

A hold does not change how jobs are matched or imported. With the Workday copy
absent, a feed listing whose title or location differs from the stored Workday
posting becomes a second job and a second alert, and lifting the hold can do the
same. This is an accepted limitation (a missed opening costs more than a
repeated alert), not a resolved defect. Do not hide the repeats with a silent
backfill, which would also hide genuine new postings. See `WATCHER_SPEC.md`
section 4.

**It does not touch legacy watcher state.** Collection in `watcher.collection`
is network and parsing only: no seen store is opened, no source-health or
analysis-cache database is written, and the digest sender is never reached.
Running this command therefore cannot suppress, duplicate, or advance the
legacy personal digest, and `.github/workflows/watcher.yml` is unaffected.

**Temporary artifacts.** The snapshot lives in a `tempfile.mkdtemp()` workspace
outside the repository and is removed on success, on failure, and on an
unexpected error alike. No runtime snapshot is ever written to a tracked path.

**Exit codes.** `0` success, `1` collection/validation/import failure, `2`
`HOSTED_DATABASE_URL` (or `DATABASE_URL`) not configured. Logs are counts and a
truncated fingerprint only - never posting text, company names, source URLs, or
raw source errors. A failure never prints an import summary, because the
`HOSTED-JOB-IMPORT` line is emitted only after the import transaction commits.

**Timing.** Every run, successful or not, ends with bounded `HOSTED-TIMING`
lines on stdout: the effective collection concurrency (`kind=concurrency`),
monotonic seconds per stage (`kind=stage`, ending with `stage=total` and the
exit code), and per ATS-family aggregates (`kind=family`: tasks, total/max
seconds, failures, degraded, rows, and request/retry/Workday-detail counters
where the adapter already reports them). They carry no company names, URLs,
titles, or user data, never enable the watcher's verbose INFO logging, and
never change the exit status. When the analysis cache below is configured, one
`kind=cache cache=analysis` line adds its rows, hits, misses, invalid entries,
writes, hit rate, and lookup/static/scoring seconds, or `enabled=false` with a
fixed `reason` when that run fell back to uncached analysis. Before the final
`stage=total` line, `kind=memory` lines report whole-MiB readings taken at the
end of each timed stage and at the run total: process resident memory and its
high-water mark (`rss_mb`, `hwm_mb` from `/proc/self/status`) and, where the
container exposes them, cgroup `cgroup_current_mb`, `cgroup_peak_mb`,
`cgroup_anon_mb`, and reclaimable page cache `cgroup_file_mb` (cgroup v2, with
a v1 fallback). Unavailable readings are omitted; sampling never fails a run.

**Analysis cache (off by default).** Setting `HOSTED_ANALYSIS_CACHE_PATH`, for
example to `/data/analysis-cache.sqlite`, lets snapshot replay reuse the
watcher's static-analysis cache (`app.hosted.analysis_cache`), so unchanged
postings skip the expensive date-independent analysis while scoring, IDs,
dedupe, mapping, matching, and notifications are recomputed exactly as before.
The file is a rebuildable SQLite cache, never part of the snapshot or its
fingerprint, and needs no migration. On Railway it only helps on a persistent
volume mounted on the `hosted-collection` service; without one every run starts
cold. Entries are keyed by a version derived from the static-analysis source
code, so a deploy that changes that code invalidates old entries without any
manual clearing; unused entries expire after 30 days. The cache is fail-open:
an unreadable code fingerprint, a missing, corrupt, locked, or unwritable file,
or any cache error logs one warning naming only a reason and exception type and
runs the normal uncached analysis with identical results; it never fails the
import. To roll back, unset the variable; deleting the file is optional.

**Chunked cache transactions.** SQLite's rollback journal holds a copy of every
page a transaction changes until it commits. The deployed cache refreshes
`last_accessed_at` for every hit in one transaction and upserts every new
artifact in another, which needs roughly 4 KB of free volume space per row
(about 514 MB for 130,000 hits). The hosted analyzer therefore passes
`app.hosted.chunked_cache.ChunkedAnalysisCache` as the cache factory: it calls
the same deployed lookup and store methods on consecutive chunks of
`HOSTED_ANALYSIS_CACHE_CHUNK_ROWS` keys (default 10,000, about 40 MB of
journal each), so no fingerprinted module or cache entry changes. Hits,
fingerprints, and analyzed jobs are identical. If any lookup chunk fails, the
whole lookup reports no hits and the run re-analyzes every row, exactly as a
single failed transaction does; chunks that already committed only keep a
newer `last_accessed_at`. Store chunks commit independently, and every
committed row is a correct artifact under its own fingerprint. The
`kind=cache` line adds `chunk_rows`, `lookup_chunks`, `store_chunks`, and
`chunk_failure` (`none`, `lookup`, `store`, or `lookup_and_store` when a
failed lookup's full re-store also fails); a chunk that wrote nothing only
because every artifact in it was invalid is not a failure. `0` or `off`
restores the exact single-transaction call; any other value that is not plain
ASCII digits uses the default and logs only `invalid_chunk_rows`.

**Refreshing only stale stamps.** Rewriting `last_accessed_at` for every hit
dirtied one page per hit on every run, which dominated the lookup on the hosted
volume. A hit is now rewritten only once its stamp is 5 to 10 days old (spread
by key); retention is 30 days, so an entry in use is never expired.
`HOSTED_ANALYSIS_CACHE_TOUCH_DAYS` sets the lower bound (at most 10); `0`
rewrites every hit, as before. It has no effect when chunking is off.

**Compressed entries (off by default).** An entry holds the description twice
(qualification segments and normalized evidence), so the cache is large for its
content. `HOSTED_ANALYSIS_CACHE_COMPRESS=on` stores new entries zlib level 1,
about a third of the size, and compresses an older text entry when its access
stamp is next refreshed. Both formats are read whatever the setting, so turning
it off needs no conversion. An earlier release reads a compressed entry as
invalid, analyzes that row again and overwrites it: after a rollback the first
run is as slow as a cold one, and nothing is lost. The file does not shrink;
freed pages are reused. It has no effect when chunking is off.

**Analysis-cache housekeeping (off by default).** Each code-version change
orphans every existing cache row: lookups never read another version, and the
30-day retention only removes those rows a month later.
`HOSTED_ANALYSIS_CACHE_PRUNE` controls early pruning
(`app.hosted.cache_housekeeping`), which runs once at the start of
`collect_and_import`, before collection and long before the analysis opens the
cache:

- `off` (default; blank or unknown values also mean off, and unknown values
  are reported as `reason=invalid_mode`): the file is never opened.
- `report`: opens the file read-only and counts what `on` would delete.
- `on`: deletes eligible rows.

A row is eligible only if its `cache_version` is not the current code version
and it was last accessed more than 48 hours ago, so rolling back to the
previous deployment shortly after a deploy still finds that version warm.
Current-version rows are never deleted or modified. Work is bounded per run:
windows of 500 index entries walked once in `(last_accessed_at, rowid)`
order; at most 25,000 deletions, 250,000 examined entries, and 60 seconds; a
batch starts only with at least 160 MiB free (128 MiB reserve plus the 32 MiB
journal cap); and a batch whose rollback journal exceeds 32 MiB is rolled back
instead of committed. Each batch is its own `BEGIN IMMEDIATE` transaction:
earlier batches stay committed, a failing batch rolls back alone, a held lock
skips after one second, and the next run resumes. A missing file is never
created, and a missing code version, an unexpected schema, a missing access
index, corruption, or any error becomes a status and reason, never a failed
run. Deleted rows return pages to SQLite's freelist for reuse by later cache
writes; the file does not shrink (`auto_vacuum` is off).

One `HOSTED-TIMING kind=housekeeping cache=analysis` line reports `mode`,
`status` (`ok`, `partial`, `skipped`, `failed`), `reason`, `examined`,
`eligible`, `deleted`, `batches`, `seconds`, `page_size`, `pages`,
`freelist_before`, `freelist_after`, `reusable_mb`, `journal_peak_kb`, and
`disk_free_mb`, plus a `cache_housekeeping` stage and memory line. It contains
no paths, versions, or fingerprints. In `off` mode nothing is printed. To roll
back, set the variable to `off` or unset it. Deleted rows are rebuilt by
normal cold analysis if their version is ever deployed again.

**Import audit.** After a committed import, both this command and the offline
snapshot CLI print two bounded `HOSTED-AUDIT` lines (`app.hosted.import_audit`).
`kind=summary` splits this run's new matches into new openings, the subset
notification-eligible by the enqueue rules, items created/present, silent
`catch_up` (or `backfill`) matches, suppressed recipients, alerts the
duplicate-notification guard withheld, and backstop-sourced matches. `kind=integrity` reports deterministic anomalies -
`new_opening_missing_notification`, catch-up matches carrying import
notification work (catch-up digest items are expected), item/batch user or run
mismatches, and pending items under a `sent` or
`cancelled` batch (`status=attention` when any is non-zero) - plus
`pending_items_failed_batch` and two heuristics that never raise the status:
`late_discoveries` (first stored more than 14 days after `posting_date`) and
`suspicious_cross_source_duplicates` (same company, dedupe-normalized title,
and compatible location, but direct versus backstop or only one side carrying
a requisition ID). It runs in its own read-only, statement-timed transaction
that is always rolled back, prints aggregate counts only, skips
`already_imported` runs, and on any error prints one
`status=skipped reason=audit_unavailable` line without changing the exit code.

**Idempotency.** The snapshot is written deterministically, so re-running the
identical collection produces the same SHA-256 source fingerprint and the
import is a recognised `already_imported` no-op. A later collection of the same
posting is a new fingerprint but the same `watcher_job_id`, so the job is
upserted, no duplicate match is created, and no alert repeats.

### B. Notification delivery

```bash
PYTHONPATH=.:backend python -m app.hosted.deliver_notifications --limit 25
```

Unchanged by scheduling: it is still the bounded, leased, one-shot worker
described above, and it still selects Resend HTTPS before SMTP through
`configured_notification_transport`.

### Recommended Railway schedules

**Scheduling is not enabled by this repository.** No cron, no worker service,
and no GitHub Actions schedule is created here; the workflow in
`.github/workflows/watcher.yml` remains the legacy watcher only and never
contacts the hosted database. Everything below is a plan an operator applies by
hand in the Railway dashboard.

A Railway cron service runs its start command on a schedule and exits, which
is what both commands already do. Schedules use standard five-field cron
expressions in UTC.

Confirm the minimum cron interval allowed on the current Railway plan before
applying the five-minute schedule below; if a shorter interval than the plan
permits is rejected, use `*/15 * * * *` instead. The only cost is latency:
`as_detected` alerts would be delivered up to fifteen minutes after the import
that created them, and the rolling three-hour and daily windows are unaffected.

Overlapping runs are safe either way, so neither schedule depends on the
platform skipping a run. The delivery worker claims batches with
`FOR UPDATE SKIP LOCKED` under a token and a 10-minute lease, and collection
claims each source fingerprint exactly once and rejects a `running` one, so two
concurrent passes cannot double-send or double-import.

| Service | Command | Schedule | Why |
| --- | --- | --- | --- |
| `hosted-collection` | `python -m app.hosted.collect_and_import` | `17 * * * *` | Hourly matches the legacy watcher cadence and the rate at which sources change. The off-the-hour minute keeps it clear of the GitHub Actions watcher run. |
| `hosted-notifications` | `python -m app.hosted.deliver_notifications --limit 25` | `*/5 * * * *` | Five minutes keeps `as_detected` alerts prompt while staying far inside the 10-minute lease and the retry backoff. |

Both need `PYTHONPATH=.:backend` and the same `HOSTED_DATABASE_URL`/
`DATABASE_URL` the API uses. `hosted-notifications` additionally needs the mail
provider variables (`HOSTED_RESEND_API_KEY`, `HOSTED_RESEND_FROM_EMAIL`) and
`HOSTED_PUBLIC_FRONTEND_URL` for the links in the digest. `hosted-collection`
needs no mail variables at all, because an import creates notification work but
never delivers it.

**Railway requires these as two separate services**, each with its own start
command and cron schedule, alongside the existing API service. They can share
the repository and the PostgreSQL plugin; they must not share a schedule, and
neither belongs in the API service's start command.

### First run after scheduling is enabled

Production may already hold pending notification batches created before any
worker existed. Enabling a five-minute schedule against that backlog would
deliver all of it at once. Inspect first, with read-only SQL:

```sql
-- What state is the backlog in?
SELECT status, frequency, count(*) AS batches
FROM hosted_notification_batches
GROUP BY status, frequency
ORDER BY status, frequency;

-- How old is the pending work, and is any of it already due?
SELECT count(*) AS pending_batches,
       min(due_at) AS oldest_due_at,
       max(due_at) AS newest_due_at,
       count(*) FILTER (WHERE due_at <= now()) AS already_due
FROM hosted_notification_batches
WHERE status = 'pending';

-- How many alerts would actually be sent?
SELECT i.status, count(*) AS items
FROM hosted_notification_items AS i
JOIN hosted_notification_batches AS b ON b.id = i.batch_id
WHERE b.status = 'pending'
GROUP BY i.status;

-- Is collection actually reaching the database?
SELECT source_type, status, count(*) AS runs,
       max(completed_at) AS most_recent
FROM hosted_job_import_runs
GROUP BY source_type, status
ORDER BY most_recent DESC NULLS LAST;
```

Then run the worker once by hand, deliberately small, and inspect again before
adding the cron schedule:

```bash
PYTHONPATH=.:backend python -m app.hosted.deliver_notifications --limit 5
```

Check the resulting `hosted_notification_attempts` rows and the batches' new
`status`/`last_error_code` before raising the limit or enabling `*/5 * * * *`.

Nothing here resends history. `permanent_failed` and `cancelled` batches are
terminal: the worker only claims `pending` batches whose `due_at` and
`next_attempt_at` have passed, and no command in this repository moves a
terminal batch back to `pending`. A batch that failed while no mail provider
was configured recorded `mail_not_configured` as a permanent failure on its
first attempt and will **not** retry once Resend is configured - configure the
provider before scheduling the worker, and treat any pre-existing
`permanent_failed` rows as a separate, deliberate decision.

## Local startup

From the repository root:

```powershell
docker compose -f docker-compose.hosted.yml up -d postgres
$env:HOSTED_DATABASE_URL = "postgresql+psycopg://internship_signal:internship_signal_dev@localhost:55432/internship_signal"
backend\venv\Scripts\python.exe -m alembic -c backend\alembic.ini upgrade head
```

Create the virtual environment first when needed:

```powershell
py -m venv backend\venv
backend\venv\Scripts\python.exe -m pip install -r backend\requirements.txt
```

Start FastAPI:

```powershell
$env:PYTHONPATH = ".;backend"
backend\venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8000
```

Run migrations and FastAPI from the same shell so the process environment
contains `HOSTED_DATABASE_URL`. `.env.example` is a reference template; Alembic
does not implicitly read it.

Start the hosted frontend in another shell:

```powershell
Set-Location frontend
$env:VITE_HOSTED_API_MODE = "live"
$env:VITE_HOSTED_API_BASE_URL = "http://localhost:8000"
npm install
npm run dev
```

The committed Compose password is for local development only. Use separately
managed credentials and `HOSTED_SECURE_COOKIES=true` in production.

## Migrations and tests

Alembic requires a hosted PostgreSQL URL and never uses watcher SQLite. It
reads `HOSTED_DATABASE_URL`, then `DATABASE_URL`, through the same resolver the
FastAPI runtime uses, so the two cannot disagree:

```powershell
backend\venv\Scripts\python.exe -m alembic -c backend\alembic.ini upgrade head
```

PostgreSQL integration tests require an administrative test connection. The
fixture creates a random database, migrates it from empty, truncates it between
tests, terminates its own connections, and drops it afterward:

```powershell
$env:HOSTED_TEST_DATABASE_URL = "postgresql+psycopg://internship_signal:internship_signal_dev@localhost:55432/postgres"
Set-Location backend
venv\Scripts\python.exe -m pytest tests -q

Set-Location ..\frontend
npm test -- --run
npm run build
```

Never point `HOSTED_TEST_DATABASE_URL` at staging, production, watcher state, or
a database containing data that must be retained.

## Python dependencies

`backend/requirements.txt` lists the direct dependencies with compatible
version ranges. `backend/constraints.txt` pins every installed package, direct
and transitive, to an exact version resolved on Linux with Python 3.11. The
root `requirements.txt` installs the first under the second, and it is what
both GitHub Actions and Railway (Railpack, via `railpack.json`) install, so CI
tests exactly the set production runs. CI fails if the installed packages and
the pins differ in any way.

Constraints cap versions without installing anything, so platform-specific
pins (such as `uvloop`, which uvicorn skips on Windows) do not affect local
Windows installs.

To change dependencies on purpose, edit `backend/requirements.txt` if a direct
dependency changes, then regenerate the pins on Linux with Python 3.11 from the
unconstrained file, keeping the header comment:

```bash
python3.11 -m venv /tmp/deps && /tmp/deps/bin/pip install -r backend/requirements.txt
/tmp/deps/bin/pip freeze --exclude pip --exclude setuptools
```

Review the version changes, then submit them in their own pull request so CI
runs the full suite on the new set before Railway deploys it.

## Environment variables

- `HOSTED_DATABASE_URL` (required for hosted persistence and Alembic; when it
  is unset or blank, the platform-standard `DATABASE_URL` is used instead, which
  is what Railway and most managed PostgreSQL add-ons export). `postgres://`
  and `postgresql://` URLs are normalized to `postgresql+psycopg://`.
- `HOSTED_SESSION_LIFETIME_SECONDS`
- `HOSTED_SESSION_COOKIE_NAME`
- `HOSTED_SECURE_COOKIES` (also selects the session cookie's SameSite
  policy: `true` issues `Secure; SameSite=None` so a separately hosted HTTPS
  frontend can send it on cross-site credentialed requests, `false` keeps
  `SameSite=Lax` for local HTTP development)
- `HOSTED_ALLOWED_FRONTEND_ORIGINS` (explicit comma-separated origins; no `*`)
- `HOSTED_VERIFICATION_TOKEN_LIFETIME_SECONDS`
- `HOSTED_PASSWORD_RESET_TOKEN_LIFETIME_SECONDS`
- `HOSTED_PUBLIC_FRONTEND_URL`
- `HOSTED_ANALYTICS` (optional, web service only; off unless `on`),
  `HOSTED_ANALYTICS_RETENTION_DAYS` (90); see `HOSTED_ANALYTICS.md`
- `HOSTED_OWNER_USER_ID` (web service only; one account id, blank closes
  `/api/admin`), `HOSTED_OWNER_SESSION_MAX_AGE_HOURS` (12),
  `HOSTED_ANALYTICS_TIMEZONE` (`America/New_York`)
- `HOSTED_ACCOUNT_MAIL_PER_HOUR`, `HOSTED_ACCOUNT_MAIL_PER_DAY` (30 and 60 by
  default): the web service's ceiling on verification and password-reset mail.
  At the ceiling, signup, forgot-password and resend answer HTTP 429. One
  visitor (`CF-Connecting-IP`) may call those three 20 times an hour and 50 a
  day. Both counts are in memory, so a restart clears them
- `HOSTED_RESEND_API_KEY`, `HOSTED_RESEND_FROM_EMAIL` (sending address only,
  such as `noreply@example.com`; set both or neither)
- `HOSTED_SMTP_HOST`, `HOSTED_SMTP_PORT`, `HOSTED_SMTP_USERNAME`
- `HOSTED_SMTP_PASSWORD`, `HOSTED_SMTP_FROM_EMAIL`, `HOSTED_SMTP_STARTTLS`
- `HOSTED_SMTP_TIMEOUT_SECONDS` (also bounds the Resend HTTPS request)
- `VITE_HOSTED_API_MODE=live`
- `VITE_HOSTED_API_BASE_URL` (optional with a same-origin proxy)
- `HOSTED_ANALYSIS_CACHE_PATH` (optional; unset or blank disables the hosted
  analysis cache, which is the default; see "Analysis cache" above)
- `HOSTED_ANALYSIS_CACHE_CHUNK_ROWS` (optional; 10,000 by default, `0` or
  `off` for one transaction; see "Chunked cache transactions" above)
- `HOSTED_ANALYSIS_CACHE_TOUCH_DAYS` (optional; 5 by default, `0` rewrites
  every hit's access stamp; see "Refreshing only stale stamps")
- `HOSTED_ANALYSIS_CACHE_COMPRESS` (optional; off unless `on`; see "Compressed
  entries")
- `HOSTED_ANALYSIS_PREFILTER` (optional; on unless `off`; see "Analysis only
  where the mapper needs it")
- `HOSTED_ANALYSIS_CACHE_PRUNE` (optional; `off` by default, `report`, or
  `on`; see "Analysis-cache housekeeping" above)
- `HOSTED_IDENTITY_SHADOW_ENABLED` (optional; off unless `1`, `true`, `yes`,
  or `on`; see "Identity and source-evidence shadow tracking" above)
- `HOSTED_IDENTITY_RESOLUTION_ENABLED` (optional; off unless explicitly true,
  and only enforced together with the shadow flag; see "Guarded identity
  resolution" above)
- `HOSTED_NOTIFICATION_GUARD_SHADOW_ENABLED` (optional; off unless explicitly
  true; see "Duplicate-notification guard" above)
- `HOSTED_NOTIFICATION_GUARD_ENABLED` (optional; off unless explicitly true, and
  only enforced together with the shadow flag)

`app.hosted.collect_and_import` needs only the database URL.
`app.hosted.deliver_notifications` needs the database URL, the mail provider
variables, and `HOSTED_PUBLIC_FRONTEND_URL`. Both need `PYTHONPATH=.:backend`.

### Mail provider selection

Account mail (verification and password reset) and hosted job-alert mail read
the same `HOSTED_RESEND_*` and `HOSTED_SMTP_*` settings and pick exactly one
provider each, in this order:

1. **Resend HTTPS** when `HOSTED_RESEND_API_KEY` and `HOSTED_RESEND_FROM_EMAIL`
   are both set. Messages are posted to the Resend REST API over HTTPS.
2. **SMTP** when Resend is absent and `HOSTED_SMTP_HOST` plus
   `HOSTED_SMTP_FROM_EMAIL` are set.
3. **Disabled** otherwise: the API reports that delivery did not happen rather
   than pretending it did.

Setting only one of the two Resend values raises at startup, so a deployment
never silently falls back to a provider the operator did not choose. The API
key is excluded from the settings `repr` and never appears in logs, exception
messages, or responses; provider response bodies are likewise never logged or
returned.

Railway Free, Trial, and Hobby plans block outbound SMTP, so deployments on
those plans must configure the Resend HTTPS provider. This covers job alerts as
well as account mail: `mailer.configured_mailer` and
`notification_mail.configured_notification_transport` apply the same precedence
to the same settings. Verification and
password-reset links are always built from `HOSTED_PUBLIC_FRONTEND_URL`, so
that variable must point at the public site, for example
`https://app.example.com/verify-email?token=<opaque token>`.

When no provider is configured, or a provider rejects a message, the API does
not claim delivery.
Forgot-password and resend-verification responses remain identical for known
and unknown accounts. Password-reset mail is delivered after the generic
forgot-password response, and a successful reset invalidates every outstanding
reset token plus every active session for that user.

Only `HOSTED_DATABASE_URL` is required by the snapshot-import command. Imports
create durable notification work but do not deliver it, so no mail provider is
required for an import.
Watcher email and watcher SQLite settings are neither required nor used.
