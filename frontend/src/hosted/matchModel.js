import { CAREER_LEVEL_OPTIONS, ROLE_OPTIONS } from "./constants.js";

// Presentation only. The backend decides what matched; this file just renders
// the allowlisted reason codes it returns. No matching logic lives here.
const REASON_TEXT = {
  company_watched: (match) => `${match.company} is on your watchlist`,
  role_selected: (match, reason) =>
    `${matchedRoleName(match, reason?.value)} is in your role preferences`,
  career_level_selected: (match) =>
    careerLevelLabel(match.career_level)
      ? `${careerLevelLabel(match.career_level)} is in your career stages`
      : "Matches your career stages",
  location_preferred: (match) =>
    match.location
      ? `${match.location} matches a preferred location`
      : "Matches a preferred location",
  location_united_states: () => "Located in the United States",
  location_any: () => "You have not restricted locations",
  remote_included: () => "Remote eligible, which your preferences include",
  season_match: () => "Matches your internship season",
  season_any: () => "You accept any internship season",
  season_unspecified: () => "The posting does not state a season",
};

export function roleName(roleId) {
  return ROLE_OPTIONS.find((role) => role.id === roleId)?.name || "This role";
}

// The role that matched can be the posting's category or one of its tracks,
// whose names the backend sends with the match.
function matchedRoleName(match, value) {
  const track = (match.role_tracks || []).indexOf(value);
  if (track >= 0 && match.role_track_labels?.[track])
    return match.role_track_labels[track];
  return ROLE_OPTIONS.some((role) => role.id === value)
    ? roleName(value)
    : match.role || roleName(match.role_id);
}

// The one place a job's career_level ID becomes user-facing text.
export function careerLevelLabel(careerLevel) {
  return (
    CAREER_LEVEL_OPTIONS.find((option) => option.id === careerLevel)?.label ||
    ""
  );
}

export function reasonText(reason, match) {
  const render = REASON_TEXT[reason?.code];
  return render ? render(match, reason) : "";
}

/**
 * Map one authenticated `/api/matches` record onto the shape the existing
 * match components already render.
 */
export function normalizeMatch(record) {
  if (!record) return null;
  const base = {
    id: record.id,
    job_id: record.job_id,
    company_id: record.company_id,
    company: record.company,
    title: record.title,
    role_id: record.role_id,
    role: record.role_label || roleName(record.role_id),
    role_tracks: record.role_tracks || [],
    role_track_labels: record.role_track_labels || [],
    career_level: record.career_level || "",
    location: record.location || "",
    remote: Boolean(record.remote),
    remote_status: record.remote_status || "",
    is_open: record.is_open !== false,
    posting_date: record.posting_date || null,
    deadline: record.deadline || null,
    detected_at: record.matched_at,
    listing_freshness: record.listing_freshness || null,
    no_longer_listed: Boolean(record.no_longer_listed),
    last_matched_at: record.last_matched_at,
    no_longer_matches_at: record.no_longer_matches_at || null,
    saved_at: record.saved_at || null,
    dismissed_at: record.dismissed_at || null,
    applied_at: record.applied_at || null,
    saved: Boolean(record.saved_at),
    dismissed: Boolean(record.dismissed_at),
    applied: Boolean(record.applied_at),
    source_url: record.application_url || "",
  };
  const why = (record.match_reasons || [])
    .map((reason) => reasonText(reason, base))
    .filter(Boolean);
  return {
    ...base,
    // MatchCard always renders the first reason, so never leave it empty.
    why: why.length ? why : ["Matches your saved watchlist and preferences"],
  };
}

export function normalizeMatchList(page) {
  const items = Array.isArray(page) ? page : page?.items || [];
  return items.map(normalizeMatch).filter(Boolean);
}
