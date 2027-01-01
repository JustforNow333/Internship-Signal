# Hosted Phase 1 API contract

`src/hosted/api.js` is the hosted UI's only data boundary. Mock mode remains
the default for isolated UI tests. Set `VITE_HOSTED_API_MODE=live` to use the
FastAPI endpoints and optionally set `VITE_HOSTED_API_BASE_URL` when the API is
not served through Vite's `/api` proxy.

All live requests use `credentials: "include"`. Authentication is a
server-managed PostgreSQL session delivered in an HTTP-only cookie; the
frontend never stores a token in local or session storage. An HTTP 401 emits a
hosted unauthorized event, and protected routes return to `/signin`.

| Method | Endpoint                        | Authentication | Request                               | Response                               |
| ------ | ------------------------------- | -------------- | ------------------------------------- | -------------------------------------- |
| POST   | `/api/auth/signup`              | Public         | `email`, `password`                   | `user`, `verification_email_sent`      |
| POST   | `/api/auth/login`               | Public         | `email`, `password`                   | `user` and session cookie              |
| POST   | `/api/auth/logout`              | Required + CSRF | —                                    | `204`, revoked session, cleared cookie |
| POST   | `/api/auth/forgot-password`     | Public         | `email`                               | generic `{accepted: true}`             |
| POST   | `/api/auth/reset-password`      | Public         | `token`, `password`                   | `{accepted: true}`                     |
| POST   | `/api/auth/resend-verification` | Public         | `email`                               | generic `{accepted: true}`             |
| POST   | `/api/auth/verify-email`        | Public         | `token`                               | `{accepted: true}`                     |
| GET    | `/api/me`                       | Required       | —                                     | safe current-user fields only          |
| DELETE | `/api/me`                       | Required + CSRF | `password`                           | `204`, account deleted, cleared cookie |
| GET    | `/api/companies`                | Public         | —                                     | sanitized watcher-derived catalog      |
| GET    | `/api/preferences`              | Required       | —                                     | current user's preferences             |
| PUT    | `/api/preferences`              | Required       | complete preference object            | saved preferences                      |
| GET    | `/api/watchlist`                | Required       | —                                     | current user's watch entries           |
| PUT    | `/api/watchlist`                | Required       | `{companies: [{company_id, paused}]}` | complete replacement                   |
| POST   | `/api/company-requests`         | Required       | `company_name`, optional `career_url` | request receipt                        |

Each company carries `industry` and `industry_label` (what the employer does)
and `hiring_families` (role families among its open early-career postings,
cached for five minutes). They narrow the company list only.

Preference role IDs are `software_engineering`, `machine_learning_ai`,
`data_science`, `data_engineering`, `quantitative_development`,
`quantitative_trading_research`, `product_management`, `hardware_embedded`,
and `other_engineering`. Alert
frequencies are `as_detected`, `three_hour`, `daily`, and `paused`.

Preferences also carry the optional, self-reported education profile, present
in every response: `education_level` is `not_specified` (default),
`undergraduate`, `masters`, or `doctoral`; `class_standing` is `not_specified`
(default), `first_year`, `sophomore`, `junior`, or `senior`, and is meaningful
only for `undergraduate`. On `PUT` both are optional: an omitted field keeps the
stored value, except that an omitted standing becomes `not_specified` when the
resulting level is not `undergraduate`. Wrong types, `null`, unknown ids, or a
standing other than `not_specified` with a non-undergraduate level are HTTP 422
and change nothing. Settings and the onboarding alerts step show an "Education
level" select (Not specified, Undergraduate, Master's, Doctoral/PhD) in its own
section, plus a "Class standing" select (Not specified, First-year, Sophomore,
Junior, Senior) only for Undergraduate; choosing another level resets the
standing, and payloads always send both fields. Preference objects without the
fields, or with unknown ids, render as Not specified, and mock mode stores both
with the same standing reset.

Education filters internships only and never other career levels. An
undergraduate profile hides internships the classifier marks `phd_only` or
`graduate_only`, and also `freshman_only` for sophomore, junior, or senior
standing (not for first-year or Not specified); `masters` hides only
`phd_only`; `doctoral` and `not_specified` hide nothing. Returning-intern-only
postings are never hidden because there is no employment-history profile.
Postings with unknown requirements, including ones imported before the
education fields existed, are always shown. A hidden match leaves the active
view but keeps its saved, dismissed, and applied state, and education changes
never send notifications; see `backend/HOSTED_BACKEND.md` for details.

Company objects expose only `id`, `name`, optional `aliases`, `coverage`, and
`selectable`. Coverage is `direct`, `direct_practical_partial`, `backstop`, or
(only with reliable current evidence) `delayed` or `partial`. `delayed` means the
employer's own board returned nothing believable in the last day; `partial` means
it returned postings but no whole list. ATS tokens, Workday configuration, source URLs, health
details, notes, and alumni data are never part of this response.

Match endpoints (`GET /api/matches`, `GET /api/matches/{id}`,
`PATCH /api/matches/{id}`) require authentication and are ownership-scoped:
another user's match is HTTP 404. Match objects include nullable `saved_at`,
`dismissed_at`, and `applied_at`. `GET /api/matches` accepts `view` =
`active` (default), `saved`, `dismissed`, `historical`, `applied`, or `all`
(otherwise HTTP 400), with `limit`/`offset` paging, `matched_at DESC` order, and
an `{items, limit, offset, total, has_more}` envelope; `getMatchView(view)`
loads every page. `view=applied` returns every applied match, including
dismissed, closed, and no-longer-matching ones.

