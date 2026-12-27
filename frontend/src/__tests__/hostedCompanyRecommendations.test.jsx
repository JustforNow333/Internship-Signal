import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import App from "../App.jsx";
import { createHttpHostedApi } from "../hosted/api.js";
import CompanyRecommendations from "../hosted/CompanyRecommendations.jsx";

const GROUPS = [
  {
    role_id: "software_engineering",
    role_label: "Software engineering",
    companies: [
      { company_id: "stripe", company: "Stripe", industry_label: "", open_now: 5, new_last_30_days: 3, collection_delayed: false },
      { company_id: "bank", company: "Small Bank", industry_label: "", open_now: 1, new_last_30_days: 0, collection_delayed: true },
    ],
    earlier: [
      { company_id: "quiet", company: "Quiet Labs", postings_last_90_days: 4, collection_delayed: false },
      { company_id: "down", company: "Down Systems", postings_last_90_days: 7, collection_delayed: true },
    ],
  },
];

function renderSuggestions(overrides = {}) {
  const props = {
    load: () => Promise.resolve({ groups: GROUPS }),
    requestKey: "a",
    selectedIds: [],
    onToggle: vi.fn(),
    onSelectMany: vi.fn(),
    ...overrides,
  };
  render(<CompanyRecommendations {...props} />);
  return props;
}

describe("suggested companies", () => {
  it("says why each employer is suggested, keeping history apart", async () => {
    renderSuggestions();

    expect(await screen.findByText("Suggested for your choices")).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: /Stripe/ }).closest("label").textContent).toContain(
      "5 openings listed now · 3 new in the last 30 days",
    );
    const bank = screen.getByRole("checkbox", { name: /Small Bank/ }).closest("label").textContent;
    expect(bank).toContain("1 opening listed now");
    expect(bank).toContain("can’t fully check");
    expect(screen.getByRole("checkbox", { name: /Quiet Labs/ }).closest("details").textContent).toContain(
      "4 postings in the last 90 days · none confirmed listed now",
    );
    expect(screen.getByRole("checkbox", { name: /Quiet Labs/ }).closest("label").textContent).not.toContain("can’t fully check");
    expect(screen.getByRole("checkbox", { name: /Down Systems/ }).closest("label").textContent).toContain("can’t fully check");
  });

  it("ticks one or all current employers, never the history ones", async () => {
    const props = renderSuggestions();
    await screen.findByText("Suggested for your choices");

    fireEvent.click(screen.getByRole("checkbox", { name: /Stripe/ }));
    fireEvent.click(screen.getByRole("button", { name: "Select all 2" }));

    expect(props.onToggle).toHaveBeenCalledWith("stripe");
    expect(props.onSelectMany).toHaveBeenCalledWith(["stripe", "bank"]);
  });

  it("ticks every current employer across roles at once, each only once", async () => {
    const second = {
      role_id: "investment_banking",
      role_label: "Investment banking",
      companies: [
        { company_id: "bank", company: "Small Bank", industry_label: "", open_now: 2, new_last_30_days: 0, collection_delayed: false },
        { company_id: "boutique", company: "Boutique", industry_label: "", open_now: 1, new_last_30_days: 1, collection_delayed: false },
      ],
      earlier: [{ company_id: "past", company: "Past Partners", postings_last_90_days: 2, collection_delayed: false }],
    };
    const props = renderSuggestions({ load: () => Promise.resolve({ groups: [...GROUPS, second] }), selectedIds: ["stripe"] });
    await screen.findByText("Suggested for your choices");

    fireEvent.click(screen.getByRole("button", { name: "Select all 3 suggested employers" }));

    expect(props.onSelectMany).toHaveBeenCalledWith(["bank", "boutique"]);
  });

  it("offers no second button when one role's list already has it", async () => {
    renderSuggestions();
    await screen.findByText("Suggested for your choices");

    expect(screen.queryByRole("button", { name: /suggested employers/ })).toBeNull();
  });

  it("keeps the suggestions on screen while asking again", async () => {
    let answer;
    const load = vi.fn(() =>
      load.mock.calls.length === 1
        ? Promise.resolve({ groups: GROUPS })
        : new Promise((resolve) => { answer = resolve; }),
    );
    const props = { selectedIds: [], onToggle: vi.fn(), onSelectMany: vi.fn(), load };
    const view = render(<CompanyRecommendations {...props} requestKey="a" />);
    await screen.findByText("Suggested for your choices");

    view.rerender(<CompanyRecommendations {...props} requestKey="b" />);
    await waitFor(() => expect(load).toHaveBeenCalledTimes(2));

    expect(screen.getByRole("checkbox", { name: /Stripe/ })).toBeInTheDocument();
    expect(screen.queryByRole("status")).toBeNull();

    answer({ groups: [] });
    await waitFor(() => expect(screen.queryByText("Suggested for your choices")).toBeNull());
  });

  it("stays quiet when there is nothing to suggest", async () => {
    const load = vi.fn(() => Promise.resolve({ groups: [] }));
    renderSuggestions({ load });

    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
    expect(screen.queryByText("Suggested for your choices")).toBeNull();
  });

  it("says so when a chosen role has nothing to suggest", async () => {
    renderSuggestions({
      load: () =>
        Promise.resolve({
          groups: [{ role_id: "biomedical_engineering", role_label: "Biomedical", companies: [], earlier: [] }],
        }),
    });

    expect(await screen.findByText(/no recent opening like this to point you to/i)).toBeInTheDocument();
    expect(screen.getByText("Biomedical")).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Select all/ })).not.toBeInTheDocument();
  });

  it("says when suggestions cannot be read", async () => {
    renderSuggestions({ load: () => Promise.reject(new Error("down")) });

    expect(await screen.findByText(/Suggestions are unavailable/)).toBeInTheDocument();
  });
});

