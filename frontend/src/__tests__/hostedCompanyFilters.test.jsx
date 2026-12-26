import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import App from "../App.jsx";
import { createMockHostedApi } from "../hosted/api.js";
import { makeHostedFixtures } from "../hosted/fixtures.js";

const COMPANIES = [
  {
    id: "boeing",
    name: "Boeing",
    coverage: "direct",
    industry: "aerospace_defense",
    industry_label: "Aerospace & defense",
    hiring_families: ["engineering"],
  },
  {
    id: "lazard",
    name: "Lazard",
    coverage: "direct",
    industry: "investment_banking",
    industry_label: "Investment banking",
    hiring_families: ["finance"],
  },
  {
    id: "stripe",
    name: "Stripe",
    coverage: "direct",
    industry: "banking_fintech",
    industry_label: "Banking & fintech",
    hiring_families: ["technology", "finance"],
  },
];

async function renderWatchlist(companies = COMPANIES) {
  const client = createMockHostedApi({
    fixtures: { ...makeHostedFixtures(), companies },
  });
  render(<App client={client} initialPath="/app/watchlist" />);
  await screen.findByRole("heading", { name: "Watchlist" });
}

const names = () =>
  screen.queryAllByRole("heading", { level: 3 }).map((node) => node.textContent);

describe("company filters", () => {
  it("narrows by the employer's industry and by open role families", async () => {
    await renderWatchlist();

    fireEvent.change(screen.getByLabelText("Has early-career openings in"), {
      target: { value: "finance" },
    });
    expect(names()).toEqual(["Lazard", "Stripe"]);

    fireEvent.change(screen.getByLabelText("Employer industry"), {
      target: { value: "banking_fintech" },
    });
    expect(names()).toEqual(["Stripe"]);
    expect(screen.getByText(/Showing 1 of 3 companies/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(names()).toEqual(["Boeing", "Lazard", "Stripe"]);
  });

  it("offers no filters when the server names no industries", async () => {
    await renderWatchlist([{ id: "stripe", name: "Stripe", coverage: "direct" }]);

    expect(screen.queryByLabelText("Employer industry")).not.toBeInTheDocument();
    expect(names()).toEqual(["Stripe"]);
  });
});
