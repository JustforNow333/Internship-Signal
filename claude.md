# Claude Repository Guide

- `product-mvp` is the hosted multi-user product branch.
- Current product work measures source coverage and expands it through
  evidence-backed, isolated source changes; the coverage audit is read-only.
- Existing-adapter coverage follows authoritative application destinations, not
  secondary career frontends. Keep Sony excluded after its inconsistent
  duplicate identity response, and do not label the current Everpure board as
  `Pure Storage`. Eightfold PCSX stays unsupported and unconfigured.
- Phase 3A is complete, and Phase 3B scheduling and automation remain paused.
- The required shared correctness/architecture migration from `internal-tool`
  is complete. Future internal commits are evaluated individually, not queued
  for migration. Internal-only personal/alumni behavior, shadow tracking, and
  scheduling or workflow changes remain excluded.
- Applicable shared fixes must still arrive as reviewed, isolated commits.
- `hosted_user_job_matches` holds one durable row per `(user_id, job_id)`.
  Reconciliation never deletes history: losing a match stamps
  `no_longer_matches_at`, a later rematch clears it, and `saved_at`/
  `dismissed_at` are user-owned and survive every pass.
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
- Matching is pure and database-free in `hosted/matching.py`: watched and
  unpaused company, open job, selected hosted role, then location/remote and
  season compatibility. Never use watcher fit scores, LLM or fuzzy ranking,
  resumes, alert frequency, or the global notification pause.
- Role tracks beyond the nine `role_id`s live only in
  `internship_signal/domain/role_taxonomy.json`: title-only, conservative, off
  unless `HOSTED_ROLE_TAXONOMY=on`, never preselected, and never changing a stored row's
  legacy `role_id` (rows only a track places store `role_id='expanded'`).
  With it on, the title has its say over a legacy technical category for new
  postings (`job_mapper.title_checked_role`); stored rows keep theirs.
- Employer industry (`domain/employer_industries.json`) is a list filter only;
  matching never reads it.
- `hosted/match_explain.py` explains empty Matches choices read-only from the
  matching and admission rules; it never creates or changes a match.
- Reasons are allowlisted bounded codes with catalog identifiers only; never
  descriptions, raw preferences, or source metadata.
- Reconcile after job import (inside the import transaction), preference
  changes, and company-watch add/remove/pause/resume. `matches_created` counts
  only newly inserted rows; `already_imported` stays a strict no-op.
- Keep classification authoritative in the watcher. Hosted import must gate on
  the watcher internship/co-op predicate before role mapping and keep duplicate
  final watcher IDs structural failures.
- Preserve unaffected classifications and IDs, keep replay offline and
  watcher-state safe.
- `watcher_job_id` is not an opening's identity: hosted import writes a row only
  on positive proof (`hosted/row_ownership.py`), under the import lock, and a
  sighting never erases identity evidence it omits.
- A counted location is not a place: it joins ID families only on the same page,
  requisition and title, and never replaces stated places.
- A direct iCIMS portal number on the same page is one posting, edited in place.
- iCIMS postings compare by portal posting number, not URL.
- Storing an adapter name grants no suppression authority (`PROOF_ADAPTERS`), and
  a source key (company and adapter) never proves a number's scope;
  freshness never presents an import time as a sighting date.
- Import enqueueing shares the job/match transaction and accepts only genuinely
  new openings for active, verified, unpaused users; reconciliation,
  reactivation, and `already_imported` never create import backlog. Newly
  watched companies earn one catch-up digest only via `app.hosted.catch_up`.
  Older openings shown by the listed window need a current direct sighting and
  are never emailed.
- Durable batches/items/attempts live only in hosted PostgreSQL. As-detected
  groups by user/import; three-hour and daily use rolling first-item windows.
  The one-shot worker claims with `SKIP LOCKED`, token and 10-minute lease,
  commits before SMTP, retries safely at 1/5/15/60 minutes up to five attempts
  (a used-up Resend quota waits for the reset instead; postings, not batches,
  expire), and makes post-submission ambiguity terminal `uncertain`.
- A late alert email leaves out applied postings. Resend sends carry the
  batch Message-ID as idempotency key.
- Expiry rules live in `delivery_policy.py`, shared with the notification guard.
  Held-back batches share one email; alerts stop at 80 a day to spare account
  mail (`HOSTED_NOTIFICATION_DAILY_SEND_LIMIT`), one user at a tenth of that,
  and limited passes run one at a time.
- Delivery revalidates users, frequency, matches, dismissals, and job openness.
  Use only hosted SMTP, resolve the verified address when sending, reuse the
  deterministic Message-ID, and never store/log addresses, bodies, raw SMTP
  errors, descriptions, source metadata, or watcher delivery state.
