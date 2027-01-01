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
