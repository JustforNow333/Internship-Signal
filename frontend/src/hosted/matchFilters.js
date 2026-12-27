// Filter rules, option lists and the per-user memory of the Matches page.

import { ROLE_OPTIONS } from "./constants.js";
import { allTracks, selectedTrackIds } from "./RolePicker.jsx";
import { freshnessFor } from "./ui.jsx";

export const DEFAULT_FILTERS = {
  search: "",
  company: "all",
  role: "all",
  location: "all",
  freshness: "all",
};

export const FRESHNESS_OPTIONS = [
  { id: "just", name: "Just detected" },
  { id: "today", name: "New today" },
  { id: "older", name: "Older" },
];

export const hasRole = (match, role) =>
  match.role_id === role || (match.role_tracks || []).includes(role);

export const countWhere = (matches, test) =>
  matches.reduce((total, match) => total + (test(match) ? 1 : 0), 0);

// Remembered for this browser tab only, separately for each account, and only
// while that account is signed in.
const STORAGE_PREFIX = "findsooner.match-filters.";
const storageKey = (userId) => `${STORAGE_PREFIX}${userId}`;

export function clearStoredFilters() {
  try {
    Object.keys(window.sessionStorage)
      .filter((key) => key.startsWith(STORAGE_PREFIX))
      .forEach((key) => window.sessionStorage.removeItem(key));
  } catch {
    // Blocked storage holds nothing to clear.
  }
}

export function storedFilters(userId) {
  if (!userId) return DEFAULT_FILTERS;
  try {
    const saved = JSON.parse(window.sessionStorage.getItem(storageKey(userId)));
    if (!saved) return DEFAULT_FILTERS;
    return Object.fromEntries(
      Object.entries(DEFAULT_FILTERS).map(([key, fallback]) => [
        key,
        typeof saved[key] === "string" ? saved[key] : fallback,
      ]),
    );
  } catch {
    return DEFAULT_FILTERS;
  }
}

export function storeFilters(userId, filters) {
  if (!userId) return;
  try {
    window.sessionStorage.setItem(storageKey(userId), JSON.stringify(filters));
  } catch {
    // Storage can be full or blocked; the filters still work for this visit.
  }
}

export function watchedCompanyNames(watchlist, companies) {
  const names = new Map((companies || []).map((item) => [item.id, item.name]));
  return (watchlist || [])
    .map((entry) => names.get(entry.company_id))
    .filter(Boolean);
}

// Every watched company and every company in the list, with no duplicates.
export function companyNames(watched, matches) {
  return [
    ...new Set([...watched, ...matches.map((match) => match.company)]),
  ].sort((a, b) => a.localeCompare(b));
}

// Every chosen role and every role in the list. The legacy categories are a
// short fixed list, so all of them are offered while the taxonomy is off, with
// the tracks chosen or named by a posting in the list.
export function roleOptions(taxonomy, preferences, matches, current) {
  const chosen = preferences ? selectedTrackIds(preferences) : [];
  if (!taxonomy?.expanded) {
    const names = new Map();
    for (const source of [preferences, ...matches]) {
      (source?.role_tracks || []).forEach((id, index) => {
        if (!names.get(id)) names.set(id, source.role_track_labels?.[index]);
      });
    }
    const extra = [...names]
      .map(([id, name]) => ({ id, name: name || id }))
      .filter((role) => !ROLE_OPTIONS.some((option) => option.id === role.id));
    return [...ROLE_OPTIONS, ...extra];
  }
  const offered = new Set([
    ...chosen,
    ...matches.flatMap((match) => [match.role_id, ...(match.role_tracks || [])]),
    current,
  ]);
  return allTracks(taxonomy)
    .filter((track) => offered.has(track.id))
    .map((track) => ({ id: track.id, name: track.label }));
}

export function matchesFilters(match, filters) {
  const haystack =
    `${match.title} ${match.company} ${match.location}`.toLowerCase();
  return (
    (!filters.search || haystack.includes(filters.search.toLowerCase())) &&
    (filters.company === "all" || match.company === filters.company) &&
    (filters.role === "all" || hasRole(match, filters.role)) &&
    (filters.location === "all" || match.location === filters.location) &&
    (filters.freshness === "all" ||
      freshnessFor(match.detected_at).id === filters.freshness)
  );
}
