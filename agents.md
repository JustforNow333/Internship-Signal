# Agents Guide

- A direct board not read steadily for seven days, or read by a new adapter,
  is a baseline (`hosted/source_recovery.py`): its undated postings are never
  announced, and users with recent openings off get no match for them. A posting
  it reads that is over seven days old (UTC calendar days) is marked
  `recovery_history_at`: shown, never announced, then or later, including as a
  new row for its requisition (`carry_history`). It works only
  while the identity shadow is on, which writes the history it reads.
- A location that only counts places (`2 Locations`) stays eligible and shown.
  Email is withheld from people who asked for the US, not the match, when the
  Workday address leads abroad and the listing states no US location
  (`us_location_unconfirmed`); it may follow once, within seven days, when one
  is confirmed (`location_holds`). Delivery never withdraws a queued alert for
  this. The monitor skips
  exactly the held matches (`location_held_at`).
- After a location rule change, run `location_backfill` with collection paused:
  postings it newly shows are marked history, never announced. Report-only
  unless `--apply --reviewed`; keep the manifest for `--undo`.
- `data_cleanup` is manual and report-only unless given `--apply --reviewed`.
  Unknown availability is never evidence that a posting closed.
- A direct read that cannot prove the whole board (shifting pages, a failed
  later page) is published `incomplete`, never `complete`; it retires nothing.
  Validate a whole response before judging its pagination: schema errors, two
  different postings under one ID, and more rows than its total fail closed. A
  later refusal or challenge is a failure, never a partial read. Lam also fails
  an unsettled read that gave one requisition two posting IDs.
  Eightfold keeps an identical posting repeated across pages once, incomplete.

## Current integration

- `product-mvp` is the hosted multi-user product branch.
- Current product work measures current source coverage and expands it through
  evidence-backed, isolated source changes. The coverage audit is read-only.
- The 46-company Big Tech expansion and subsequent existing-adapter additions
  now include the authoritative ATS behind secondary career frontends. Keep
  Sony excluded after its inconsistent duplicate identity response, and keep
  the renamed Everpure board separate from a `Pure Storage` company identity.
- The Eightfold adapter remains Netflix-legacy-only. PCSX stays unsupported, so
  Qualcomm, Lam Research, and Micron remain excluded; Nutanix is Jobvite.
- Phase 3A is complete, and Phase 3B scheduling and automation remain paused.
- The required shared correctness and architecture migration from
  `internal-tool` is complete. Evaluate future internal commits individually;
  they are not a migration queue.
- Internal-only personal/alumni behavior, shadow tracking, and scheduling or
  workflow changes remain excluded from this branch.
- Applicable shared fixes must still arrive as reviewed, isolated commits.

## Hosted per-user matching (Phase 2B)

- `hosted_user_job_matches` (Alembic `20260803_0003`) stores one durable row per
  `(user_id, job_id)` with bounded JSONB reasons, `matched_at`,
  `last_matched_at`, and nullable `no_longer_matches_at`, `saved_at`, and
  `dismissed_at`. Rows cascade with the account and are never deleted when
  preferences change.
- `hosted/matching.py` is pure and database-free. All hard constraints must
  pass: watched and unpaused company, open job, selected hosted role,
  location/remote compatibility, then season compatibility. Never use watcher
  fit scores, LLM or fuzzy ranking, resume inference, personalized ranking,
  alert frequency, the global pause, or email-delivery settings.
- Role tracks beyond the nine `role_id`s live only in
  `internship_signal/domain/role_taxonomy.json` (Alembic `20261224_0014`,
  `role_tracks` JSONB). They are title-only and conservative, off unless
  `HOSTED_ROLE_TAXONOMY=on`, never preselected, and never change a stored row's
  legacy `role_id`; rows only a track can place store `role_id='expanded'`.
  Do not restate the rules in the frontend or watcher.
  With it on, the title has its say over a legacy technical category for new
  postings (`job_mapper.title_checked_role`); stored rows keep theirs.
- An employer's industry (`internship_signal/domain/employer_industries.json`,
  every watched company) says what it does, never which profession a posting is;
  matching does not read it.
- `GET /api/match-explanation` (`hosted/match_explain.py`) is read only and
  uses the matching and admission rules themselves. Matches lists every watched
  company and chosen role with counts, zero included.
- Season is derived from posting titles only; titles without season evidence
  stay compatible, matching the repository rule that ambiguity passes.
  `include_remote=false` excludes remote postings outright.
- Reasons use allowlisted codes carrying only catalog identifiers. Never store
  descriptions, raw preference payloads, secrets, or source metadata.
- `hosted/match_service.py` reconciles by job (import) and by user
  (preferences, company watches), restricting candidates by company watch and
  existing rows rather than scanning all users by all jobs. Repeat passes with
  unchanged inputs write nothing.
- Import reconciliation runs inside the job-persistence transaction.
  `matches_created` counts only newly inserted rows — never reactivations,
  timestamp-only updates, or saved/dismissed changes — and `already_imported`
  changes no rows or timestamps.
- `GET /api/matches`, `GET /api/matches/{id}`, and `PATCH /api/matches/{id}`
  are ownership-scoped: another user's UUID returns the ordinary 404. The list
  defaults to active, undismissed matches with bounded `view`, `limit`, and
  `offset`. PATCH accepts only strict-boolean `saved`/`dismissed`.
- Save and dismiss are independent states; dismissing never clears a save.
- Live frontend mode calls the real endpoints; mock mode keeps working and must
  display the demo-data banner, which live mode must never show.
- Emailed links carry a one-time token in the address: the frontend web server
  keeps `--no-request-logging` so tokens never reach its logs.

## Hosted notification delivery (Phase 3A)

- Import notification enqueueing runs in the same PostgreSQL transaction
  as job persistence and Phase 2B reconciliation. Only genuinely new openings
  (`new_opening_match_ids`) for active, verified, unpaused users create
  items; reconciliation, reactivation, and `already_imported` never enqueue
  backlog. The one recent-openings catch-up digest per newly watched company
  is queued only through `app.hosted.catch_up` (`kind='catch_up'` batches,
  `source_catch_up_id` items); never enqueue every created match. An older
  opening shown through `HOSTED_CATCH_UP_LISTED_DAYS` needs a direct sighting
  in 48 hours not contradicted since, and is never emailed (`admit_listed`
  applies it once to existing watchers).
