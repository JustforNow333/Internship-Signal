import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import App from "../App.jsx";
import MatchesPage from "../hosted/MatchesPage.jsx";
import { createMockHostedApi } from "../hosted/api.js";
import { makeHostedFixtures } from "../hosted/fixtures.js";
import { normalizeMatch } from "../hosted/matchModel.js";

const track = (id, label, legacy = false) => ({
  id,
  label,
  legacy,
  description: `${label} roles`,
});

const TAXONOMY = {
  expanded: true,
  families: [
    {
      id: "technology",
      label: "Technology",
      tracks: [
        track("software_engineering", "Software Engineering", true),
        track("data_science", "Data Science", true),
      ],
    },
    {
      id: "marketing",
      label: "Marketing",
      tracks: [
        track("product_marketing", "Product Marketing"),
        track("brand_management", "Brand Management"),
      ],
    },
  ],
};

const COMPANIES = [
  { id: "stripe", name: "Stripe" },
  { id: "figma", name: "Figma" },
  { id: "datadog", name: "Datadog" },
];

const match = (index, company, roleId, title, extra = {}) =>
  normalizeMatch({
    id: `00000000-0000-4000-8000-00000000000${index}`,
    job_id: `00000000-0000-4000-9000-00000000000${index}`,
    company_id: company.toLowerCase(),
    company,
    title,
    location: "New York, NY",
    role_id: roleId,
    career_level: "internship",
    application_url: `https://example.com/jobs/${index}`,
    is_open: true,
    match_reasons: [{ code: "role_selected", value: roleId }],
    matched_at: "2026-10-24T12:00:00Z",
    last_matched_at: "2026-10-24T12:00:00Z",
    ...extra,
  });

const MATCHES = [
  match(1, "Stripe", "software_engineering", "Payments Intern"),
  match(2, "Stripe", "software_engineering", "Billing Intern"),
  match(3, "Figma", "data_science", "Insights Intern"),
];

const props = (overrides = {}) => ({
  matches: MATCHES,
  taxonomy: TAXONOMY,
  updateMatch: vi.fn(),
  loadMatchView: vi.fn(),
  userId: "user-one",
  companies: COMPANIES,
  watchlist: [
    { company_id: "stripe", paused: false },
    { company_id: "datadog", paused: false },
  ],
  preferences: {
    role_ids: ["software_engineering"],
    role_tracks: ["brand_management"],
  },
  ...overrides,
});

const select = (name) => screen.getByRole("combobox", { name });
const optionTexts = (name) =>
  within(select(name))
    .getAllByRole("option")
    .map((option) => option.textContent);
const choose = (name, value) =>
  fireEvent.change(select(name), { target: { value } });
const search = () => screen.getByPlaceholderText("Search title, company, or location");

