import { useRef } from "react";
import EmptyState from "../components/EmptyState.jsx";
import {
  CompanyFilterSelects,
  useCompanyFilters,
  WatchlistFull,
  WATCHLIST_LIMIT,
} from "./CompanyFilters.jsx";
import { CompanyMark } from "./ui.jsx";
import { COVERAGE_NOTES } from "./constants.js";

export default function CompanyCatalog({
  companies,
  selectedIds,
  onToggle,
  onSelectMany,
  heading = "Supported companies",
  taxonomy,
}) {
  const filters = useCompanyFilters(companies, taxonomy);
  const { query, setQuery, visible } = filters;
  const room = WATCHLIST_LIMIT - selectedIds.length;
  const searchRef = useRef(null);
  // Ready for the next name: a phone keeps its keyboard up.
  const clearSearch = () => {
    setQuery("");
    searchRef.current?.focus({ preventScroll: true });
  };

  return (
    <section
      className={`company-catalog${query && !filters.narrowed ? " searching" : ""}`}
      aria-labelledby="company-catalog-title"
    >
      <div className="catalog-toolbar">
        <div>
          <h2 id="company-catalog-title">{heading}</h2>
          <p>
            <strong>{selectedIds.length}</strong>{" "}
            {selectedIds.length === 1 ? "company" : "companies"} selected
          </p>
        </div>
        <label className="search-field">
          <span className="sr-only">Search supported companies</span>
          <span aria-hidden="true">⌕</span>
          <input
            ref={searchRef}
            type="search"
            placeholder="Search supported companies"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
          {query && (
            <button
              type="button"
              className="clear-search"
              aria-label="Clear company search"
              onClick={clearSearch}
            >
              ×
            </button>
          )}
        </label>
      </div>
      <CompanyFilterSelects
        filters={filters}
        total={companies.length}
        bulk={onSelectMany && { selectedIds, onAdd: onSelectMany }}
      />
      <WatchlistFull room={room} />
      {visible.length ? (
        <div className="company-list">
          {visible.map((company) => {
            const selected = selectedIds.includes(company.id);
            const selectable = company.selectable !== false;
            return (
              <article
                className={`company-row ${selected ? "selected" : ""}`}
                key={company.id}
              >
                <CompanyMark company={company} />
                <div className="company-identity">
                  <h3>{company.name}</h3>
                  {company.industry_label && (
                    <p className="company-industry">{company.industry_label}</p>
                  )}
                  {COVERAGE_NOTES[company.coverage] && (
                    <p className="company-coverage-note">
                      {COVERAGE_NOTES[company.coverage]}
                    </p>
                  )}
                </div>
                <button
                  type="button"
                  className={selected ? "selected-button" : "add-button"}
                  aria-pressed={selected}
                  aria-label={
                    selectable
                      ? `${selected ? "Remove" : "Add"} ${company.name}`
                      : `${company.name} unavailable`
                  }
                  disabled={!selectable || (!selected && room <= 0)}
                  onClick={() => onToggle(company.id)}
                >
                  {!selectable ? (
                    "Unavailable"
                  ) : selected ? (
                    <>
                      <span aria-hidden="true">✓</span> Selected
                    </>
                  ) : (
                    <>
                      <span aria-hidden="true">+</span> Add
                    </>
                  )}
                </button>
              </article>
            );
          })}
        </div>
      ) : (
        <EmptyState
          glyph="⌕"
          title="No supported companies match your search"
          hint={
            filters.narrowed
              ? "No company in this view. Clear a filter, or try a shorter name."
              : "Try a shorter name, or clear the search to browse the full catalog."
          }
        />
      )}
    </section>
  );
}