- `hosted_notification_batches`, `hosted_notification_items`, and
  `hosted_notification_attempts` own delivery state. As-detected batches group
  by user/import; three-hour and daily batches use rolling windows from the
  first item. Only unclaimed pending batches accept new items.
- `python -m app.hosted.deliver_notifications --limit 25` is one-shot. Claims
  use `FOR UPDATE SKIP LOCKED`, random tokens, and 10-minute leases, with no
  transaction held during SMTP. Expiry before submission returns to pending;
  expiry after `send_started_at` becomes non-retryable `uncertain`.
- Retryable failures wait 1, 5, 15, then 60 minutes and stop after five
  attempts. A used-up Resend quota is not an attempt: the batch waits for the
  next UTC day (monthly: 6 hours); postings expire after 14 days, not the
  batch. `delivery_policy.py` holds the rules the worker and guard share; keep
  them identical. With a daily limit set, passes take turns under an advisory
  lock, unresolved sends count, and one user gets at most a tenth of the limit.
  Permanent failures stop immediately; ambiguous post-submission
  outcomes are never automatically retried. Store only allowlisted codes and
  reuse the batch's deterministic Message-ID, also as Resend's idempotency key.
- A late email (`delivery_policy.put_off` / `outlived_its_window`) leaves out
  applied postings; an accepted SMTP message stays sent whatever QUIT does.
- Delivery revalidates account, preferences, matches, and open jobs. Digests
  use the hosted SMTP settings, resolve the verified address at send time, and
  never store/log recipients, bodies, raw SMTP errors, descriptions, or source
  metadata. Watcher SQLite and watcher email state remain separate.
- `DELETE /api/me` permanently deletes the session's account under CSRF
  (exact `Origin` plus `X-FindSooner-CSRF`) and password checks, by deleting
  the `hosted_users` row. Every new account-owned table must reach
  `hosted_users` through `ON DELETE CASCADE`; shared job tables must not.

## Browser security headers

- Every API response carries nosniff, frame denial and no-referrer, plus a
  deny-all CSP and no-store under `/api/`; HSTS follows
  `HOSTED_SECURE_COOKIES`, and API docs are off on Railway.
- The built site's headers come from `frontend/securityHeaders.js`
  (`dist/serve.json`). Loading anything from a new origin needs a CSP change
  there; inline scripts and style attributes are refused.
## Anonymous and cross-site requests

- Every request that sends account mail passes `hosted/request_limits.py`: a
  service-wide mail ceiling, plus a per-visitor limit keyed on a digest of
  `CF-Connecting-IP`. Never store or log the address.
- A route that writes with the session cookie uses `refuse_foreign_origin`;
  destructive ones use `require_trusted_origin`.
## Shared browsers

- Signing out, deleting, a 401, signing in and an account change in another tab
  all go through `forgetAccount` in `frontend/src/App.jsx`. New account state or
  browser storage must be cleared there, and late answers for an earlier account
  dropped (`session`).
- Emailed link tokens leave the address bar once read.
## Database roles

- `python -m app.hosted.app_role` makes `findsooner_app` (not a superuser) own
  the schema, so services and migrations can sign in as it. Switching a
  service's database URL is a separately approved production step.

## Onboarding and watchlist

- Setup replaces preferences and the watchlist, so it is offered only while an
  account watches nothing. Drafts keep only selectable employers, and a save
  refused for an unsupported one returns to the company list.
- `WATCHLIST_LIMIT` (200) matches `WatchlistUpdate`; every way of adding must
  respect it before a request is sent.
- At 760px and below, setup's company step shows the search and list above the
  suggestions; wider screens keep suggestions first.

## Required every prompt

- After every user prompt, update the root `agents.md`, `claude.md`, and
  `.gitignore`. Keep them concise, synchronized, and relevant.
- Preserve unrelated user changes. Do not create case-variant instruction files
  or duplicate watcher handoffs.

## Sources of truth

- Before watcher work, read `WATCHER_SPEC.md` in full.
- Use `WATCHER_PROGRESS.md` for current status, `README.md` for operations, and
  `evaluation/README.md` for scoring-benchmark instructions.
- Record watcher progress only in the root `WATCHER_PROGRESS.md`.

## Architecture and ownership

The paths below are the current ownership map for `product-mvp`; current code
wins over historical documentation. Preserve product-specific backend, hosted,
and frontend ownership described elsewhere in this guide and in
`backend/HOSTED_BACKEND.md` and `frontend/HOSTED_API.md`.

### Neutral domain

`internship_signal/domain/` is the dependency-neutral layer shared by backend
and watcher:

- `jobs.py` owns the canonical job schema;
- `identity.py` owns shared company, title, and URL identity normalization;
- `eligibility.py` owns shared categorical eligibility definitions and reason
  codes.

Imports flow `watcher → domain ← backend`. Domain modules must not import
watcher or backend orchestration. Move only genuinely shared, dependency-light
primitives there; scoring, dedupe orchestration, APIs, persistence, and watcher
operations stay with their existing application owners.

### Watcher configuration

In `watcher/config/`, `models.py` owns dataclasses and value objects, `env.py`
owns dotenv/environment loading and coercion, `loader.py` owns watchlist/YAML
loading and config construction, and `validation.py` owns validation policy.
`__init__.py` is the env-first compatibility facade only. Add behavior to its
canonical owner and preserve legacy imports through explicit re-exports.

### Source layer

In `watcher/sources/`, ownership is:

- `contracts.py`: source contracts, response types, and exceptions;
- `diagnostics.py`: direct-source diagnostics and diagnostic mixins;
- `direct.py`: the narrow shared record-parsing call and single-payload
  diagnostic lifecycle used only where provider semantics match;