`explainMatches({company_id} | {role})` calls `GET /api/match-explanation` for a
filter choice with no match and returns `{scope, watched, paused,
recent_openings_enabled, listed_window_days, open_postings, matched, dismissed,
blocked, elsewhere}`. `listed_window_days` here and in `GET /api/taxonomy` is
`null`, or the number of days within which an older opening the employer's own
site still lists is also shown. The Matches page offers every watched company and chosen role with
its count, and keeps search and filters in `sessionStorage` per user ID.

Match objects also carry `listing_freshness` (`null` for a closed listing):
`{state: "recent"|"stale"|"unknown", seen_at, seen_via:
"employer"|"job_list"|null, employer_check_degraded}`. It is display only: the UI shows one line on the
card and an explanation in the drawer, treats a missing field as nothing to
show, and never words a sighting as proof a role is open or a gap as proof it
closed.

`no_longer_listed` (boolean; a missing value is `false`) is `true` for an open
listing whose own source has since returned two complete lists without it. The
Active view and the dashboard hide such matches unless saved or applied to, and
Matches says how many are hidden and offers to show them.

`GET /api/company-recommendations` (signed in) answers
`{groups: [{role_id, role_label, companies: [{company_id, company,
industry_label, open_now, new_last_30_days, collection_delayed}], earlier:
[{company_id, company, postings_last_90_days, collection_delayed}]}]}` for
unwatched companies.
Optional `role` (repeated), `level` (repeated), `location` (repeated), `remote`
and `season` preview unsaved choices, as during setup; nothing is stored and
nothing is followed. Setup and the Watchlist page show them with tick boxes.

`PATCH` accepts strict-boolean `saved`, `dismissed`, and `applied`, with at
least one present. `applied=true` stamps server time once and keeps the
original date on repeat; `applied=false` clears it. Undo after unmarking sends
`applied=true` with the original `applied_at` string, which must be a
timezone-aware ISO 8601 datetime no later than server now. It cannot be `null`
and is accepted only with `applied=true`. Invalid payloads are HTTP 422 and
change nothing. Saved, Dismissed, and Applied are independent, and Applied
never affects notifications or matching. Mock mode implements the same views,
validation, and Applied semantics on demo fixtures.

`POST /api/activity` (signed in, same CSRF check) accepts `{type}` of `visit`,
`onboarding_started`, `job_viewed` or `apply_clicked`; the last two add
`match_id` (the caller's own) and `apply_clicked` adds `surface`. It answers
204 and the app never waits for it. The app reports only while `GET /api/me`
says `activity_tracking: true`. See `backend/HOSTED_ANALYTICS.md`.

`GET /api/admin/overview`, `users`, `users/{code}`, `retention`, `content`,
`notifications` and `system` (all under `/api/admin/`) serve the owner dashboard
at `/admin`. Each takes `range` (`today`, `7d`, `30d`,
`90d`, or `custom` with `start` and `end`) and `include_test`; the list also
takes `sort`, `order`, `page`, `page_size`, `verified`, `onboarding`,
`activity` and `paused`. Only the configured owner with a recent sign-in may
read them: 401 signed out, 403 to sign in again, 404 for everyone else. A null
figure is unknown, because recording did not watch the whole window it counts;
it differs from zero, and a count from a partly watched window is a minimum.
`recording` gives `since`, `until` (the last recorded day, only while recording
is off), the range's `coverage` and `interrupted` (recording was off for a time).
A funnel stage with `at_least` may be higher than counted; `returning.complete`
is false when days since signup are missing. In `content.activity`, `withheld` names the figures that are null
because fewer than two accounts were behind them. The app loads the dashboard
code only on `/admin` and shows nothing of it until the server has answered.

`POST /api/auth/logout` carries no body but requires the same CSRF check: the
adapter's `logout()` sends the `X-FindSooner-CSRF: 1` header and the browser adds
`Origin`, which must be one of `HOSTED_ALLOWED_FRONTEND_ORIGINS`. A request that
fails the check is HTTP 403 (never 401), revokes nothing, and clears no cookie.

`DELETE /api/me` permanently deletes the signed-in account. The adapter's
`deleteAccount({password})` sends the current password and the
`X-FindSooner-CSRF: 1` header; the browser adds `Origin`, which must be one of
`HOSTED_ALLOWED_FRONTEND_ORIGINS`. A wrong password or failed CSRF check is
HTTP 403 (never 401, so it does not trigger the unauthorized redirect) and
changes nothing; a storage failure is HTTP 503. Only after `204` does the app
clear its account state and show a neutral confirmation on `/signin`; it sends
no logout request, because every session was deleted with the account. Mock
mode simulates the same outcome: after a deletion its account calls return 401.

Validation failures return HTTP 422 with safe entries containing `field`,
`message`, and `type`; raw request values are omitted. HTTP 401 means the
session is missing, invalid, expired, revoked, or belongs to an inactive user.
