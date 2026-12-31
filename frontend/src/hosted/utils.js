import {
  CAREER_LEVEL_OPTIONS,
  CLASS_STANDING_OPTIONS,
  DEFAULT_CAREER_LEVELS,
  EDUCATION_LEVEL_OPTIONS,
  EDUCATION_NOT_SPECIFIED,
} from "./constants.js";

const CAREER_LEVEL_IDS = new Set(CAREER_LEVEL_OPTIONS.map((option) => option.id));
const EDUCATION_LEVEL_IDS = new Set(EDUCATION_LEVEL_OPTIONS.map((option) => option.id));
const CLASS_STANDING_IDS = new Set(CLASS_STANDING_OPTIONS.map((option) => option.id));

// Preferences saved before education existed (or carrying unknown ids) render
// as Not specified, which applies no education exclusions. Class standing is
// meaningful only for undergraduates, matching the backend's validation.
export function educationOrDefault(preferences) {
  const level = EDUCATION_LEVEL_IDS.has(preferences?.education_level)
    ? preferences.education_level
    : EDUCATION_NOT_SPECIFIED;
  const standing =
    level === "undergraduate" && CLASS_STANDING_IDS.has(preferences?.class_standing)
      ? preferences.class_standing
      : EDUCATION_NOT_SPECIFIED;
  return { education_level: level, class_standing: standing };
}

// Changing the level away from undergraduate always clears class standing.
export function withEducationLevel(preferences, level) {
  return {
    ...preferences,
    education_level: level,
    class_standing:
      level === "undergraduate"
        ? preferences.class_standing || EDUCATION_NOT_SPECIFIED
        : EDUCATION_NOT_SPECIFIED,
  };
}

// Preferences saved before career stages existed have no career_levels; they
// keep the backend's internship-only default.
export function careerLevelsOrDefault(values) {
  const valid = Array.isArray(values)
    ? [...new Set(values)].filter((value) => CAREER_LEVEL_IDS.has(value))
    : [];
  return valid.length ? valid : [...DEFAULT_CAREER_LEVELS];
}

export function toggleSelection(values, value) {
  return values.includes(value)
    ? values.filter((current) => current !== value)
    : [...values, value];
}

const CALENDAR_DATE = /^(\d{4})-(\d{2})-(\d{2})$/;
const DAY_MS = 86_400_000;
// The calendar date is pinned to UTC midnight and formatted in UTC, so the
// displayed day never depends on the viewer's time zone.
const DEADLINE_FORMAT = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  year: "numeric",
  timeZone: "UTC",
});

function utcDay({ year, month, day }) {
  return Date.UTC(year, month - 1, day);
}

// Deadlines are date-only values ("YYYY-MM-DD"), so they are kept as plain
// calendar parts. `new Date("YYYY-MM-DD")` is UTC midnight, which is the
// previous day west of UTC. Rejects rollovers such as Feb 30.
export function parseCalendarDate(value) {
  const parts = typeof value === "string" ? CALENDAR_DATE.exec(value) : null;
  if (!parts) return null;
  const [year, month, day] = parts.slice(1).map(Number);
  const check = new Date(utcDay({ year, month, day }));
  return check.getUTCFullYear() === year &&
    check.getUTCMonth() === month - 1 &&
    check.getUTCDate() === day
    ? { year, month, day }
    : null;
}

// Today's calendar date for an instant in a time zone (default: the
// viewer's own zone).
export function calendarDateIn(now, timeZone) {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone,
    year: "numeric",
    month: "numeric",
    day: "numeric",
  }).formatToParts(now);
  const part = (type) => Number(parts.find((item) => item.type === type).value);
  return { year: part("year"), month: part("month"), day: part("day") };
}

/**
 * Display data for a match deadline, or null when none is usable. Days are
 * counted between calendar dates, so DST's 23- and 25-hour days don't matter.
 */
export function deadlineInfo(value, { now = new Date(), timeZone } = {}) {
  const date = parseCalendarDate(value);
  if (!date) return null;
  const days = Math.round(
    (utcDay(date) - utcDay(calendarDateIn(now, timeZone))) / DAY_MS,
  );
  const base = {
    date: DEADLINE_FORMAT.format(new Date(utcDay(date))),
    dateTime: value,
  };
  if (days < 0) return { ...base, id: "passed", status: "Deadline passed" };
  if (days === 0) return { ...base, id: "today", status: "Closes today" };
  return {
    ...base,
    id: "upcoming",
    status: `Closes in ${days} day${days === 1 ? "" : "s"}`,
  };
}

/**
 * When the employer or job list posted the opening, or null when it gave no
 * usable date. A date more than a day ahead is a source error.
 */
export function postedDateInfo(value, { now = new Date(), timeZone } = {}) {
  const date = parseCalendarDate(value);
  if (!date || utcDay(date) - utcDay(calendarDateIn(now, timeZone)) > DAY_MS) {
    return null;
  }
  return { date: DEADLINE_FORMAT.format(new Date(utcDay(date))), dateTime: value };
}