- `transport.py`: HTTP requests, response decoding, and failure
  classification;
- `parsing.py`: shared record parsing and schema diagnostics;
- `rows.py`: canonical source-row construction;
- `sanitize.py`: total source diagnostic, URL, body, and text sanitization;
- `retry.py`: the narrow shared bounded-retry primitive;
- `registry.py`: the sole direct-adapter registry and construction authority;
- `base.py`: compatibility re-exports only;
- provider modules: provider-specific requests, pagination, parsing,
  completeness, retry interpretation, and diagnostics.

Canonical source modules must import their real owners rather than route
through `base.py`, and `base.py` must not gain implementation. Adapters publish
`DirectSourceDiagnostics`; collection consumes that shared contract rather than
provider-private fields. Keep distinct provider retry behavior local when it
does not match `retry.py` instead of weakening either contract.

`watcher.sources` is the lazy compatibility facade. Preserve its documented
exports, canonical object identity, `__getattr__` caching, explicit support
submodule imports, and lightweight leaf imports; do not import the registry or
all adapters merely to populate the package namespace.

### Watcher execution

`watcher/collection.py` owns source execution, outcomes, attempts, and
collection diagnostics/stats. `watcher/pipeline.py` owns `run_once` orchestration
and stage sequencing. `watcher/reporting.py` owns console reports, health-report
output, and the application heartbeat; `watcher/cli.py` owns argument parsing
and startup; `watcher/run_logging.py` owns the stable logger and timing helper.
`watcher/run.py` is the stable entry point and compatibility facade only. Patch
the module that owns and uses a binding, not its re-export in `run.py`.

### Health subsystem and text safety

In `watcher/health/`, `models.py` owns records/constants, `sanitize.py` total
health sanitizers, `state.py` keys/transitions, `coverage.py` per-run and
read-only product coverage classification, `store.py` persistence and
read-only health snapshots, `policy.py` alert policy, and `rendering.py`
message text,
`service.py` alert/delivery orchestration and SMTP, and `report.py` health
artifacts, workflow output, heartbeat, and CLI reporting.
`watcher/source_health.py` and `watcher/health_alerts.py` are compatibility
facades. New health behavior belongs in its canonical `watcher.health.*` owner,
with facade paths retained through re-exports where needed.

`watcher/text_safety.py` owns only dependency-free safe text and exception
conversion for failure paths. Keep it narrow and total rather than turning it
into a general utility module.

### General boundary rules

1. Put implementation in its semantic owner, not a compatibility facade.
2. Keep one canonical schema, registry, policy, constant set, or normalizer;
   preserve legacy paths with re-exports rather than duplicate implementations.
3. Lower layers must not depend on orchestration or service layers.
4. Keep provider-specific behavior in provider adapters; collection and health
   consume shared contracts.
5. Share an abstraction only when caller semantics genuinely match. Similar
   syntax alone is not a reason to merge distinct policies or retry behavior.
6. Preserve public and intentional test/script seams during structural moves.
7. Keep behavior-preserving refactors isolated from redesign and unrelated
   cleanup, with focused parity tests.
8. Add focused architectural guard tests when an import, dependency, registry,
   facade, or ownership boundary is important enough to preserve.

### Canonical routing

| Change | Canonical owner |
| --- | --- |
| canonical job schema | `internship_signal/domain/jobs.py` |
| shared identity normalizer | `internship_signal/domain/identity.py` |
| categorical eligibility definition | `internship_signal/domain/eligibility.py` |
| config model/value object | `watcher/config/models.py` |
| dotenv or environment parsing | `watcher/config/env.py` |
| watchlist/YAML loading | `watcher/config/loader.py` |
| config validation | `watcher/config/validation.py` |
| source contract or exception | `watcher/sources/contracts.py` |
| direct-source diagnostics | `watcher/sources/diagnostics.py` |
| matching direct-record lifecycle | `watcher/sources/direct.py` |
| HTTP source plumbing | `watcher/sources/transport.py` |
| shared source parsing | `watcher/sources/parsing.py` |
| canonical source row | `watcher/sources/rows.py` |
| source diagnostic sanitization | `watcher/sources/sanitize.py` |
| shared bounded retry | `watcher/sources/retry.py` |
| direct-adapter registration | `watcher/sources/registry.py` |
| provider-specific behavior | provider module in `watcher/sources/` |
| collection execution/outcome | `watcher/collection.py` |
| run orchestration | `watcher/pipeline.py` |
| report or heartbeat output | `watcher/reporting.py` |
| watcher startup/CLI | `watcher/cli.py` |
| stable run logging/timing | `watcher/run_logging.py` |
| health record or constant | `watcher/health/models.py` |
| health sanitization | `watcher/health/sanitize.py` |
| health state/transition | `watcher/health/state.py` |
| health coverage | `watcher/health/coverage.py` |
| health persistence | `watcher/health/store.py` |
| health alert policy | `watcher/health/policy.py` |
| health rendering | `watcher/health/rendering.py` |
| health delivery orchestration | `watcher/health/service.py` |
| health artifact/CLI report | `watcher/health/report.py` |
| failure-path text conversion | `watcher/text_safety.py` |

## Scope and architecture

- `internship_signal/domain/` owns dependency-light concepts shared by backend
  and watcher: canonical job columns, identity normalizers, and categorical
  eligibility reason codes. It imports neither application layer; legacy
  backend owners re-export the same objects.
- Change only the layer the user requested. Do not add adapters, scheduling, or
  workflow changes without explicit scope.
- Keep CSV parsing/cleaning in `backend/app/ingest.py::process_csv`.
- Keep canonical-row scoring in `backend/app/ingest.py::analyze_rows`. Reuse
  backend classification, salary parsing, signals, dedupe, scoring, and IDs.
- Preserve `process_csv` output shape, cleaning report, scoring, and ordering.
- `backend/app/ask.py` is deterministic. Backend-specific queries require a
  backend-adjacent `role_track` or the existing `backend_focus` signal.
- Keep all text I/O explicitly UTF-8.

## Backend safety

