import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import CompanyCatalog from "../hosted/CompanyCatalog.jsx";
import WatchlistPage from "../hosted/WatchlistPage.jsx";

const DELAYED = "We can’t fully check this employer right now.";
const PARTIAL =
  "We may be missing some openings or details here. Check the employer’s site too.";

const company = (name, coverage) => ({
  id: name,
  name,
  aliases: [],
  coverage,
  industry: "software",
  industry_label: "Software",
  hiring_families: ["engineering"],
  selectable: true,
});

const COMPANIES = [
  company("Fine", "direct"),
  company("Listed", "backstop"),
  company("Down", "delayed"),
  company("Some", "partial"),
];

const row = (name) => screen.getByRole("heading", { name }).closest("article");

describe("an employer that cannot be fully checked", () => {
  it.each([
    ["the company picker", <CompanyCatalog companies={COMPANIES} selectedIds={[]} onToggle={vi.fn()} />],
    ["the watchlist", <WatchlistPage companies={COMPANIES} watchlist={[]} saveWatchlist={vi.fn()} requestCompany={vi.fn()} />],
  ])("says so in %s, and only there", (_where, page) => {
    render(page);

    expect(row("Down").textContent).toContain(DELAYED);
    expect(row("Some").textContent).toContain(PARTIAL);
    for (const name of ["Fine", "Listed"]) {
      expect(row(name).textContent).not.toContain("openings");
      expect(row(name).textContent).not.toContain("check this employer");
    }
  });
});