- `DELETE /api/me` deletes the account via the `hosted_users` cascade after
  CSRF and password checks; new account-owned tables must cascade from it.

- After every user prompt, update the root `claude.md`, `agents.md`, and
  `.gitignore`. Keep them concise, synchronized, and relevant.
- Read `agents.md` before repository work. Before watcher work, also read
  `WATCHER_SPEC.md` in full; use `WATCHER_PROGRESS.md` only for current status.
- Change only the requested layer and preserve unrelated work.
- `internship_signal/domain/` is the dependency-light shared owner for
  canonical job columns, identity normalizers, and categorical eligibility
  reason codes. It imports neither backend nor watcher; backend compatibility
  paths re-export the same objects.
- `watcher/config/models.py` owns the four configuration dataclasses and their
  intrinsic constants. `watcher/config/env.py` owns dotenv and environment
  settings and runs dotenv initialization before environment-derived defaults.
  `watcher/config/loader.py` owns watchlist/YAML parsing and config construction.
  `watcher/config/validation.py` owns validation and derives direct ATS support
  from the source registry. `watcher.config` is the explicit env-first public
  facade; config submodules use relative owner imports and no transitional
  implementation module remains.
- Route JSON endpoints through `_json_object`; malformed or excessively nested
  JSON and invalid request shapes are HTTP 400, never internal errors.
- Keep CSV cleanup in `process_csv`; use `analyze_rows` for canonical rows.
  Never duplicate backend scoring, classification, signals, dedupe, or IDs.
- Source adapters only fetch canonical rows. Eligibility belongs in
  `watcher/eligibility.py`; filters add internship/open/min-score checks.
- Register direct ATS adapters only in `watcher/sources/registry.py`; config,
  runtime construction, and hosted direct coverage derive from `DIRECT_ATS`.
- Shared source ownership belongs in `contracts.py`, `diagnostics.py`,
  `direct.py`, `transport.py`, `parsing.py`, `rows.py`, `sanitize.py`, and
  `retry.py`; `sources/base.py` remains the compatibility facade. `direct.py`
  shares only identical direct-record parsing/diagnostic lifecycle; distinct
  pagination, retry, fallback, completeness, and dedupe stay provider-owned.
  The `watcher.sources` package facade lazily resolves and caches documented
  exports, keeping low-level and individual-adapter imports isolated.
- Watcher execution belongs in `collection.py`, `pipeline.py`, `reporting.py`,
  `cli.py`, and `run_logging.py`; `run.py` is the stable entry point and
  compatibility facade only. Health implementation belongs in the semantic
  owner under `watcher/health/`; `source_health.py` and `health_alerts.py` are
  compatibility facades. `text_safety.py` stays a narrow dependency-free owner
  for total failure-path text conversion.
- Put implementation in canonical owners, keep lower layers independent of
  orchestration, preserve legacy paths through re-exports, and share
  abstractions only when semantics match. Add focused guard tests for important
  ownership and dependency boundaries.
- Student-status exclusions require clear mandatory evidence and use stable
  `phd_only`, `graduate_only`, `freshman_only`, or
  `returning_intern_only` reasons. Mixed, preferred, incidental, or ambiguous
  mentions remain eligible. Evaluate them only after internship/student-program
  and open checks; traces retain mandatory, negation, and mixed diagnostics.
- `Master data`, `master record`, `master dataset`, and `master schedule` are
  operational terms, not graduate-degree evidence; bare `master` needs explicit
  degree, program, student, or candidate context.
- `assess_us_location` is the sole location gate: explicit U.S. wins,
  explicit foreign country/region yields `outside_us`, and ambiguity passes.
  Prefer collected structured country/location metadata, keep city-only
  evidence ambiguous, preserve diagnostics, and never derive country from
  state abbreviations or alter scores/ranking. Exception: a location made only
  of listed foreign cities is `outside_us`; any unknown part, state-and-ZIP, US
  place beside a dash or bracket, or "+N more" stays ambiguous.
  A place listed in the location field (US state name, listed city, or a code
  no country shares; "City, ST" within a foreign comma run) keeps the posting,
  unless it sits beside a bare country it may belong to, or only the
  description is foreign and it says this role is abroad.
  `Malta, NY` is the town.
- Role rules prioritize title/core duties over incidental keywords. Technical
  AI integration, digital solutions, quant, product, and umbrella programs
  require explicit central technical evidence; physical engineering, consumer
  research, and manufacturing quality remain excluded.