- Use `backend/app/main.py::_json_object` for JSON endpoints. Malformed or
  excessively nested JSON, non-object bodies, and non-string
  `csv_text`/`question` values are HTTP 400.
- Multipart `file` must be an upload. CSV input is limited to 10 MiB; oversized
  input is HTTP 413.
- Keep frontend CSV formula-injection protection.
- Invalid optional `KNOWN_COMPANIES_PATH` data falls back to built-ins.

## Watcher config and sources

- `watcher/config/env.py` owns dotenv loading, environment-derived settings,
  and their coercion helpers; it loads dotenv before evaluating
  `DEFAULT_SEEN_DB_PATH`, while explicit process values win.
- `watcher/config/models.py` owns the dependency-light configuration
  dataclasses and intrinsic constants. `watcher/config/loader.py` owns
  watchlist/YAML parsing and config construction; `watcher/config/validation.py`
  owns validation and derives direct ATS support from the source registry. The
  final `watcher.config` facade explicitly re-exports the supported surface and
  imports `env.py` first; config submodules use relative owner imports and no
  transitional implementation module remains.
- Production watchlists require nonblank `defaults.terms`. Company overrides
  may inherit but may not be empty.
- GitHub feed URLs must be nonblank HTTP(S), credential-free, and distinct
  after removing query/fragment. Do not hard-code recruiting-year feeds.
- GitHub backstops use typed `github_listing_sources`; keep legacy
  `github_listing_urls` compatible. Merge direct ATS, Simplify JSON, then
  Markdown sources by fixed priority, independent of configuration order.
- Markdown `Added` dates are source metadata, never employer `date_posted`;
  source markers may add restrictions but lower-priority closed state must not
  override an active direct posting.
- Source provenance keys off `extra.source_adapter`, which `make_row` always
  sets. CSV `extra` holds unmapped user columns (a `source` column collides with
  the `source_url` alias) and must never drive dedupe ordering or provenance.
- `watcher/sources/registry.py` is the single registration point for direct
  ATS adapters and runtime construction. Config validation derives its direct
  values from `DIRECT_ATS`; `bespoke` and `github_only` remain non-direct.
- Shared source ownership is split across `contracts.py`, `diagnostics.py`,
  `direct.py`, `transport.py`, `parsing.py`, `rows.py`, and `sanitize.py`;
  `base.py` is the compatibility facade and `retry.py` owns bounded retry
  mechanics. `direct.py` shares only identical record-parsing and
  single-payload diagnostic lifecycle; provider-specific pagination, retry,
  fallback, completeness, and dedupe remain in adapters. The
  `watcher.sources` package facade resolves and caches its documented exports
  lazily, so low-level and individual-adapter imports do not load unrelated
  adapters. Workday's registry entry alone requests the shared pacer.
- Adapters live in `watcher/sources/`, return canonical rows, and set
  `extra.source` plus `extra.source_adapter`. GitHub rows also keep safe
  `extra.feed_url`.
- Retain valid postings from mixed malformed payloads and emit one bounded
  warning. Nonempty all-malformed payloads fail. Paginated sources reject
  repeated pages.
- Apple is direct-complete only from one official `newest` walk in which every
  response, including bounded tie-repair re-reads, reports one unchanged
  `totalRecords` and the unique posting ids reach it. Its zero-total empty
  envelope is retried boundedly and never accepted as an empty board; a moved
  total restarts from page one (at most three walks) and pages are never mixed
  across walks. `locationAsc` and the Students team filter are not usable.
- Adapter tests use saved fixtures and never the network. Verify live endpoints
  manually before adding or changing an adapter, then save a safe fixture.
- TalentBrew `talentbrew_listing: sitemap` collects early-career job pages from
  the official sitemap, for boards whose search path robots.txt disallows or
  whose category facet is gone; omit the category keys. A page with no JSON-LD
  at all is read from its rendered job block; broken JSON-LD still fails. A
  sitemap must be one complete URL set, and a job page whose job-page URL or job
  module names another posting is left out as incomplete.
- `watcher.detect` is manual-only and must never fabricate ATS settings.
- The hosted importer analyzes only rows `job_mapper.requires_analysis`
  accepts, after dedupe and ID assignment. Any new mapper rule that reads
  analysis output before skipping a row belongs after that check.
- A rested source (`HOSTED_FAILING_SOURCE_REST`) is recorded as unattempted:
  never treat it as success, recovery or evidence that a posting is gone.
- Read a site's terms as well as robots.txt before adding or restoring a source.
  Where they bar automated access, or nobody can read them, set
  `collection_suspended` (nothing is requested; stored jobs are kept).

## Watcher run, scoring, and state

- Watcher timing uses `time.perf_counter()` and stable INFO
  `SOURCE-TIMING`/`STAGE-TIMING` logs emitted from `finally`; keep identifiers
  URL/secret-free, show three decimals, and do not alter heartbeat schemas or
  watcher behavior.
- Performance audits distinguish offline pytest time from live watcher time;
  use timing logs, test durations, and isolated profiles before proposing an
  optimization, and keep diagnosis read-only unless a fix is requested.
- Analysis optimizations reuse a per-posting text/match context and one
  compiled profile-skill matcher per loaded profile; context-free callers and
  serialized scoring output must remain exactly compatible.
- Benchmark analysis changes offline at 500, 1,000, and 2,000 representative
  rows without adding prefilters, collection concurrency, pagination changes,
  or source-comparison redesign.
- Persistent analysis caching is watcher-owned in a dedicated rebuildable
  SQLite database beside durable state; backend analysis stays pure and
  cache-independent, fingerprints are deterministic/versioned, and
  current-date scoring always runs for every deduplicated row.
- Cache corruption, schema mismatch, or SQLite failure is nonfatal and falls
  back to fresh analysis; batch reads, transactional writes, and one bounded
  30-day cleanup per run must preserve byte-identical jobs and dedupe reports.
- `watcher/collection.py` fetches direct sources before GitHub so backend
  dedupe keeps direct provenance. `bespoke` and `github_only` skip direct
  fetching.
