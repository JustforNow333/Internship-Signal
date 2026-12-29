import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import App from "../App.jsx";
import { createMockHostedApi } from "../hosted/api.js";
import { makeHostedFixtures } from "../hosted/fixtures.js";
import { newAccountFixtures } from "./newAccount.js";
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
      tracks: [track("software_engineering", "Software Engineering", true)],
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

function fixtures(overrides = {}) {
  return { ...makeHostedFixtures(), taxonomy: TAXONOMY, ...overrides };
}

function renderApp(path, options = {}) {
  const client = createMockHostedApi(
    path === "/onboarding"
      ? { ...options, fixtures: newAccountFixtures(options.fixtures && { ...options.fixtures, watchlist: [] }) }
      : options,
  );
  const update = vi.spyOn(client, "updatePreferences");
  render(<App initialPath={path} client={client} />);
  return { client, update };
}

async function openRolesStep(options) {
  const rendered = renderApp("/onboarding", options);
  fireEvent.click(
    await screen.findByRole("button", { name: /Continue to roles/i }),
  );
  return rendered;
}

describe("expanded role taxonomy", () => {
  it("groups roles into collapsible families and stores each kind apart", async () => {
    await openRolesStep({ fixtures: fixtures() });
    const next = screen.getByRole("button", { name: /Continue to companies/i });
    expect(next).toBeDisabled();
    // Only the first family is open; the rest stay one line each.
    expect(screen.queryByText("Product Marketing")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /^Marketing/ }));
    fireEvent.click(screen.getByText("Product Marketing").closest("label"));

    expect(screen.getByText("1 role selected")).toBeInTheDocument();
    expect(next).toBeEnabled();
    expect(
      screen.getByRole("button", { name: "Remove Product Marketing" }),
    ).toBeInTheDocument();
  });

  it("sends role_tracks from onboarding only when the taxonomy is offered", async () => {
    const { update } = await openRolesStep({ fixtures: fixtures() });
    fireEvent.click(
      screen.getByRole("button", { name: "Select all Marketing" }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: /Continue to companies/i }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Add Stripe" }),
    );
    fireEvent.click(screen.getByRole("button", { name: /Continue to alerts/i }));
    fireEvent.click(
      screen.getByRole("button", { name: /Activate my watchlist/i }),
    );

    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
    expect(update.mock.calls[0][0]).toMatchObject({
      role_ids: [],
      role_tracks: ["product_marketing", "brand_management"],
    });
  });

  it("keeps the flat list and the old request while it is not offered", async () => {
    const { update } = await openRolesStep();
    expect(screen.queryByText("Find a role")).not.toBeInTheDocument();
    fireEvent.click(
      screen.getByText("Software Engineering").closest("label"),
    );
    fireEvent.click(
      screen.getByRole("button", { name: /Continue to companies/i }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Add Stripe" }),
    );
    fireEvent.click(screen.getByRole("button", { name: /Continue to alerts/i }));
    fireEvent.click(
      screen.getByRole("button", { name: /Activate my watchlist/i }),
    );

    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
    expect(update.mock.calls[0][0]).not.toHaveProperty("role_tracks");
  });

  it("searches across families", async () => {
    await openRolesStep({ fixtures: fixtures() });
    fireEvent.change(screen.getByRole("searchbox"), {
      target: { value: "brand" },
    });
    expect(screen.getByText("Brand Management")).toBeInTheDocument();
    expect(screen.queryByText("Product Marketing")).not.toBeInTheDocument();

    fireEvent.change(screen.getByRole("searchbox"), {
      target: { value: "astrology" },
    });
    expect(screen.getByText("No role matches that.")).toBeInTheDocument();
  });

  it("keeps existing categories when a track is added in settings", async () => {
    const base = fixtures();
    const { update } = renderApp("/app/settings", { fixtures: base });
    await screen.findByRole("heading", { name: "Settings" });
    const stored = base.preferences.role_ids;
    fireEvent.click(screen.getByRole("button", { name: /^Marketing/ }));
    fireEvent.click(screen.getByText("Brand Management").closest("label"));
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
    expect(update.mock.calls[0][0].role_ids).toEqual(stored);
    expect(update.mock.calls[0][0].role_tracks).toEqual(["brand_management"]);
  });

  it("names the matched track and filters matches by it", async () => {
    const base = fixtures();
    const [first] = base.matches;
    base.matches = [
      ...base.matches,
      {
        ...first,
        id: "marketing-match",
        title: "Product Marketing Intern",
        role_id: "expanded",
        role: "Product Marketing",
        role_tracks: ["product_marketing"],
        role_track_labels: ["Product Marketing"],
      },
    ];
    renderApp("/app/matches", { fixtures: base });
    const filter = await screen.findByRole("combobox", { name: "Role filter" });
    const options = within(filter)
      .getAllByRole("option")
      .map((option) => option.textContent);
    expect(options).toContain("Product Marketing (1)");
    // A role neither chosen nor matched is not offered.
    expect(options.join()).not.toContain("Brand Management");

    fireEvent.change(filter, { target: { value: "product_marketing" } });

    expect(screen.getByText("Product Marketing Intern")).toBeInTheDocument();
    expect(screen.queryByText(first.title)).not.toBeInTheDocument();
  });

  it("lists stored tracks for removal once the taxonomy is withdrawn", async () => {
    const base = makeHostedFixtures();
    base.preferences = {
      ...base.preferences,
      role_ids: [],
      role_tracks: ["product_marketing", "brand_management"],
      role_track_labels: ["Product Marketing", "Brand Management"],
    };
    const { update } = renderApp("/app/settings", { fixtures: base });
    await screen.findByRole("heading", { name: "Settings" });
    const save = screen.getByRole("button", { name: "Save changes" });
    expect(save).toBeEnabled();

    fireEvent.click(
      screen.getByRole("button", { name: "Remove Product Marketing" }),
    );
    fireEvent.click(save);

    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
    expect(update.mock.calls[0][0].role_tracks).toEqual(["brand_management"]);
  });

  it("keeps a chosen role of a family no longer offered removable", async () => {
    const base = fixtures({
      taxonomy: { ...TAXONOMY, families: [TAXONOMY.families[0]] },
    });
    base.preferences = {
      ...base.preferences,
      role_ids: ["software_engineering"],
      role_tracks: ["product_marketing"],
      role_track_labels: ["Product Marketing"],
    };
    const { update } = renderApp("/app/settings", { fixtures: base });
    await screen.findByRole("heading", { name: "Settings" });

    fireEvent.click(
      screen.getByRole("button", { name: "Remove Product Marketing" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
    expect(update.mock.calls[0][0].role_tracks).toEqual([]);
  });

  it("keeps the names of withdrawn roles right after another choice changes", async () => {
    const engineering = {
      id: "engineering",
      label: "Engineering",
      tracks: [track("mechanical_engineering", "Mechanical Engineering")],
    };
    const base = fixtures({
      taxonomy: { ...TAXONOMY, families: [TAXONOMY.families[0], engineering] },
    });
    base.preferences = {
      ...base.preferences,
      role_ids: ["software_engineering"],
      role_tracks: ["mechanical_engineering", "product_marketing"],
      role_track_labels: ["Mechanical Engineering", "Product Marketing"],
    };
    renderApp("/app/settings", { fixtures: base });
    await screen.findByRole("heading", { name: "Settings" });

    fireEvent.click(
      screen.getByRole("button", { name: "Remove Mechanical Engineering" }),
    );

    expect(
      screen.getByRole("button", { name: "Remove Product Marketing" }),
    ).toBeInTheDocument();
  });

  it("uses the backend's names for a matched track", () => {
    const match = normalizeMatch({
      id: "1",
      company: "Example",
      title: "Investment Banking Summer Analyst",
      role_id: "expanded",
      role_label: "Investment Banking",
      role_tracks: ["investment_banking"],
      role_track_labels: ["Investment Banking"],
      match_reasons: [{ code: "role_selected", value: "investment_banking" }],
    });

    expect(match.role).toBe("Investment Banking");
    expect(match.why).toEqual([
      "Investment Banking is in your role preferences",
    ]);
  });
});
