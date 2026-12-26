import { useState } from "react";
import { ROLE_OPTIONS } from "./constants.js";

// Grouped role selection for the expanded taxonomy. The families, tracks and
// labels all come from GET /api/taxonomy; nothing about roles is defined here.

export const NO_TAXONOMY = { expanded: false, families: [] };

export function allTracks(taxonomy) {
  return (taxonomy?.families || []).flatMap((family) => family.tracks);
}

// Legacy categories are stored in role_ids, the other tracks in role_tracks.
export function selectedTrackIds(preferences) {
  return [...(preferences.role_ids || []), ...(preferences.role_tracks || [])];
}

// The chosen roles with their names: legacy categories by their own, tracks by
// the stored labels, which are listed in the same order as the ids.
export function selectedRoles(preferences) {
  const named = (id) =>
    ROLE_OPTIONS.find((role) => role.id === id)?.name || id;
  return [
    ...(preferences.role_ids || []).map((id) => ({ id, name: named(id) })),
    ...(preferences.role_tracks || []).map((id, index) => ({
      id,
      name: preferences.role_track_labels?.[index] || named(id),
    })),
  ];
}

export function withTracks(preferences, tracks, selected) {
  const changed = new Set(tracks.map((track) => track.id));
  const next = (stored, legacy) => [
    ...(stored || []).filter((id) => !changed.has(id)),
    ...(selected
      ? tracks.filter((track) => track.legacy === legacy).map((track) => track.id)
      : []),
  ];
  const role_tracks = next(preferences.role_tracks, false);
  const result = {
    ...preferences,
    role_ids: next(preferences.role_ids, true),
    role_tracks,
  };
  // The stored names are listed in the same order as the ids, so they move
  // together.
  if (preferences.role_track_labels) {
    const names = new Map([
      ...(preferences.role_tracks || []).map((id, index) => [
        id,
        preferences.role_track_labels[index],
      ]),
      ...tracks.map((track) => [track.id, track.label]),
    ]);
    result.role_track_labels = role_tracks.map((id) => names.get(id) || id);
  }
  return result;
}

// Tracks chosen earlier stay listed, and removable, when the taxonomy or their
// family is no longer offered. Their names come with the preferences.
export function StoredTracks({ value, onChange, offered }) {
  const tracks = value.role_tracks || [];
  const listed = new Set(offered ? allTracks(offered).map((track) => track.id) : []);
  if (tracks.every((id) => listed.has(id))) return null;
  return (
    <>
      <p className="scan-note">
        Roles you chose earlier. They can be removed here; new ones cannot be
        added right now.
      </p>
      <ul className="role-selected" aria-label="Previously chosen roles">
        {tracks.map((id, index) => {
          if (listed.has(id)) return null;
          const label = value.role_track_labels?.[index] || id;
          return (
            <li key={id}>
              <button
                type="button"
                aria-label={`Remove ${label}`}
                onClick={() =>
                  onChange({
                    ...value,
                    role_tracks: tracks.filter((track) => track !== id),
                    role_track_labels: (value.role_track_labels || []).filter(
                      (_, other) => other !== index,
                    ),
                  })
                }
              >
                {label} <span aria-hidden="true">×</span>
              </button>
            </li>
          );
        })}
      </ul>
    </>
  );
}

export default function RolePicker({ taxonomy, value, onChange }) {
  const chosen = new Set(selectedTrackIds(value));
  const [query, setQuery] = useState("");
  const [open, setOpen] = useState(() => {
    const withSelection = taxonomy.families
      .filter((family) => family.tracks.some((track) => chosen.has(track.id)))
      .map((family) => family.id);
    return new Set(
      withSelection.length
        ? withSelection
        : taxonomy.families.slice(0, 1).map((family) => family.id),
    );
  });
  const needle = query.trim().toLowerCase();
  const matches = (family, track) =>
    !needle ||
    `${family.label} ${track.label} ${track.description}`
      .toLowerCase()
      .includes(needle);
  const families = taxonomy.families
    .map((family) => ({
      ...family,
      shown: family.tracks.filter((track) => matches(family, track)),
    }))
    .filter((family) => family.shown.length);
  const selected = allTracks(taxonomy).filter((track) => chosen.has(track.id));
  const toggleOpen = (id) => {
    const next = new Set(open);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setOpen(next);
  };

  return (
    <div className="role-picker">
      <label className="field role-search">
        <span>Find a role</span>
        <input
          type="search"
          value={query}
          placeholder="Try “marketing” or “mechanical”"
          onChange={(event) => setQuery(event.target.value)}
        />
      </label>
      {selected.length > 0 && (
        <ul className="role-selected" aria-label="Selected roles">
          {selected.map((track) => (
            <li key={track.id}>
              <button
                type="button"
                onClick={() => onChange(withTracks(value, [track], false))}
                aria-label={`Remove ${track.label}`}
              >
                {track.label} <span aria-hidden="true">×</span>
              </button>
            </li>
          ))}
        </ul>
      )}
      {allTracks(taxonomy).some((track) => !track.legacy) && (
        <p className="scan-note">
          Roles marked Beta are new: coverage is limited and some postings may be
          filed under the wrong role.
          {!taxonomy.track_emails &&
            " Matches that only a Beta role finds appear in the app, without email alerts."}
        </p>
      )}
      {!families.length && <p className="scan-note">No role matches that.</p>}
      {families.map((family) => {
        const count = family.tracks.filter((track) =>
          chosen.has(track.id),
        ).length;
        const expanded = Boolean(needle) || open.has(family.id);
        const complete = count === family.tracks.length;
        return (
          <section className="role-family" key={family.id}>
            <div className="role-family-heading">
              <button
                type="button"
                className="role-family-toggle"
                aria-expanded={expanded}
                onClick={() => toggleOpen(family.id)}
              >
                <span aria-hidden="true">{expanded ? "▾" : "▸"}</span>
                <strong>{family.label}</strong>
                <small>
                  {count ? `${count} of ` : ""}
                  {family.tracks.length} {count ? "selected" : "roles"}
                </small>
              </button>
              <button
                type="button"
                className="role-family-all"
                aria-label={`${complete ? "Clear" : "Select all"} ${family.label}`}
                onClick={() =>
                  onChange(withTracks(value, family.tracks, !complete))
                }
              >
                {complete ? "Clear" : "Select all"}
              </button>
            </div>
            {expanded && (
              <div className="role-family-tracks">
                {family.shown.map((track) => {
                  const checked = chosen.has(track.id);
                  return (
                    <label
                      className={`role-option ${checked ? "selected" : ""}`}
                      key={track.id}
                    >
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={() =>
                          onChange(withTracks(value, [track], !checked))
                        }
                      />
                      <span className="role-check" aria-hidden="true">
                        {checked ? "✓" : ""}
                      </span>
                      <span>
                        <strong>
                          {track.label}
                          {!track.legacy && <em className="role-beta"> Beta</em>}
                        </strong>
                        <small>{track.description}</small>
                      </span>
                    </label>
                  );
                })}
              </div>
            )}
          </section>
        );
      })}
    </div>
  );
}