- Collection concurrency is opt-in in the application, whose default is
  `serial`; scheduled production explicitly selects `concurrent`. Validate
  global workers (1-16), Workday concurrency (1-5), and per-origin concurrency
  (1-4), with neither scoped limit exceeding the worker pool.
- Plan in configuration order, isolate adapters and mutable diagnostics per
  worker, share only the Workday pacer, and reduce outcomes in plan order.
  Replay creates no executor or network work; executors must shut down cleanly.
- Record actual Workday starts with a monotonic clock after pacing and directly
  before fetch. Sleep without holding the pacer lock. Keep interval, count,
  spacing statistics, numeric violations, and sanitized relative offsets only
  in private canary reports—not snapshots, SQLite, health, heartbeat, or email.
- Validate serial/concurrent batch and snapshot equivalence, ordering, limits,
  isolation, pacing, and zero state writes before promotion.
- In `collect_rows`, only `None` means “construct defaults.” Preserve explicit
  empty injected sources.
- Watcher code must not compute scores or IDs. Backend scoring owns
  `fit_score`, role track, eligibility, explanations, actions, and degree
  decisions.
- `watcher/eligibility.py` is the only watcher-side target-role/degree wrapper;
  `watcher/filters.py` then requires eligible, positive-fit, open
  internships/co-ops and applies optional `min_score`.
- Categorical student eligibility exclusions live only in
  `watcher/eligibility.py`. Exclude clear mandatory `phd_only`,
  `graduate_only`, `freshman_only`, and `returning_intern_only` restrictions;
  mixed, preferred, incidental, and ambiguous evidence remains eligible.
- Operational terms such as `master data`, `master record`, and
  `master schedule` are not graduate-degree evidence; bare `master` requires
  explicit degree, program, student, or candidate context.
  Apply categorical rules only after internship/student-program and open-status
  checks; traces retain mandatory, negation, and mixed-evidence diagnostics.
- `watcher/eligibility.py::assess_us_location` owns the conservative location
  gate. Explicit U.S. evidence wins across multiple locations; explicit
  foreign country/region evidence yields `outside_us`; ambiguous text passes.
  Prefer already-collected structured country/location metadata over
  free-form text, keep city-only evidence ambiguous, and preserve diagnostic
  evidence. The one exception: a location field made only of listed foreign
  cities (and qualifiers that cannot be a US place) is `outside_us`; any
  unrecognised part, including a US state code, leaves it ambiguous. So do a
  state beside a ZIP code, a US place set off by a dash or brackets, and an
  uncounted place ("+2 more").
  A place listed in the location field counts on its own: a foreign one beside
  it, or another office in the description, does not hide it. A description
  saying this role is based, or needs work rights, abroad still does when the
  location line itself names nowhere foreign. `Malta, NY` is the town.
  Location eligibility must not change backend fit scores, actions, or roles.
- Graduate/advanced-degree internships are excluded from digests with
  `watcher_eligible=false` and `fit_score=0`.
- Role classification prioritizes title and core duties over incidental
  keywords. Admit technical AI-integration, digital-solutions, quant, product,
  and umbrella-program roles only with explicit central technical evidence;
  physical engineering, consumer research, and manufacturing quality remain
  excluded.
- IT support, quality/test, and solutions engineering are deliberate
  low-priority exceptions capped around 20 unless explicitly changed.
- `watcher/season.py` warns on non-`ok` season status but never blocks direct
  collection.
- `watcher/seen_store.py` uses analyzed job IDs. GitHub/direct sightings of the
  same job are not new. Batch marking is transactional.
- Mark emailed only after a successful live send; explicit `--prime-seen`
  writes the separate priming marker.
- Dry runs never change notification state. Explicit priming uses a distinct
  persisted marker, while live sends populate `emailed_at` only after success;
  legacy rows with neither marker remain pending.
- Collection dedupe and seen suppression share one posting-identity policy:
  stable source requisition ID, then posting-specific normalized URL, then a
  conservative company/title/location fallback. Generic URLs never collapse
  distinct stable requisitions. One requisition on two different pages with
  readable places in common nowhere stays two openings (`backend/app/places.py`);
  one Workday requisition behind a locale or career-site path is one opening, and
  only a one- or two-digit URL suffix marks a repost. IBM's `en_US` page and
  Siemens' Avature host count as the employer's own page only for a link that
  names one posting as that adapter writes it. Other observed second addresses
  (TikTok and ByteDance links, iCIMS portal and mirror hosts, Workday site-name
  capitals, `icims=1` on the watched iCIMS career sites only) compare the same
  way; any other host compares unchanged. iCIMS postings compare by
  portal posting number (copies included), not URL; only the full slug route
  may prove anything to the guard.
- `watcher_job_id` names a company/title/city family, not an opening. Hosted
  import writes a row only on positive proof (`hosted/row_ownership.py`);
  anything unproven gets its own row, stored IDs are never rewritten, a sighting
  never erases identity evidence it omits, and every import takes the lock.
  Contradiction rules and source-ID scoping live in `dedupe.py` and bind
  collection, import and the guard alike. Rolling back past this needs every
  import paused first (`backend/HOSTED_BACKEND.md`).
- A counted location ("2 Locations", or none) is not a place. It may join rows
  across ID families only on the same page, requisition number and title; it
  never replaces stated places, and two rows already stored stay two rows.
- A direct iCIMS portal number is one posting, edited in place: its only
  listing in a collection updates the row on the same page whatever the title
  and location now say. No other source gets this.
- Every registered direct adapter is named in `source_metadata`; only the
  notification guard's `PROOF_ADAPTERS` prove anything, and only a sent alert
  may withhold, when its row's recorded identities, compared inside provider and
  tenant, all name this posting, at least one from before the send. A source key
  (company and adapter) never proves a number's scope alone.
- Listing freshness dates a job-list sighting only by that list's own attempt;
  `last_seen_at` can show "stale" but is never shown as a sighting date.
- A successful transport is not coverage. `hosted/source_coverage.py` owns the
  suspect rule: a full result that is empty after the source ever had rows, or
  under 30% of its 14-day mean (baseline 10 or more), proves no posting gone
  and keeps no source healthy. Nothing is closed because a result is suspect.