- Keep typed GitHub sources backward-compatible with `github_listing_urls`.
  Merge direct ATS, Simplify JSON, then Markdown by fixed priority; Markdown
  `Added` is source metadata and lower-priority closure cannot close direct data.
- Row provenance keys off `extra.source_adapter`, which `make_row` always sets.
  CSV `extra` is user data and never drives dedupe ordering or provenance.
- Track each GitHub source independently; valid feeds with zero matches succeed.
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
- Collection concurrency is opt-in and bounded. `WATCHER_COLLECTION_MODE`
  defaults to `serial`, serial stays the permanent rollback/diagnostic path, and
  only a separate reviewed change may promote `concurrent`. Validated limits are
  `WATCHER_COLLECTION_MAX_WORKERS` (1-16, default 4),
  `WATCHER_WORKDAY_MAX_CONCURRENCY` (1-5, default 1), and
  `WATCHER_COLLECTION_PER_ORIGIN_MAX_CONCURRENCY` (1-4, default 2); neither
  scope limit may exceed the worker pool and every applicable limit binds.
- Origin/provider keys use scheme, host, and port only; companies sharing an ATS
  host share one origin limit and Workday tenants share the Workday limit.
  Concurrency reorders nothing, never weakens pacing, timeouts, retries, or
  backoff, and adds no proxy, cookie, header-rotation, browser-automation, or
  challenge-bypass behavior. Blocked, unauthorized, and rate-limited responses
  stay ordinary source failures, and escaped worker errors become failed task
  results with sanitized exception types.
- Validate concurrency in stages: deterministic offline equivalence, a limited
  live canary across adapter types with at most one or two Workday tenants, then
  a full live canary. Canaries use temporary databases, disable email, priming,
  seen marking, health alerts, durable health persistence, and comparison
  persistence, stop testing blocked sources instead of retrying them, and never
  run full serial and concurrent collections back-to-back.
- Full live canaries record the local/remote SHA and worktree status, use fixed
  4/1/2 limits in separate normal collection windows, keep detailed reports
  private, and require identical production-SQLite fingerprints. Uncommitted
  or unpushed evidence is not repository-complete; missing normal GitHub
  authentication stops validation before canary, and production stays serial.
- Workday canary telemetry records monotonic tenant starts after pacing and
  immediately before fetch; only private reports receive sanitized identifiers,
  relative offsets, spacing statistics, and numeric violation counts.
- Canary summaries quote retained report fields exactly and label unavailable
  historical telemetry instead of reconstructing or estimating it.
- Persistent analysis caching is watcher-owned in a dedicated rebuildable
  SQLite database beside durable state; backend analysis stays pure and
  cache-independent, fingerprints are deterministic/versioned, and
  current-date scoring always runs for every deduplicated row.
- Cache corruption, schema mismatch, or SQLite failure is nonfatal and falls
  back to fresh analysis; batch reads, transactional writes, and one bounded
  30-day cleanup per run must preserve byte-identical jobs and dedupe reports.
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
- Dry runs never change notification state. Live sends populate `emailed_at`
  only after success; explicit priming has its own marker, and unmarked legacy
  rows remain pending.
- Scheduled send configuration distinguishes recognized true/false,
  missing/blank, and invalid values; disabled schedules warn with the pending
  count, while manual dry runs do not.
- Watcher audits are read-only and reuse production identity, dedupe,
  classification, eligibility, scoring, and seen lookup. State-only and source
  coverage audits never fetch; live audits never email, prime, or persist
  health attempts. Coverage requires trustworthy persisted direct health and
  never treats global GitHub health as company-level listing evidence.
- Source comparison computes lightweight outcomes/counts for every job, then
  selects details before building and sanitizing rich traces. The report owns
  deterministic eligible/anomaly/non-routine/routine-sample retention; the
  store persists selected entries without a second policy pass. Decisive early
  reasons defer rich-only location/notification expansion until selection.
  Keep 30 aggregate runs and three detail runs. Health-alert
  cooldowns use dedicated tables and an independent email switch/renderer;
  they never update internship `emailed_at` or `primed_at`.
- Direct health uses only `healthy_with_listings`, `healthy_empty`, `degraded`,
  `failed`, `not_configured`, and `unknown`, based on bounded completeness
  diagnostics. Snapshot v3 persists them, v2 remains readable, and partial
  Workday continuation failures retain rows while degrading the source.
- `WATCHER_WORKDAY_ACCESS=hold` sends no Workday request; unset is `normal`,
  and empty or unknown values fail. Held tenants keep their stored health and
  nothing is closed or resolved for them. Job matching is unchanged, so retitled
  feed copies can duplicate (accepted; `WATCHER_SPEC.md` section 4).
