import { useState } from "react";
import EmptyState from "../components/EmptyState.jsx";
import CompanyRecommendations from "./CompanyRecommendations.jsx";
import { COVERAGE_NOTES } from "./constants.js";
import {
  CompanyFilterSelects,
  useCompanyFilters,
  WatchlistFull,
  WATCHLIST_FULL,
  WATCHLIST_LIMIT,
} from "./CompanyFilters.jsx";
import {
  CompanyMark,
  RequestCompanyDialog,
  SuccessNotice,
} from "./ui.jsx";

export default function WatchlistPage({
  companies,
  watchlist,
  saveWatchlist,
  requestCompany,
  taxonomy,
  suggestCompanies,
}) {
  const filters = useCompanyFilters(companies, taxonomy);
  const { query, setQuery, visible } = filters;
  const [requestOpen, setRequestOpen] = useState(false);
  const [savingId, setSavingId] = useState("");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const entryFor = (id) => watchlist.find((entry) => entry.company_id === id);
  const saving = Boolean(savingId);
  // Suggested employers ticked but not yet added.
  const [ticked, setTicked] = useState([]);
  const toAdd = ticked.filter((id) => !entryFor(id));
  const room = WATCHLIST_LIMIT - watchlist.length;
  // Suggestions leave out watched employers, so ask again after a change.
  const suggestKey = watchlist
    .map((entry) => entry.company_id)
    .sort()
    .join(",");

  const addMany = async (ids, source) => {
    setNotice("");
    setError("");
    if (ids.length > room) {
      setError(room > 0 ? `A watchlist holds up to ${WATCHLIST_LIMIT} companies; there is room for ${room}.` : WATCHLIST_FULL);
      return;
    }
    setSavingId(source);
    try {
      await saveWatchlist([
        ...watchlist,
        ...ids.map((id) => ({ company_id: id, paused: false })),
      ]);
      setNotice(
        `${ids.length} ${ids.length === 1 ? "company" : "companies"} added to your watchlist.`,
      );
      setTicked([]);
    } catch (saveError) {
      setError(saveError.message || "Your watchlist could not be updated.");
    } finally {
      setSavingId("");
    }
  };

  const persist = async (company, action) => {
    setSavingId(company.id);
    setNotice("");
    setError("");
    const entry = entryFor(company.id);
    let next;
    if (action === "add")
      next = [...watchlist, { company_id: company.id, paused: false }];
    else if (action === "remove")
      next = watchlist.filter((item) => item.company_id !== company.id);
    else
      next = watchlist.map((item) =>
        item.company_id === company.id
          ? { ...item, paused: !item.paused }
          : item,
      );
    try {
      await saveWatchlist(next);
      setNotice(
        action === "add"
          ? `${company.name} added to your watchlist.`
          : action === "remove"
            ? `${company.name} removed from your watchlist.`
            : `${company.name} monitoring ${entry.paused ? "resumed" : "paused"}.`,
      );
    } catch (saveError) {
      setError(saveError.message || "Your watchlist could not be updated.");
    } finally {
      setSavingId("");
    }
  };

  return (
    <>
      <div className="page-heading">
        <div>
          <p className="eyebrow">Personal company coverage</p>
          <h1>Watchlist</h1>
          <p>
            Choose exactly which supported companies FindSooner should monitor
            for your account.
          </p>
        </div>
        <button className="secondary" onClick={() => setRequestOpen(true)}>
          Request a company
        </button>
      </div>
      <section className="watchlist-summary">
        <div>
          <strong>{watchlist.length}</strong>
          <span>companies on your watchlist</span>
        </div>
        <p>
          <span className="live-dot" />{" "}
          {watchlist.filter((entry) => !entry.paused).length} actively monitored
        </p>
      </section>
      {notice && <SuccessNotice>{notice}</SuccessNotice>}
      {error && (
        <div className="error-banner" role="alert">
          {error}
        </div>
      )}
      {suggestCompanies && (
        <>
          <CompanyRecommendations
            load={() => suggestCompanies()}
            requestKey={suggestKey}
            selectedIds={toAdd}
            room={room - toAdd.length}
            onToggle={(id) =>
              setTicked(
                ticked.includes(id)
                  ? ticked.filter((item) => item !== id)
                  : [...ticked, id],
              )
            }
            onSelectMany={(ids) => setTicked([...new Set([...ticked, ...ids])])}
          />
          {toAdd.length > 0 && (
            <div className="suggestions-add">
              <button className="primary" disabled={saving} onClick={() => addMany(toAdd, "suggestions")}>
                Add {toAdd.length}{" "}
                {toAdd.length === 1 ? "company" : "companies"} to watchlist
              </button>
            </div>
          )}
        </>
      )}
      <section
        className="watchlist-catalog"
        aria-labelledby="watchlist-catalog-title"
      >
        <div className="catalog-toolbar">
          <div>
            <p className="eyebrow">Supported catalog</p>
            <h2 id="watchlist-catalog-title">Companies</h2>
          </div>
          <label className="search-field">
            <span className="sr-only">Search supported companies</span>
            <span aria-hidden="true">⌕</span>
            <input
              type="search"
              placeholder="Search supported companies"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
            />
          </label>
        </div>
        <CompanyFilterSelects
          filters={filters}
          total={companies.length}
          bulk={{
            selectedIds: watchlist.map((entry) => entry.company_id),
            onAdd: (ids) => addMany(ids, "shown"),
            disabled: saving,
          }}
        />
        <WatchlistFull room={room} />
        {visible.length ? (
          <div className="watchlist-grid">
            {visible.map((company) => {
              const entry = entryFor(company.id);
              return (
                <article
                  className={`watch-company-card ${entry ? "watched" : ""}`}
                  key={company.id}
                >
                  <div className="watch-company-main">
                    <CompanyMark company={company} />
                    <div>
                      <h3>{company.name}</h3>
                      {company.industry_label && (
                        <p className="company-industry">
                          {company.industry_label}
                        </p>
                      )}
                      {COVERAGE_NOTES[company.coverage] && (
                        <p className="company-coverage-note">
                          {COVERAGE_NOTES[company.coverage]}
                        </p>
                      )}
                    </div>
                    {entry && (
                      <span
                        className={`monitor-state ${entry.paused ? "paused" : "active"}`}
                      >
                        {entry.paused ? "Paused" : "Active"}
                      </span>
                    )}
                  </div>
                  <div className="watch-company-actions">
                    {entry ? (
                      <>
                        <button
                          disabled={saving}
                          onClick={() => persist(company, "pause")}
                        >
                          {entry.paused
                            ? "Resume monitoring"
                            : "Pause monitoring"}
                        </button>
                        <button
                          className="danger-ghost"
                          disabled={saving}
                          onClick={() => persist(company, "remove")}
                        >
                          Remove
                        </button>
                      </>
                    ) : (
                      <button
                        className="add-button"
                        disabled={saving || company.selectable === false || room <= 0}
                        onClick={() => persist(company, "add")}
                      >
                        {company.selectable === false
                          ? "Unavailable"
                          : "+ Add to watchlist"}
                      </button>
                    )}
                  </div>
                </article>
              );
            })}
          </div>
        ) : (
          <div className="empty-card">
            <EmptyState
              glyph="⌕"
              title="No supported company found"
              hint="Try another spelling, or request a company for future coverage review."
            />
            <button onClick={() => setRequestOpen(true)}>
              Request this company
            </button>
          </div>
        )}
      </section>
      <RequestCompanyDialog
        open={requestOpen}
        onClose={() => setRequestOpen(false)}
        onSubmit={requestCompany}
      />
    </>
  );
}