- `HOSTED-COVERAGE` lines (`hosted/coverage_report.py`) announce only changes
  into or out of suspect, failing, or unattempted, against the previous
  collection; one suspect result is never trusted but is not yet announced. A
  held or unattempted source is never reported recovered. The notification guard
  keeps counting a suspect absence, so the rule never withholds more. Recheck
  thresholds against recorded history before changing them.
- Observation retention (`hosted/observation_retention.py`) is a manual,
  dry-run-first command and is not scheduled; keep each source's last row with
  postings and all feed rows.
- Digest policy: no default score gate; exclude ineligible jobs; sort by fit,
  generic score, role priority, company, and title; send nothing for zero new
  matches.
- `watcher.audit` is read-only: state-only and coverage modes make no requests,
  live mode reuses normal collection/analysis with email and priming disabled,
  and no mode may mutate `seen` or health history. Coverage trusts only
  persisted successful direct health; global GitHub health is not
  company-level listing evidence.
- Source comparison computes lightweight outcomes/counts for every job, then
  selects details before building and sanitizing rich traces. The report owns
  deterministic eligible/anomaly/non-routine/routine-sample retention; the
  store persists selected entries without a second policy pass. Decisive early
  reasons defer rich-only location/notification expansion until selection.
  Keep 30 aggregate runs and three detail runs.
  Health-alert
  fingerprints/cooldowns use dedicated tables, never `seen`; health SMTP is
  independently configured and cannot affect match-email delivery or marking.

## Alumni and private data

- Alumni data is additive only: never gate, reorder, or rescore jobs.
- Ignore private/generated payloads, not reusable helper scripts or test
  fixtures; new code and fixtures must remain visible for review.
- Loading priority is compact JSON env/text/path, then CSV env/path. Live sends
  require usable alumni data; dry runs may report matching disabled.
- Matching order is normalized exact, built-in aliases, watchlist
  aliases/`alumni_match`, then conservative fuzzy fallback.
- Keep `.env`, `private/`, alumni files, SQLite state, health/probe reports,
  downloaded or extracted Actions diagnostics, and `evaluation/private/` out
  of Git. Never log private contacts or SMTP recipients.

## Source health and Workday

- Canonical modules under `watcher/health/` are pure and make no network
  requests; `watcher/source_health.py` is their compatibility facade. Record
  one direct outcome per company and one outcome per GitHub feed per run.
- Health state shares `seen.sqlite`; writes are transactional and must not alter
  `seen`. Initialization is not a transition. Health is nonfatal and does not
  affect email or seen marking.
- Track every configured GitHub source independently; a valid parsed feed is
  healthy even when watchlist filtering yields no matches.
- Direct state is exactly `healthy_with_listings`, `healthy_empty`, `degraded`,
  `failed`, `not_configured`, or `unknown`. Bounded adapter diagnostics decide
  completeness; snapshots write schema v3 and load v2 with unknown diagnostics.
- Workday continuation failures and repeated pages preserve prior usable rows
  but mark collection incomplete/degraded; a first-page failure stays fatal.
- Sanitize stored/logged errors, feed labels, keys, reports, annotations, and
  heartbeats. Never include credentials or raw query strings.
- Sanitizers must be total. `sanitize_error`, `sanitize_feed_label`, and
  `sources/base.py::_safe_url` run over arbitrary failure text, so guard both
  `urlsplit` and `parsed.port`; a malformed URL must never abort a run.
- Workday logs only safe metadata; never bodies, cookies, sensitive headers,
  tokens, or challenge content. HTML is a fetch failure, not an empty board.
- Workday retries only transient failures, with three total attempts, bounded
  backoff, capped `Retry-After`, and instance-local tenant pacing. Do not retry
  config or valid-JSON schema failures.
- Do not use cookies, proxies, CAPTCHA bypass, browser automation, or other
  anti-bot evasion. Do not reset `watcher-data`, seen rows, or health history.
- `WATCHER_WORKDAY_ACCESS=hold` sends no Workday request (unset is `normal`;
  empty or unknown values fail). Held tenants are not attempted
  (`workday_hold`): stored health is unchanged and nothing is closed, alerted,
  or resolved for them. A hold does not change job matching: a feed copy titled
  differently from its Workday posting becomes a second job and alert
  (accepted). See `WATCHER_SPEC.md` section 4.
- Transport probes use `scripts/probe_workday_transport.py`, set
  `WATCHER_SEND_EMAIL=0`, use no production state, and never prime seen jobs.

## Workflow and benchmark

- The workflow persists `seen.sqlite` on `watcher-data`. Priming uses
  `send_email=false`; the isolated Workday probe uses no state, alumni, or SMTP.
- Rollout verification must dispatch with internship email, priming, Workday
  probe, and health email disabled; preserve notification timestamps and restore
  preexisting repository variables before enabling conservative health alerts.
- Preserve every application `HEARTBEAT:` field. Final workflow diagnostics
  may append scheduled-delivery and persistence fields; a missing heartbeat or
  corrupt seen-store is fatal, while source failures remain warnings.
- Scheduled send configuration distinguishes recognized true/false,
  missing/blank, and invalid values. Disabled schedules warn with the pending
  count; intentional manual dry runs do not receive that warning.
- Benchmark export uses `collect_rows()` then `analyze_rows()`. Candidates use
  only `is_internship()` and `is_open()`, never `filter_matches()`.
- Keep international rows in frozen benchmark exports. Current benchmark
  predictions apply the same production watcher eligibility helper while
  preserving scoring and ranking diagnostics.
- Treat every existing `scoring_20260724_*` artifact as immutable. Build the
  separate U.S. role-fit set with `build_us_rolefit_benchmark.py`; its candidate
  pool includes only `us`/`ambiguous` location decisions and its cohorts are
  `random`, `likely_match`, and `difficult_negative`.
- Freeze U.S. role-fit artifacts only from a clean committed implementation;
  require `git_dirty=false`, verify frozen-input hashes, and compare any rebuild
  against the prior exact IDs, memberships, and location-status distribution.
