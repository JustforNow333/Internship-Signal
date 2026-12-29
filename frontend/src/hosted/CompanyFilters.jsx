import { useMemo, useState } from "react";

// The most companies a watchlist holds; the server refuses more.
export const WATCHLIST_LIMIT = 200;

// An employer's industry says what the company does. The role families say what
// kinds of early-career openings it has right now. Both narrow this list only:
// which postings match is decided by the roles chosen in Settings.
export function useCompanyFilters(companies, taxonomy) {
  const [query, setQuery] = useState("");
  const [industry, setIndustry] = useState("");
  const [family, setFamily] = useState("");

  const industries = useMemo(() => {
    const labels = new Map(
      companies
        .filter((company) => company.industry && company.industry_label)
        .map((company) => [company.industry, company.industry_label]),
    );
    return [...labels].sort((a, b) => a[1].localeCompare(b[1]));
  }, [companies]);

  const families = useMemo(() => {
    const open = new Set(
      companies.flatMap((company) => company.hiring_families || []),
    );
    return (taxonomy?.families?.length ? taxonomy.families : FAMILIES).filter(
      (item) => open.has(item.id),
    );
  }, [companies, taxonomy]);

  const visible = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return companies.filter(
      (company) =>
        (!needle ||
          [company.name, ...(company.aliases || [])].some((name) =>
            name.toLowerCase().includes(needle),
          )) &&
        (!industry || company.industry === industry) &&
        (!family || (company.hiring_families || []).includes(family)),
    );
  }, [companies, query, industry, family]);

  const narrowed = Boolean(industry || family);
  const clear = () => {
    setQuery("");
    setIndustry("");
    setFamily("");
  };
  return {
    query,
    setQuery,
    industry,
    setIndustry,
    family,
    setFamily,
    industries,
    families,
    visible,
    narrowed,
    clear,
  };
}

// Used when the server offers no taxonomy.
const FAMILIES = [
  { id: "technology", label: "Software, data & product" },
  { id: "finance", label: "Finance" },
  { id: "marketing", label: "Marketing & communications" },
  { id: "engineering", label: "Engineering" },
  { id: "business", label: "Business & consulting" },
];

export const WATCHLIST_FULL = `Your watchlist is full (${WATCHLIST_LIMIT} companies). Remove one to add another.`;

export function WatchlistFull({ room }) {
  return room > 0 ? null : (
    <p className="scan-note limit-note" role="status">
      {WATCHLIST_FULL}
    </p>
  );
}

// Follow a whole narrowed list at once, such as every bank. Never offered for
// the unfiltered catalog.
function AddAllShown({ visible, selectedIds, onAdd, disabled }) {
  const ids = visible
    .filter((company) => company.selectable !== false && !selectedIds.includes(company.id))
    .map((company) => company.id);
  if (ids.length < 2) return null;
  if (selectedIds.length + ids.length > WATCHLIST_LIMIT)
    return (
      <p className="scan-note">
        Narrow the list to add them all: a watchlist holds up to {WATCHLIST_LIMIT}{" "}
        companies.
      </p>
    );
  return (
    <button type="button" className="secondary" disabled={disabled} onClick={() => onAdd(ids)}>
      Add all {ids.length} shown
    </button>
  );
}

export function CompanyFilterSelects({ filters, total, bulk }) {
  if (!filters.industries.length) return null;
  return (
    <div className="company-filters">
      <label className="field">
        <span>Employer industry</span>
        <select
          value={filters.industry}
          onChange={(event) => filters.setIndustry(event.target.value)}
        >
          <option value="">All industries</option>
          {filters.industries.map(([id, label]) => (
            <option key={id} value={id}>
              {label}
            </option>
          ))}
        </select>
      </label>
      <label className="field">
        <span>Has early-career openings in</span>
        <select
          value={filters.family}
          onChange={(event) => filters.setFamily(event.target.value)}
        >
          <option value="">Any or none right now</option>
          {filters.families.map((item) => (
            <option key={item.id} value={item.id}>
              {item.label}
            </option>
          ))}
        </select>
      </label>
      <p className="scan-note" aria-live="polite">
        Showing {filters.visible.length} of {total} companies.
        {filters.narrowed && (
          <>
            {" "}
            <button type="button" className="link-button" onClick={filters.clear}>
              Clear filters
            </button>
          </>
        )}
      </p>
      {bulk && filters.narrowed && <AddAllShown visible={filters.visible} {...bulk} />}
    </div>
  );
}
