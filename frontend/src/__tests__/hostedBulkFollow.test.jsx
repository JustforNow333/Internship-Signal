import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import CompanyCatalog from "../hosted/CompanyCatalog.jsx";
import WatchlistPage from "../hosted/WatchlistPage.jsx";

const company = (id, industry, extra = {}) => ({
  id,
  name: id,
  aliases: [],
  industry,
  industry_label: industry,
  hiring_families: ["finance"],
  selectable: true,
  ...extra,
});

const COMPANIES = [
  company("Alpha", "banking"),
  company("Bravo", "banking"),
  company("Closed", "banking", { selectable: false }),
  company("Delta", "banking"),
  company("Echo", "software"),
];

const chooseIndustry = (value) =>
  fireEvent.change(screen.getByLabelText("Employer industry"), { target: { value } });

const ADD_ALL = /^Add all \d+ shown/;

describe("following a whole filtered list", () => {
  it("offers nothing until the list is narrowed", () => {
    render(<CompanyCatalog companies={COMPANIES} selectedIds={[]} onToggle={vi.fn()} onSelectMany={vi.fn()} />);

    expect(screen.queryByRole("button", { name: ADD_ALL })).toBeNull();
  });

  it("adds every shown company that can be followed and is not already", () => {
    const onSelectMany = vi.fn();
    render(<CompanyCatalog companies={COMPANIES} selectedIds={["Bravo"]} onToggle={vi.fn()} onSelectMany={onSelectMany} />);

    chooseIndustry("banking");
    fireEvent.click(screen.getByRole("button", { name: "Add all 2 shown" }));

    expect(onSelectMany).toHaveBeenCalledWith(["Alpha", "Delta"]);
  });

  it("says why when they would not all fit on a watchlist", () => {
    const many = Array.from({ length: 201 }, (_, index) => company(`Bank ${index}`, "banking"));
    render(<CompanyCatalog companies={many} selectedIds={[]} onToggle={vi.fn()} onSelectMany={vi.fn()} />);

    chooseIndustry("banking");

    expect(screen.queryByRole("button", { name: ADD_ALL })).toBeNull();
    expect(screen.getByText(/a watchlist holds up to 200 companies/i)).toBeInTheDocument();
  });

  it("counts companies already selected against the limit", () => {
    const already = Array.from({ length: 199 }, (_, index) => `other-${index}`);
    render(<CompanyCatalog companies={COMPANIES} selectedIds={already} onToggle={vi.fn()} onSelectMany={vi.fn()} />);

    chooseIndustry("banking");

    expect(screen.queryByRole("button", { name: ADD_ALL })).toBeNull();
    expect(screen.getByText(/a watchlist holds up to 200 companies/i)).toBeInTheDocument();
  });

  it("saves them all in one request on the watchlist page", async () => {
    const saveWatchlist = vi.fn(async () => {});
    render(
      <WatchlistPage
        companies={COMPANIES}
        watchlist={[{ company_id: "Echo", paused: false }]}
        saveWatchlist={saveWatchlist}
        requestCompany={vi.fn()}
      />,
    );

    chooseIndustry("banking");
    fireEvent.click(screen.getByRole("button", { name: "Add all 3 shown" }));

    expect(await screen.findByText(/3 companies added to your watchlist\./)).toBeInTheDocument();
    expect(saveWatchlist).toHaveBeenCalledTimes(1);
    expect(saveWatchlist.mock.calls[0][0].map((entry) => entry.company_id)).toEqual(["Echo", "Alpha", "Bravo", "Delta"]);
  });
});