- Benchmarking is measurement only: do not change scoring behavior. Keep labels
  blind, sampling deterministic, frozen rows whitelisted, and evaluation
  offline with exact IDs/date. Only the random cohort supports headline
  population metrics.
- Benchmark labels use required `human_eligible` values `yes`, `no`, or
  `uncertain`; role track, exclusion reason, and notes remain optional.
  Uncertain rows are counted but excluded from binary metrics.
- Store benchmark output only in `evaluation/private/`; never load alumni, send
  email, use seen state, touch `watcher-data`, or upload artifacts.

## Validation

Backend and watcher:

```bash
PYTHONPATH=.:backend backend/venv/Scripts/python.exe -m pytest backend/tests watcher/tests -q
PYTHONPATH=.:backend python3 -m compileall -q internship_signal backend watcher scripts
```

WSL fallback for the Windows virtualenv:

```bash
cmd.exe /C "cd /D C:\Users\burst\internship-signal && set PYTHONPATH=C:\Users\burst\internship-signal;C:\Users\burst\internship-signal\backend && backend\venv\Scripts\python.exe -m pytest backend\tests watcher\tests -q"
```

Frontend:

```bash
cd frontend
npm test
npm run build
```

If WSL Node fails on `/mnt/c`, run:

```bash
cmd.exe /C "cd /D C:\Users\burst\internship-signal\frontend && npm test -- --run && npm run build"
```

Always finish with:

```bash
git diff --check
git status --short --ignored
```

- Bug audits require a reproducible failure or clear violated invariant. Add a
  regression test before fixing behavior; do not change code for style alone.
- Keep the current watcher-audit fix separate from hosted UI/auth fixes, and
  preserve every pre-existing dirty hunk in both worktrees.
- Local commits stay on their dedicated watcher and hosted branches; never
  push them without a separate explicit request.
- Push dedicated branches by explicit name with normal upstream tracking;
  never force-push or substitute another branch.
- When Windows Git cannot resolve a WSL-created worktree pointer, push the
  named shared branch through the valid original checkout without repairing it.
- A branch push is complete only when `ls-remote` reports the intended full
  commit SHA; failed read-only worktree attempts do not alter repository state.
- Main integrations start from a freshly fetched `origin/main`, merge the
  named feature branch, and exclude unrelated local-main-only commits.
- Repository-wide readability cleanup must preserve public shapes, ordering,
  logs, and side effects; consolidate duplication only after tests cover every
  caller.
- Cleanup audits require an executable failure or a clearly demonstrated
  invariant violation before behavior changes. Remove code only after caller
  searches and regression tests prove it is redundant or unreachable.
- Parallel handoffs preserve dirty work on a unique branch without stashing,
  resetting, cleaning, or touching another worktree; stage only owned paths or
  hunks.
- Holdout construction is two-stage: commit reusable tooling first, then
  collect from that exact clean SHA. Exclude both prior benchmarks by stable
  ID, normalized URL, and fallback key without reading their human labels.
- Collection snapshots are immutable, versioned gzip JSON batches produced by
  live collection and consumed by the same post-collection pipeline as live
  runs; writes are atomic and loaded structures are validated before analysis.
  Save, validate and load work a row or a chunk at a time, never on one string
  for the whole batch (`watcher/streaming_json.py`).
- Snapshot fingerprints include only collection-affecting watchlist/source
  configuration. Scoring, profile, filtering, alumni, email, and analysis-cache
  changes remain replay-compatible.
- Replay is network-free and operationally side-effect-free: never email,
  prime or mark seen, persist source health/comparison, or send health alerts.
  It may read/write the static-analysis cache and build diagnostics in memory.
- Replay uses the captured UTC date unless an explicit test date overrides it,
  and collection-configuration mismatches require an explicit CLI override.
- Snapshot benchmarks compare deterministic pipeline outputs and persistent
  state before/after replay; analysis-cache maintenance is replay's only
  permitted write.
- Warm-replay audits use benchmark-only instrumentation, a fixed snapshot/date,
  one warm-up, and at least three measured runs; never add production bypass
  flags while isolating cache, scoring, or source-comparison costs.
- Static scoring-cache artifacts may hold only date-independent eligibility
  evidence and category components; deadline scoring, final decisions, IDs,
  current row/provenance assembly, and sorting always remain dynamic.
- Keep profiler data, snapshots, and generated benchmark reports ignored while
  leaving reusable benchmark scripts, tests, and fixtures trackable.
- Keep rebuildable `analysis-cache.sqlite` transactionally independent from
  durable `seen.sqlite`; only the durable database belongs on `watcher-data`.
- Hosted collection holds one full row copy at a time: release the collected
  batch once its snapshot is saved, and let cached analysis rebuild fallback
  rows from the replayed snapshot (`fresh_rows`) instead of deep-copying. Never
  edit `STATIC_ANALYSIS_MODULES` for hosted memory or telemetry work; any byte
  change there rewrites the whole persistent cache. `kind=memory` timing is
  MiB-only and never fails a run.
- Hosted cache housekeeping (`app.hosted.cache_housekeeping`,
  `HOSTED_ANALYSIS_CACHE_PRUNE=off|report|on`, default off) only deletes rows
  whose `cache_version` differs from the current code version and that are
  past the 48-hour grace period, in bounded committed batches before
  collection. It never touches current-version rows, never raises, and never
  shrinks the file; compaction is a separate, unapproved change.
- `HOSTED_ANALYSIS_CACHE_COMPRESS=on` (off by default) stores cache entries
  zlib-compressed in `chunked_cache.py`; both formats stay readable.
- Hosted cache lookups and stores go through
  `app.hosted.chunked_cache.ChunkedAnalysisCache` (the `cache_factory` of
  `analyze_rows_with_cache`), which calls the deployed methods on chunks of
  `HOSTED_ANALYSIS_CACHE_CHUNK_ROWS` keys (default 10,000; `0` = one
  transaction) to bound the rollback journal. Any failed lookup chunk means no
  hits, as before; never change fingerprinted modules for this.