const WORKSPACE = {
  "/api/companies": [
    { id: "stripe", name: "Stripe", aliases: [], coverage: "direct", selectable: true },
    { id: "bank", name: "Small Bank", aliases: [], coverage: "direct", selectable: true },
  ],
  "/api/me": { id: "user-1", email: "student@example.com", email_verified: true, last_successful_scan_at: null },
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

describe("suggested companies on the watchlist page", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("adds everything ticked in one request and follows nothing before that", async () => {
    let watchlist = [];
    const puts = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url, options = {}) => {
        const reply = (body) => ({ ok: true, status: 200, json: async () => body });
        if (url === "/api/watchlist" && options.method === "PUT") {
          puts.push(JSON.parse(options.body));
          watchlist = puts.at(-1).companies ?? puts.at(-1);
          return reply(watchlist);
        }
        if (url === "/api/watchlist") return reply(watchlist);
        if (url.startsWith("/api/company-recommendations")) return reply({ groups: watchlist.length ? [] : GROUPS });
        if (url.startsWith("/api/matches")) return reply({ items: [], limit: 50, offset: 0, total: 0, has_more: false });
        return reply(WORKSPACE[url] ?? {});
      }),
    );
    render(<App initialPath="/app/watchlist" client={createHttpHostedApi()} />);
    const suggestions = await screen.findByRole("region", { name: "Suggested for your choices" });
    expect(screen.queryByRole("button", { name: /^Add \d+ compan/ })).toBeNull();

    fireEvent.click(within(suggestions).getByRole("button", { name: "Select all 2" }));
    expect(puts).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Add 2 companies to watchlist" }));

    expect(await screen.findByText(/2 companies added to your watchlist\./)).toBeInTheDocument();
    expect(puts).toHaveLength(1);
    expect(JSON.stringify(puts[0])).toContain("stripe");
    expect(JSON.stringify(puts[0])).toContain("bank");
  });
});

describe("choices sent with a suggestion request", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("previews unsaved choices in the query", async () => {
    const fetchMock = vi.fn(async () => ({ ok: true, status: 200, json: async () => ({ groups: [] }) }));
    vi.stubGlobal("fetch", fetchMock);

    await createHttpHostedApi().getCompanyRecommendations({
      roles: ["data_science", "investment_banking"],
      career_levels: ["internship"],
      preferred_locations: ["United States"],
      include_remote: false,
      internship_season: "Summer 2027",
    });

    expect(fetchMock.mock.calls[0][0]).toBe(
      "/api/company-recommendations?role=data_science&role=investment_banking&level=internship&location=United+States&remote=false&season=Summer+2027",
    );
  });
});