/**
 * The calendar date (in the viewer's time zone, or `timeZone`) of an
 * applied_at timestamp, or null when it is missing or unparseable.
 */
export function appliedDateInfo(value, { timeZone } = {}) {
  if (typeof value !== "string" || !value) return null;
  const instant = new Date(value);
  if (!Number.isFinite(instant.getTime())) return null;
  const date = new Intl.DateTimeFormat("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone,
  }).format(instant);
  return { date, dateTime: value };
}

const DEGRADED_NOTE =
  "We haven’t been able to fully check this employer’s site recently.";
// Matches the server's window, so a record loaded days ago does not stay recent.
const RECENT_LISTING_MS = 48 * 3_600_000;

function timeAgo(instant, now) {
  const minutes = Math.max(0, Math.floor((now - instant) / 60_000));
  if (minutes < 1) return "just now";
  const [count, unit] =
    minutes < 60
      ? [minutes, "minute"]
      : minutes < 1_440
        ? [Math.floor(minutes / 60), "hour"]
        : [Math.floor(minutes / 1_440), "day"];
  return `${count} ${unit}${count === 1 ? "" : "s"} ago`;
}

/**
 * What the API's `listing_freshness` means for a reader: a one-line summary,
 * a sentence of explanation and, when collection is degraded, a note. Null when
 * the API sends nothing (a closed listing). A sighting is never presented as
 * proof that a role is open, nor a missing one as proof that it closed.
 */
export function listingFreshnessInfo(
  value,
  { now = Date.now(), removed = false } = {},
) {
  if (removed) {
    return {
      tone: "stale",
      summary: "No longer listed by its source",
      detail:
        "The list it came from has since been collected in full without it, so it may have been filled or withdrawn. Check the employer’s posting before you apply.",
      note: null,
    };
  }
  if (!value) return null;
  const note = value.employer_check_degraded ? DEGRADED_NOTE : null;
  const unknown = {
    tone: "unknown",
    summary: "Listing freshness unknown",
    detail:
      "We can’t tell how recently this listing was seen. Check the employer’s posting.",
    note,
  };
  const seen = Date.parse(value.seen_at);
  const dated = Number.isFinite(seen);
  // "Not seen recently" can be known without a date to show; "recent" cannot.
  if (value.state !== "stale" && !(value.state === "recent" && dated)) {
    return unknown;
  }
  const when = dated ? timeAgo(seen, now) : null;
  const fromList = value.seen_via === "job_list";
  const fromEmployer = value.seen_via === "employer";
  const listOnly =
    "It comes from a public job list; we haven’t confirmed it with the employer.";

  if (value.state === "stale" || now - seen > RECENT_LISTING_MS) {
    const summary = fromList
      ? dated
        ? `Not seen recently · last on a public job list ${when}`
        : "Not seen recently on a public job list"
      : fromEmployer && dated
        ? `Not seen on the employer’s site recently · last ${when}`
        : dated
          ? `Not seen recently · last seen ${when}`
          : "Not seen recently";
    return {
      tone: "stale",
      summary,
      detail: `That doesn’t mean it has closed. Check the employer’s posting before you apply.${
        fromList ? ` ${listOnly}` : ""
      }`,
      note,
    };
  }
  if (fromEmployer) {
    return {
      tone: "recent",
      summary: `Seen on the employer’s site ${when}`,
      detail: "A recent sighting doesn’t guarantee the role is still open.",
      note,
    };
  }
  if (fromList) {
    return {
      tone: "recent",
      summary: `Seen on a public job list ${when}`,
      detail: listOnly,
      note,
    };
  }
  // A recent sighting always says who reported it.
  return unknown;
}

export function newestFirst(items) {
  return [...items].sort(
    (left, right) => new Date(right.detected_at) - new Date(left.detected_at),
  );
}

// What "Include recent openings" brings in. ``days`` is set only while the
// server also shows older openings the employer's own site still lists.
export function recentOpeningsDescription(days) {
  if (!days)
    return "When you add a company, show its matching openings from the last 90 days on your dashboard and send one catch-up email summarizing them. Some may have been posted before you started watching.";
  return `When you add a company, show its matching openings from the last 90 days on your dashboard, plus ones posted up to ${days} days ago that the employer’s own site has listed in the last 48 hours. One catch-up email summarizes only the last 90 days. Some may have been posted before you started watching.`;
}

// Some boards say how many places a posting has, not which. Such a posting is
// shown as it stands and marked, since none of them is confirmed.
export const locationNotConfirmed = (location) =>
  /^\s*\d+\s+locations?\s*$/i.test(location || "");

export const locationLabel = (location) =>
  locationNotConfirmed(location) ? `${location} · not confirmed` : location;

// A listing its source dropped stays out of the way unless the user marked it.
export const hiddenAsRemoved = (match) =>
  Boolean(match.no_longer_listed) && !match.saved && !match.applied_at;