describe("match filter options", () => {
  it("offers every watched company and chosen role with its count, including none", () => {
    render(<MatchesPage {...props()} />);

    expect(optionTexts("Company filter")).toEqual([
      "All companies (3)",
      "Datadog (0)",
      "Figma (1)",
      "Stripe (2)",
    ]);
    expect(optionTexts("Role filter")).toEqual([
      "All roles (3)",
      "Software Engineering (2)",
      "Data Science (1)",
      "Brand Management (0)",
    ]);
    expect(optionTexts("Location filter")).toEqual([
      "All locations (3)",
      "New York, NY (3)",
    ]);
  });

  it("says why a company with no matches has none", async () => {
    const explainMatches = vi.fn(async () => ({
      scope: "company",
      watched: true,
      paused: false,
      recent_openings_enabled: true,
      open_postings: 4,
      matched: 0,
      dismissed: 0,
      blocked: { role: 2, career_level: 1, not_recent: 1 },
      elsewhere: null,
    }));
    render(<MatchesPage {...props({ explainMatches })} />);

    choose("Company filter", "Datadog");

    expect(await screen.findByText("No matches for Datadog")).toBeInTheDocument();
    expect(explainMatches).toHaveBeenCalledWith({ company_id: "datadog" });
    expect(await screen.findByText("2 are for roles you haven’t chosen")).toBeInTheDocument();
    expect(screen.getByText("1 is for a career stage you haven’t chosen")).toBeInTheDocument();
    expect(screen.getByText("1 was posted more than 90 days ago")).toBeInTheDocument();
  });

  it("says where else a chosen role has openings", async () => {
    const explainMatches = vi.fn(async () => ({
      scope: "role",
      recent_openings_enabled: true,
      open_postings: 0,
      matched: 0,
      dismissed: 0,
      blocked: {},
      elsewhere: { postings: 5, companies: ["Figma", "Notion"] },
    }));
    render(<MatchesPage {...props({ explainMatches })} />);

    choose("Role filter", "brand_management");

    expect(await screen.findByText("No matches for Brand Management")).toBeInTheDocument();
    expect(explainMatches).toHaveBeenCalledWith({ role: "brand_management" });
    expect(
      await screen.findByText(
        "No open posting for this role is stored from the companies you watch.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/5 recent openings are at companies you don’t watch, including Figma and Notion/),
    ).toBeInTheDocument();
  });

  it("explains a freshness window with nothing in it", () => {
    render(<MatchesPage {...props()} />);
    choose("Freshness filter", "just");
    expect(screen.getByText("No matches for Just detected")).toBeInTheDocument();
    expect(
      screen.getByText("None of these matches were detected in that window. Choose Any time to see them all."),
    ).toBeInTheDocument();
  });

  it("says so when matches arrived after the page loaded", async () => {
    const explainMatches = vi.fn(async () => ({
      scope: "company",
      watched: true,
      paused: false,
      recent_openings_enabled: true,
      open_postings: 3,
      matched: 2,
      dismissed: 0,
      blocked: { role: 1 },
      elsewhere: null,
    }));
    render(<MatchesPage {...props({ explainMatches })} />);

    choose("Company filter", "Datadog");

    expect(
      await screen.findByText("2 matches from Datadog have arrived since this page loaded. Reload to see them."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/none match/)).not.toBeInTheDocument();
  });

  it("still explains the choice when the reason cannot be loaded", async () => {
    const explainMatches = vi.fn(async () => {
      throw new Error("offline");
    });
    render(<MatchesPage {...props({ explainMatches })} />);

    choose("Company filter", "Datadog");

    expect(await screen.findByText("No matches for Datadog")).toBeInTheDocument();
    expect(
      await screen.findByText("Nothing from this choice meets your preferences yet."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Clear filters" })).toBeInTheDocument();
  });
});

describe("remembered filters", () => {
  it("keeps search and selections for the same user across visits", () => {
    const first = render(<MatchesPage {...props()} />);
    fireEvent.change(search(), { target: { value: "payments" } });
    choose("Company filter", "Stripe");
    first.unmount();

    const second = render(<MatchesPage {...props()} />);
    expect(search()).toHaveValue("payments");
    expect(select("Company filter")).toHaveValue("Stripe");
    expect(screen.getByText("Payments Intern")).toBeInTheDocument();
    expect(screen.queryByText("Billing Intern")).not.toBeInTheDocument();
    second.unmount();

    render(<MatchesPage {...props({ userId: "user-two" })} />);
    expect(search()).toHaveValue("");
    expect(select("Company filter")).toHaveValue("all");
  });

  it("forgets them once they are cleared", () => {
    const first = render(<MatchesPage {...props()} />);
    fireEvent.change(search(), { target: { value: "payments" } });
    choose("Company filter", "Stripe");
    fireEvent.click(screen.getByRole("button", { name: "Clear all filters" }));
    first.unmount();

    render(<MatchesPage {...props()} />);
    expect(search()).toHaveValue("");
    expect(select("Company filter")).toHaveValue("all");
  });

  it("drops a remembered choice that is no longer watched or chosen", () => {
    const first = render(<MatchesPage {...props()} />);
    choose("Company filter", "Datadog");
    choose("Role filter", "brand_management");
    first.unmount();

    render(
      <MatchesPage
        {...props({
          watchlist: [{ company_id: "stripe", paused: false }],
          preferences: { role_ids: ["software_engineering"], role_tracks: [] },
        })}
      />,
    );
    expect(select("Company filter")).toHaveValue("all");
    expect(select("Role filter")).toHaveValue("all");
  });
});

describe("remembered filters while tracks are switched off", () => {
  const OFF = { expanded: false, families: TAXONOMY.families.slice(0, 1) };
  const software = { role_ids: ["software_engineering"], role_tracks: [] };

  it("drops a track the user no longer chooses", () => {
    const first = render(
      <MatchesPage
        {...props({ preferences: { ...software, role_tracks: ["product_marketing"] } })}
      />,
    );
    choose("Role filter", "product_marketing");
    first.unmount();

    render(<MatchesPage {...props({ taxonomy: OFF, preferences: software })} />);

    expect(select("Role filter")).toHaveValue("all");
    expect(screen.getByText("Payments Intern")).toBeInTheDocument();
  });

  it("still offers the track of a posting in the list", () => {
    const listed = match(4, "Stripe", "software_engineering", "Launch Intern", {
      role_tracks: ["product_marketing"],
      role_track_labels: ["Product Marketing"],
    });

    render(
      <MatchesPage
        {...props({ taxonomy: OFF, preferences: software, matches: [...MATCHES, listed] })}
      />,
    );

    expect(optionTexts("Role filter")).toContain("Product Marketing (1)");
  });
});

describe("preference changes", () => {
  it("shows a newly chosen role on Matches without a reload and asks why it is empty", async () => {
    const base = { ...makeHostedFixtures(), taxonomy: TAXONOMY };
    const client = createMockHostedApi({ fixtures: base });
    const explain = vi.spyOn(client, "explainMatches");
    render(<App initialPath="/app/settings" client={client} />);
    await screen.findByRole("heading", { name: "Settings" });
    fireEvent.click(screen.getByRole("button", { name: /^Marketing/ }));
    fireEvent.click(screen.getByText("Brand Management").closest("label"));
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await screen.findByText(/preferences have been saved/);

    fireEvent.click(screen.getAllByRole("link", { name: /Matches/ })[0]);
    await screen.findByRole("heading", { name: "Matches" });
    expect(optionTexts("Role filter")).toContain("Brand Management (0)");

    choose("Role filter", "brand_management");
    await waitFor(() =>
      expect(explain).toHaveBeenCalledWith({ role: "brand_management" }),
    );
  });
});
