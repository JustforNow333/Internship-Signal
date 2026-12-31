import { useEffect, useState } from "react";
import { WatchlistFull, WATCHLIST_LIMIT } from "./CompanyFilters.jsx";

const plural = (count, noun) => `${count} ${noun}${count === 1 ? "" : "s"}`;

const UNCHECKED = "We can’t fully check this employer right now.";

// Why an employer is suggested: what is listed now, never history as openings.
function evidence(company) {
  const parts = [`${plural(company.open_now, "opening")} listed now`];
  if (company.new_last_30_days)
    parts.push(`${company.new_last_30_days} new in the last 30 days`);
  return parts.join(" · ");
}

function Choice({ company, detail, checked, onToggle, note, full }) {
  return (
    <li>
      <label className={checked ? "selected" : ""}>
        <input
          type="checkbox"
          checked={checked}
          disabled={full && !checked}
          onChange={() => onToggle(company.company_id)}
        />
        <span>
          <strong>{company.company}</strong>
          <small>{detail}</small>
          {note && <small className="suggestion-note">{note}</small>}
        </span>
      </label>
    </li>
  );
}

/**
 * Employers that match the user's choices, ticked into `selectedIds`.
 * Nothing is followed here; the caller decides what to do with the ticks.
 * `load` answers the API's groups; `requestKey` changes when they may.
 * `room` is how many more the watchlist can take.
 */
export default function CompanyRecommendations({
  load,
  requestKey,
  selectedIds,
  onToggle,
  onSelectMany,
  room = Infinity,
}) {
  const [resource, setResource] = useState({ status: "loading", groups: [] });
  useEffect(() => {
    let current = true;
    // Asking again keeps the last answer on screen: the list below must not jump.
    setResource((before) =>
      before.status === "ready" ? before : { status: "loading", groups: [] },
    );
    Promise.resolve()
      .then(load)
      .then((body) => {
        if (current)
          setResource({ status: "ready", groups: body?.groups || [] });
      })
      .catch(() => {
        if (current) setResource({ status: "error", groups: [] });
      });
    return () => {
      current = false;
    };
    // `load` is remade on every render; `requestKey` says when to ask again.
  }, [requestKey]);

  if (resource.status === "loading")
    return (
      <p className="suggestions-status" role="status">
        Finding employers for your choices…
      </p>
    );
  if (resource.status === "error")
    return (
      <p className="suggestions-status">
        Suggestions are unavailable right now. You can still search the company list.
      </p>
    );
  if (!resource.groups.length) return null;

  // Every current employer across the chosen roles, each once. One role's list
  // already has its own button.
  const listed = resource.groups.filter((group) => group.companies.length);
  const everyone = [
    ...new Set(listed.flatMap((group) => group.companies.map((company) => company.company_id))),
  ];
  const notTicked = everyone.filter((id) => !selectedIds.includes(id));
  // A button that would overfill the watchlist is not offered.
  const crowded = room > 0 && notTicked.length > room;

  return (
    <section className="suggestions" aria-labelledby="suggestions-title">
      <h2 id="suggestions-title">Suggested for your choices</h2>
      <p>
        Employers with openings that match what you chose. Nothing is followed
        until you add it.
      </p>
      <WatchlistFull room={room} />
      {crowded && (
        <p className="scan-note limit-note" role="status">
          Your watchlist has room for {room} more {room === 1 ? "company" : "companies"} (limit{" "}
          {WATCHLIST_LIMIT}). Tick the ones you want.
        </p>
      )}
      {listed.length > 1 && notTicked.length > 1 && notTicked.length <= room && (
        <button type="button" className="text-button" onClick={() => onSelectMany(notTicked)}>
          Select all {everyone.length} suggested employers
        </button>
      )}
      {resource.groups.map((group) => {
        const missing = group.companies
          .map((company) => company.company_id)
          .filter((id) => !selectedIds.includes(id));
        return (
          <fieldset key={group.role_id}>
            <legend>{group.role_label}</legend>
            {missing.length > 1 && missing.length <= room && (
              <button
                type="button"
                className="text-button"
                onClick={() => onSelectMany(missing)}
              >
                Select all {group.companies.length}
              </button>
            )}
            {!group.companies.length && (
              <p>
                We have no recent opening like this to point you to right now.
                Follow employers from the list and new ones will show in your matches.
              </p>
            )}
            <ul>
              {group.companies.map((company) => (
                <Choice
                  key={company.company_id}
                  company={company}
                  detail={evidence(company)}
                  note={company.collection_delayed ? UNCHECKED : ""}
                  checked={selectedIds.includes(company.company_id)}
                  onToggle={onToggle}
                  full={room <= 0}
                />
              ))}
            </ul>
            {group.earlier.length > 0 && (
              <details>
                <summary>
                  Listed this kind of role recently, none confirmed now
                </summary>
                <ul>
                  {group.earlier.map((company) => (
                    <Choice
                      key={company.company_id}
                      company={company}
                      detail={`${plural(company.postings_last_90_days, "posting")} in the last 90 days · none confirmed listed now`}
                      note={company.collection_delayed ? UNCHECKED : ""}
                      checked={selectedIds.includes(company.company_id)}
                      onToggle={onToggle}
                      full={room <= 0}
                    />
                  ))}
                </ul>
              </details>
            )}
          </fieldset>
        );
      })}
    </section>
  );
}