- BrassRing is anonymous-session only: bootstrap the official TGNewUI board
  page for cookies, request token, encrypted session value, and partner/site
  context; never hardcode transient values or add authentication. Force
  `SortType: JobTitle`, require two consecutive complete snapshots agreeing on
  total and requisition identity before reporting complete, and never treat
  `lastupdated` as a posting date. `JobsCount` is the only total; `TotalJobsCount`
  is always `0` and must be ignored. Accept a posting URL only on the configured
  site, or on a sibling site whose `frmSiteId` is the configured site, always
  with matching host, partner, `PageType`, and `jobid`/`reqid`.
- Taleo Sourcing covers the Oracle Taleo Enterprise Sourcing/SelectMinds
  product only, never Career Section or a shared Taleo/BrassRing base. Bootstrap
  the portal home page for cookies, the hidden `tss-token`, and the published
  site identifier, create one server-side search, then page its JSON listing
  HTML. Require explicit total and current/total page metadata, advancing
  non-repeating pages, a raw count matching the total, and unique posting
  identities; never invent a posting date or fetch detail pages for
  completeness.
- UKG proves completeness from the board's authoritative `totalCount` with
  fixed `Top`/advancing `Skip`, not from repeated whole-board snapshots. Only a
  multi-page crawl runs the extra reverse posted-date pass and requires an
  identical identity set; a single-request crawl is atomic and skips it. The
  board honors `PostedDate` ordering only, needs no cookie or anti-forgery
  token, and all tenants on one UltiPro host share that host's origin limit.
- Shopify's source of record is its own `/careers.data` route, never Ashby.
  Decode the React Router single-fetch payload inside `shopify.py` only, treat a
  missing or structurally changed route payload as a failure rather than an empty
  board, and build canonical posting routes from the title slug and posting UUID.
- Reusable retry mechanics belong to `watcher/sources/retry.py`, never to another
  provider adapter. `retry_delay` backs `RequestRetrier`; `http_retry_delay` is
  the separate Retry-After-aware formula shared by Workday, Oracle HCM, and
  TalentBrew. Provider modules keep only their own orchestration.
- A watchlist company migrates to an existing adapter only on verified
  identity, never on a matching name. Confirm the board's own metadata identity
  (for Greenhouse, the board `name`) against the entry's alumni/watchlist
  evidence, and leave the entry unchanged when the evidence names no single
  company rather than redefining the entity to fit an available board.
- `api.lever.co` asks `Crawl-delay: 1`; keep `LeverSource` paced across workers.
- A source that reads only part of what it lists (TalentBrew sitemap boards)
  never proves a posting gone, however complete its walk was.
- A source outage is forgotten only after a success, never by time passing.
- A delayed alert (put off, retried or combined) leaves out applied postings;
  an on-time one is unchanged. Count alert submissions by attempt start,
  including those in flight across midnight; time quota retries from the request.

- Hosted revision `20261224_0014` is the expand step for role tracks and the
  rollback target for them; keep `PreferencesResponse` tolerant of empty
  `role_ids`.
- `HOSTED_ROLE_TRACKS` releases role families one at a time (same value on every
  service). A family left out is suspended: queued alerts wait, none are sent,
  matches stay. `HOSTED_ROLE_TRACKS_REMOVED` cancels them. Legacy categories are
  never affected.
- Optional-beta defaults (both off unless "on"): `HOSTED_ROLE_TITLE_CHECK` lets
  titles re-file newly collected postings out of legacy categories (collection);
  `HOSTED_ROLE_TRACK_EMAILS` emails matches only a new track made (collection
  and web). Without it those matches show in the app only.
- Wider first-job wording (`career_level.py`) only adds postings or moves an
  internship to new graduate. What it alone recognises is stored as history
  until `HOSTED_STAGE_ALERTS_FROM` (unset means never announce); after it, an
  undated one alerts only if it states a fresh age or its source has since been
  read whole by this wording (`ADMISSION_STAMP`: change it when the wording
  widens). Before rolling back, mark new graduate rows with a degree verdict as
  history (`HOSTED_BACKEND.md`). A season stays an internship's unless the title
  or the TikTok and ByteDance `Regular` type says it dates a full-time hire.
- Education filters internships and new graduate roles. New graduate degree
  requirements come from `degree_requirements.py`: doubt keeps a posting open,
  and the word "graduate" is never evidence of a graduate degree.
- `app.hosted.monitoring` (see `backend/HOSTED_MONITORING.md`) is read-only,
  signs in with the role from `monitoring.reader_role` (never the owner's URL)
  and emails only with `--deliver email`. Email and heartbeat need approval.
- The monitor claims recovery only for what it saw recover: not for regrouped,
  unchecked or suspended sources. Undelivered problems stay owed.
- Student pages show the support address (`VITE_CONTACT_EMAIL`) without
  needing an email app (`hosted/Support.jsx`); feedback stays a `mailto` draft.
- `/privacy` (`hosted/PrivacyPage.jsx`) must stay true: update it with any
  change to what is stored, who processes it or how long it is kept.
- Usage analytics (`hosted/analytics/`, `backend/HOSTED_ANALYTICS.md`) is
  first-party, web-only and off unless `HOSTED_ANALYTICS=on`. It records only
  real changes and a few allow-listed browser reports, never free text, values,
  URLs or client identity, and can never fail a product request. Rows cascade
  with the account. Delivery never imports it; collection only deletes expired
  events (`analytics/housekeeping.py`). Silence outside a recorded span
  (`hosted_analytics_recording`) is unknown, never zero.
- `/api/admin` is GET-only, owner-only by configured account id
  (`HOSTED_OWNER_USER_ID`, never an email), and returns accounts by random code:
  no address, name, database id, preference value or posting anyone opened.
  Unrecorded figures are null, never zero; test accounts are excluded by
  explicit mark only.
- Printing is not telling: what was only logged is still emailed when email is
  turned on. A repeat alert (same user, page and posting number) is a finding
  however small the volume.
