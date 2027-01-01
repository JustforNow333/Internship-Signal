// Shared wording for the owner dashboard.

// Percentages of a handful of people mislead, so they appear from this many on.
export const MIN_FOR_PERCENT = 5;

export function share(count, total) {
  return total >= MIN_FOR_PERCENT ? `${Math.round((100 * count) / total)}%` : null;
}

export function ofTotal(count, total) {
  const percent = share(count, total);
  return percent ? `${count} of ${total} (${percent})` : `${count} of ${total}`;
}

// Dates arrive as plain reporting days, so they are never shifted by timezone.
export function day(value, withYear = false) {
  if (!value) return "—";
  const [year, month, date] = value.split("-").map(Number);
  return new Date(Date.UTC(year, month - 1, date)).toLocaleDateString("en-US", {
    timeZone: "UTC",
    month: "short",
    day: "numeric",
    ...(withYear ? { year: "numeric" } : {}),
  });
}

export const number = (value) =>
  value === null || value === undefined ? "—" : value.toLocaleString("en-US");

export const EVENT_LABELS = {
  visit: "Visited",
  onboarding_started: "Started setup",
  onboarding_completed: "Completed setup",
  company_followed: "Followed a company",
  company_unfollowed: "Unfollowed a company",
  company_paused: "Paused a company",
  company_resumed: "Resumed a company",
  job_viewed: "Viewed a job",
  apply_clicked: "Clicked an application link",
  job_saved: "Saved a job",
  job_unsaved: "Removed a saved job",
  job_dismissed: "Dismissed a job",
  job_restored: "Restored a job",
  job_applied: "Marked applied",
  job_unapplied: "Unmarked applied",
  preferences_changed: "Changed preferences",
  alert_frequency_changed: "Changed alert frequency",
  alerts_paused: "Paused alerts",
  alerts_resumed: "Resumed alerts",
  company_requested: "Requested a company",
};

export const FREQUENCY_LABELS = {
  as_detected: "As found",
  three_hour: "Every 3 hours",
  daily: "Daily",
  paused: "Off",
};

export const ONBOARDING_LABELS = {
  completed: "Completed",
  started: "Started",
  not_completed: "Not completed",
};

export const EMAIL_STATUS_LABELS = {
  pending: "Queued",
  processing: "Sending",
  sent: "Accepted by provider",
  permanent_failed: "Failed",
  uncertain: "Uncertain",
  cancelled: "Cancelled",
};