- Rollout verification disables internship email, priming, Workday probes, and
  health email; preserve notification timestamps and existing repository
  variables before enabling conservative health alerts.
- Collection and notification share one identity policy: stable requisition
  ID, posting-specific normalized URL, then exact company/title/location.
  Generic URLs never collapse distinct stable requisitions.
- Alumni data is additive and private.
- Ignore private/generated payloads, not reusable helper scripts or test
  fixtures; new code and fixtures must remain visible for review.
- Never commit `.env`, credentials, alumni data, SQLite state, probe/health
  output, downloaded or extracted Actions diagnostics, or
  `evaluation/private/`.
- Workday: log safe metadata only; retry only transient failures; never treat
  HTML as empty or use anti-bot evasion; never reset persistent state.
- A successful transport is not coverage (`hosted/source_coverage.py`): an
  empty or collapsed result contradicting a source's history proves no posting
  gone, is never trusted even before it is announced, is never reported as
  recovery for a held source, and closes nothing. The notification guard alone
  still counts it, so the rule never withholds more.
  Observation retention is manual, dry-run-first, and unscheduled.
- TalentBrew `talentbrew_listing: sitemap` collects from the official sitemap
  where the search path is disallowed or the category facet is gone.
- `HOSTED_FAILING_SOURCE_REST=on` rests a source after six failures (probe about
  every 12 hours); a rested source is unattempted evidence, never success.
- Read a site's terms as well as robots.txt; suspend (`collection_suspended`)
  a source whose terms bar automated access or have not been read.
- Sanitizers are total: `sanitize_error`, `sanitize_feed_label`, and `_safe_url`
  run over arbitrary failure text and must never raise on a malformed URL.
- Tests and benchmark evaluation stay offline. Benchmarking must not alter
  scoring and must not use alumni, email, seen state, or workflow persistence.
- Frozen benchmarks retain international rows; current evaluation applies the
  production eligibility helper without regenerating frozen inputs.
- Never rewrite `scoring_20260724_*`. U.S. role-fit benchmarking uses the
  separate exporter and only `us`/`ambiguous` candidates with independent
  `random`, `likely_match`, and `difficult_negative` cohorts.
- Rebuild U.S. role-fit artifacts only from a clean commit, validate manifest
  hashes and `git_dirty=false`, and explain every change from the prior export.
- Benchmark labels require `human_eligible` (`yes`, `no`, or `uncertain`);
  optional role track, exclusion reason, and notes do not affect binary metrics.
- Use the validation commands in `agents.md`; always run `git diff --check`.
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
- Hosted analysis skips rows the mapper drops from the row alone; IDs and
  dedupe still use every row (`HOSTED_ANALYSIS_PREFILTER=off` to disable).
- `api.lever.co` asks `Crawl-delay: 1`; keep `LeverSource` paced across workers.
- A source that reads only part of what it lists (TalentBrew sitemap boards)
  never proves a posting gone, however complete its walk was.
- A source outage is forgotten only after a success, never by time passing.
- A delayed alert (put off, retried or combined) leaves out applied postings;
  an on-time one is unchanged. Count alert submissions by attempt start,
  including those in flight across midnight; time quota retries from the request.
- Revision `20261224_0014` is the role-track expand step and rollback target.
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
- `app.hosted.monitoring` only reads, through its own database role
  (`monitoring.reader_role`); email and heartbeat need approval.
- The monitor claims recovery only for what it saw recover: not for regrouped,
  unchecked or suspended sources. Undelivered problems stay owed.
- API responses and the built site carry browser security headers
  (`app/main.py`, `frontend/securityHeaders.js`); a new external origin needs a
  CSP change, and API docs are off on Railway.
- Account mail is capped service-wide and per visitor
  (`hosted/request_limits.py`); cookie-authenticated writes refuse a foreign
  `Origin`.
- The hosted frontend keeps no account state after sign-out or an account
  change (`forgetAccount`); emailed link tokens leave the address bar.
- On phones (760px and below) setup puts company search above the suggestions.
- The frontend web server does not log request addresses (emailed links carry
  one-time tokens).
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
- A non-superuser application role is available (`app.hosted.app_role`);
  switching a service to it is a separately approved production step.
- Printing is not telling: what was only logged is still emailed when email is
  turned on. A repeat alert (same user, page and posting number) is a finding
  however small the volume.
- Setup is offered only to an account that watches nothing; the watchlist cap
  (200) is enforced in the UI before any request.
