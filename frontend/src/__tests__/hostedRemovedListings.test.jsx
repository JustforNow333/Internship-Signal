import { fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import App from "../App.jsx";
import { createHttpHostedApi } from "../hosted/api.js";
import MatchCard from "../hosted/MatchCard.jsx";
import MatchDrawer from "../hosted/MatchDrawer.jsx";
import { normalizeMatch } from "../hosted/matchModel.js";

// Listings their own source no longer lists: out of the way by default, never lost.

let nextId = 0;
function apiMatch(overrides = {}) {
  nextId += 1;
  const suffix = String(nextId).padStart(12, "0");
  return {
    id: `11111111-1111-4111-8111-${suffix}`,
    job_id: `22222222-2222-4222-8222-${suffix}`,
    company_id: "stripe",
    company: "Stripe",
    title: `Intern ${nextId}`,
    location: "New York, NY",
    remote: false,
    remote_status: "",
    role_id: "software_engineering",
    application_url: "https://example.test/job",
    posting_date: null,
    deadline: null,
    is_open: true,
    match_reasons: [],
    matched_at: new Date(Date.now() - nextId * 60_000).toISOString(),
    last_matched_at: new Date(Date.now() - nextId * 60_000).toISOString(),
    no_longer_matches_at: null,
    saved_at: null,
    dismissed_at: null,
    applied_at: null,
    no_longer_listed: false,
    ...overrides,
  };
}

const WORKSPACE = {
  "/api/companies": [],
  "/api/me": {
    id: "user-1",
    email: "student@example.com",
    email_verified: true,
    last_successful_scan_at: null,
  },
  "/api/preferences": {
    role_ids: ["software_engineering"],
    preferred_locations: [],
    include_remote: true,
    internship_season: "Any season",
    alert_frequency: "as_detected",
    globally_paused: false,
  },
  "/api/watchlist": [],
};

function renderAt(path, matches, workspace = {}) {
  const answers = { ...WORKSPACE, ...workspace };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url) => ({
      ok: true,
      status: 200,
      json: async () =>
        url in answers
          ? answers[url]
          : { items: matches, limit: 50, offset: 0, total: matches.length, has_more: false },
    })),
  );
  render(<App initialPath={path} client={createHttpHostedApi()} />);
}

const list = () => screen.getByRole("region", { name: "Job matches" });
const cardTitles = () =>
  within(list())
    .queryAllByRole("article")
    .map((card) => within(card).getByRole("heading").textContent)
    .sort();

const workspace = () => [
  apiMatch({ title: "Listed Intern" }),
  apiMatch({ title: "Gone Intern", no_longer_listed: true }),
  apiMatch({ title: "Gone Saved Intern", no_longer_listed: true, saved_at: new Date().toISOString() }),
  apiMatch({ title: "Gone Applied Intern", no_longer_listed: true, applied_at: new Date().toISOString() }),
];

describe("listings that left their source", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("hides them from Active, keeping the ones the user saved or applied to", async () => {
    renderAt("/app/matches", workspace());

    expect(await screen.findByText("Listed Intern")).toBeInTheDocument();
    expect(cardTitles()).toEqual(["Gone Applied Intern", "Gone Saved Intern", "Listed Intern"]);
    expect(screen.getByText("1 listing no longer listed by its source is hidden.")).toBeInTheDocument();
  });

  it("shows them again on request and hides them again", async () => {
    renderAt("/app/matches", workspace());
    await screen.findByText("Listed Intern");

    fireEvent.click(screen.getByRole("button", { name: "Show it" }));
    expect(cardTitles()).toContain("Gone Intern");

    fireEvent.click(screen.getByRole("button", { name: "Hide it" }));
    expect(cardTitles()).not.toContain("Gone Intern");
  });

  it("says where they went when nothing else is left", async () => {
    renderAt("/app/matches", [
      apiMatch({ title: "Gone Intern", no_longer_listed: true }),
      apiMatch({ title: "Also Gone Intern", no_longer_listed: true }),
    ]);

    expect(await screen.findByText("No current listings")).toBeInTheDocument();
    expect(screen.getByText("2 listings no longer listed by their source are hidden.")).toBeInTheDocument();
    expect(screen.queryByText("No matching jobs yet")).toBeNull();
  });

  it("says nothing when none has left", async () => {
    renderAt("/app/matches", [apiMatch({ title: "Listed Intern" })]);

    await screen.findByText("Listed Intern");
    expect(screen.queryByText(/no longer listed/i)).toBeNull();
  });

  it("does not call a hidden match a missing or newly arrived one", async () => {
    renderAt("/app/matches", [
      apiMatch({ title: "Listed Intern" }),
      apiMatch({ title: "Gone Intern", company: "Datadog", company_id: "datadog", no_longer_listed: true }),
    ], {
      "/api/companies": [{ id: "datadog", name: "Datadog" }, { id: "stripe", name: "Stripe" }],
      "/api/watchlist": [{ company_id: "datadog" }, { company_id: "stripe" }],
    });
    await screen.findByText("Listed Intern");

    fireEvent.change(screen.getByRole("combobox", { name: "Company filter" }), {
      target: { value: "Datadog" },
    });

    expect(
      await screen.findByText("1 match here is hidden: its source no longer lists it."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/arrived since this page loaded/i)).toBeNull();
    expect(
      fetch.mock.calls.some(([url]) => String(url).startsWith("/api/match-explanation")),
    ).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Show it" }));
    expect(cardTitles()).toEqual(["Gone Intern"]);
  });

  it("leaves them off the dashboard", async () => {
    renderAt("/app/dashboard", [
      apiMatch({ title: "Gone Intern", no_longer_listed: true }),
      apiMatch({ title: "Listed Intern" }),
    ]);

    // The card and the alert preview both show the newest listed match.
    expect((await screen.findAllByRole("heading", { name: "Listed Intern" })).length).toBeGreaterThan(0);
    expect(screen.queryByText("Gone Intern")).toBeNull();
  });

  it("says so on the card and in the drawer", () => {
    const match = normalizeMatch(apiMatch({ no_longer_listed: true }));
    const { unmount } = render(<MatchCard match={match} onOpen={vi.fn()} />);
    expect(screen.getByText("No longer listed by its source")).toBeInTheDocument();
    unmount();

    render(<MatchDrawer match={match} onClose={vi.fn()} />);
    expect(screen.getByRole("region", { name: "Listing freshness" }).textContent).toContain(
      "may have been filled or withdrawn",
    );
  });

  it("treats a response without the field as listed", () => {
    const record = apiMatch();
    delete record.no_longer_listed;
    expect(normalizeMatch(record).no_longer_listed).toBe(false);
  });
});
