// Made-up dashboard answers in the shape of /api/admin.
const envelope = (overrides = {}) => ({
  range: {
    preset: "7d",
    start: "2026-12-25",
    end: "2026-12-31",
    previous_start: "2026-12-18",
    previous_end: "2026-12-24",
    timezone: "America/New_York",
  },
  recording: { enabled: true, since: "2026-12-26", coverage: "partial", retention_days: 90 },
  accounts: { counted: 6, test_accounts: 2, include_test: false },
  ...overrides,
});

const days = ["25", "26", "27", "28", "29", "30", "31"].map((d) => `2026-12-${d}`);

export const overview = (overrides) => ({
  ...envelope(overrides),
  totals: { registered: 6, verified: 5, onboarded: 4, notifications_paused: 1 },
  measures: {
    new_signups: { value: 3, previous: 1 },
    active_users: { value: 4, previous: null },
    returning_users: { value: 2, previous: null },
    matches: { value: 12, previous: 12 },
    users_matched: { value: 4, previous: 6 },
    job_views: { value: null, previous: null },
    apply_clicks: { value: 5, previous: null },
    saved: { value: 2, previous: null },
    applied: { value: 1, previous: null },
    emails_accepted: { value: 7, previous: 7 },
  },
  active: {
    day: { value: 2, recorded: "full" },
    week: { value: 4, recorded: "partial" },
    month: { value: 4, recorded: "partial" },
  },
  trend: days.map((date, index) => ({
    date,
    new_signups: index % 2,
    matches: index,
    active_users: index === 0 ? null : 2,
    job_views: index === 0 ? null : 3,
    apply_clicks: index === 0 ? null : 1,
  })),
  funnel: [
    { stage: "registered", label: "Registered", count: 6 },
    { stage: "verified", label: "Verified their email", count: 5 },
    { stage: "applied", label: "Clicked an application link or marked applied", count: 2 },
  ],
});

export const userRow = (code, overrides = {}) => ({
  code,
  test: false,
  registered: "2026-12-26",
  verified: true,
  onboarding: "completed",
  last_activity: "2026-12-31",
  active_days: 3,
  previous_active_days: 1,
  sessions: 4,
  job_views: 5,
  apply_clicks: 2,
  companies_followed: 6,
  matches: 7,
  saved: 1,
  dismissed: 0,
  applied: 1,
  alert_frequency: "daily",
  notifications_paused: false,
  emails_sent: 2,
  ...overrides,
});

export const users = (params = {}) => ({
  ...envelope(),
  items: [userRow("FS-7KQ2M"), userRow("FS-9HXR4", { test: true, active_days: null })],
  total: 40,
  page: Number(params.page || 1),
  page_size: 25,
});

export const userDetail = () => ({
  ...envelope(),
  user: userRow("FS-7KQ2M"),
  daily: days.map((date) => ({ date, events: 2 })),
  counts: { visit: 3 },
  timeline: [{ date: "2026-12-31", event: "apply_clicked", count: 2 }],
  returning: {
    days_since_registration: 5,
    returned_days: 2,
    complete: true,
    weeks: [{ week: 1, active: null, over: false }],
  },
  notifications: {
    by_status: { sent: 2 },
    recent: [{ date: "2026-12-30", status: "sent", kind: "catch_up", frequency: "daily", items: 4 }],
  },
});

const cell = (week, active, eligible) => ({ week, active, eligible });
const waits = (counts) => ({
  buckets: ["Within an hour", "1 to 24 hours", "1 to 7 days", "After 7 days", "Not yet"].map(
    (label, index) => ({ label, count: counts[index] }),
  ),
  median_seconds: 5 * 3600,
  accounts: counts.reduce((sum, count) => sum + count, 0),
});

export const retention = () => ({
  ...envelope(),
  days: [
    { day: 1, returned: 4, eligible: 6 },
    { day: 7, returned: 1, eligible: 2 },
    { day: 30, returned: 0, eligible: 0 },
  ],
  cohorts: [
    { starting: "2026-11-30", accounts: 6, weeks: [cell(1, 6, 6), cell(2, 1, 2), cell(3, 0, 0)] },
  ],
  returned_after_signup_day: { count: 3, eligible: 5 },
  matched_never_engaged: { count: 1, eligible: 4 },
  once_never_returned: { count: 0, eligible: 0 },
  time_to_first_match: waits([3, 1, 0, 0, 2]),
  time_to_first_interaction: waits([1, 2, 1, 0, 1]),
  conversion: {
    recorded: true,
    viewed: 10,
    viewed_then_clicked: 4,
    clicked_without_view: 2,
    active_users: 4,
    saved_or_applied: 1,
  },
});

export const content = () => ({
  ...envelope(),
  followed: [{ company: "Stripe", followers: 4, paused: 1 }],
  weak_coverage: [{ company: "Capital One", followers: 3, coverage: "delayed" }],
  no_matches: [{ company: "Capital One", followers: 3, without_match: 2 }],
  activity: [
    {
      company: "Stripe",
      matches: 9,
      users_matched: 4,
      views: null,
      clicks: null,
      saved: 2,
      applied: null,
      withheld: ["applied"],
    },
  ],
  requested: [{ company: "Acme", accounts: 2 }],
  roles: { items: [{ role: "Software engineering", accounts: 5 }], withheld: 2 },
  postings: {
    viewed: null,
    clicked: null,
    saved: {
      items: [{ title: "Software Intern", company: "Stripe", open: false, accounts: 2 }],
      withheld: 3,
    },
    dismissed: { items: [], withheld: 0 },
  },
});

export const notifications = () => ({
  ...envelope(),
  emails: { queued_now: 1, accepted: 20, failed: 2, uncertain: 1, cancelled: 3 },
  accepted_by_kind: { openings: 18, catch_up: 2 },
  jobs_in_accepted_emails: 41,
  recipients: 5,
  location_alerts: { released: 1, held_now: 2 },
  frequencies: { daily: 4, as_detected: 2 },
  paused_now: { paused: 1, global_pause: 1, frequency_off: 0 },
  pauses_in_range: null,
  latency: [{ frequency: "daily", items: 40, median_seconds: 7200, p90_seconds: 180_000 }],
  queue: { waiting: 1, due: 0, oldest_due_minutes: null },
  failures: [{ outcome: "retryable_failure", error_code: "timeout", attempts: 3 }],
  unavailable: ["Email opens"],
});

export const system = () => ({
  ...envelope(),
  collections: {
    last_success: "2026-12-31T20:40:00+00:00",
    recent: [
      {
        started_at: "2026-12-31T20:30:00+00:00",
        status: "succeeded",
        minutes_after_slot: 13,
        import_minutes: 10,
        jobs_received: 900,
        jobs_inserted: 12,
        matches_created: 3,
      },
    ],
    daily: days.map((date) => ({ date, succeeded: 12, failed: 0, minutes: 24 })),
  },
  sources: {
    totals: { complete: 60, partial: 3, failed: 2, not_attempted: 0 },
    by_adapter: [
      { adapter: "workday", complete: 30, partial: 1, failed: 2, not_attempted: 0 },
    ],
  },
  problems: {
    as_of: "2026-12-31T20:35:00+00:00",
    total: 2,
    items: [
      { source: "Figma", adapter: "workday", state: "failing", last_full: null },
      { source: "Capital One", adapter: "workday", state: "failing", last_full: "2026-12-29T14:00:00+00:00" },
    ],
  },
  queue: { waiting: 0, due: 2, oldest_due_minutes: 4 },
  failures: [],
  unavailable: ["The monitor's last run and health"],
});
