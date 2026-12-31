import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import App from "../App.jsx";
import CompanyCatalog from "../hosted/CompanyCatalog.jsx";
import { createMockHostedApi } from "../hosted/api.js";
import { newAccountFixtures } from "./newAccount.js";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

// The phone-width query, which jsdom does not provide. Returns a way to turn
// the screen.
function screenIs(narrow) {
  const listeners = new Set();
  const list = {
    matches: narrow,
    addEventListener: (_, listener) => listeners.add(listener),
    removeEventListener: (_, listener) => listeners.delete(listener),
  };
  vi.stubGlobal("matchMedia", () => list);
  return (next) => {
    list.matches = next;
    act(() => listeners.forEach((listener) => listener()));
  };
}

async function companiesStep() {
  window.sessionStorage.setItem(
    "findsooner.onboarding.user-demo",
    JSON.stringify({
      step: 3,
      roles: { role_ids: ["software_engineering"], role_tracks: [] },
      companyIds: [],
      preferences: {},
    }),
  );
  const client = createMockHostedApi({ fixtures: newAccountFixtures() });
  const [first] = newAccountFixtures().companies;
  vi.spyOn(client, "getCompanyRecommendations").mockResolvedValue({
    groups: [
      {
        role_id: "software_engineering",
        role_label: "Software Engineering",
        companies: [{ company_id: first.id, company: first.name, open_now: 3 }],
        earlier: [],
      },
    ],
  });
  render(<App initialPath="/onboarding" client={client} />);
  await screen.findByRole("heading", { name: "Suggested for your choices" });
}

const search = () => screen.getByPlaceholderText("Search supported companies");
const suggestions = () => screen.getByRole("heading", { name: "Suggested for your choices" });
const comesBefore = (first, second) =>
  Boolean(first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING);
const type = (text) => fireEvent.change(search(), { target: { value: text } });
const clear = () => fireEvent.click(screen.getByRole("button", { name: "Clear company search" }));

describe("choosing companies on a phone", () => {
  it("puts the search and the company list above the suggestions", async () => {
    screenIs(true);
    await companiesStep();

    expect(comesBefore(search(), suggestions())).toBe(true);
  });

  it("leaves a wider screen as it was", async () => {
    screenIs(false);
    await companiesStep();

    expect(comesBefore(suggestions(), search())).toBe(true);
  });

  it("keeps what was typed and ticked when the screen is turned", async () => {
    const turn = screenIs(true);
    await companiesStep();
    type("Str");
    fireEvent.click(screen.getByRole("button", { name: "Add Stripe" }));

    turn(false);

    expect(comesBefore(suggestions(), search())).toBe(true);
    expect(search()).toHaveValue("Str");
    expect(screen.getByRole("button", { name: "Remove Stripe" })).toBeInTheDocument();
  });

  it("returns the cursor to the search box when the search is cleared", async () => {
    screenIs(true);
    await companiesStep();
    type("Str");

    clear();

    expect(search()).toHaveValue("");
    expect(document.activeElement).toBe(search());
  });

  // A step keeps the last one's scroll position, which on a phone can be far
  // below the search box.
  it.each([
    ["on a phone each step opens at its top", true, 1],
    ["on a wider screen scrolling is left alone", false, 0],
  ])("%s, and adding never scrolls", async (_name, narrow, calls) => {
    screenIs(narrow);
    await companiesStep();
    const scroll = vi.spyOn(window, "scrollTo");

    fireEvent.click(screen.getByRole("button", { name: "Add Stripe" }));
    expect(scroll).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /Continue to alerts/i }));

    expect(scroll).toHaveBeenCalledTimes(calls);
    if (calls) expect(scroll).toHaveBeenCalledWith(0, 0);
    scroll.mockRestore();
  });

  it("adds one company after another from the search box", async () => {
    screenIs(true);
    await companiesStep();
    const [first, second] = newAccountFixtures().companies.filter(
      (company) => company.selectable !== false,
    );

    for (const company of [first, second]) {
      type(company.name);
      fireEvent.click(screen.getByRole("button", { name: `Add ${company.name}` }));
      clear();
    }

    expect(screen.getByRole("status")).toHaveTextContent("2 companies will be watched");
  });
});

describe("the company list while searching", () => {
  const companies = [
    { id: "a", name: "Acme", selectable: true, industry: "soft", industry_label: "Software" },
    { id: "b", name: "Bolt", selectable: true, industry: "bank", industry_label: "Banking" },
  ];
  const catalog = () => {
    render(<CompanyCatalog companies={companies} selectedIds={[]} onToggle={() => {}} />);
    return document.querySelector(".company-catalog");
  };

  it("is marked, so that a phone can fold the unused filters away", () => {
    const section = catalog();
    expect(section).not.toHaveClass("searching");

    type("Ac");

    expect(section).toHaveClass("searching");
  });

  it("is not marked while a filter is set, so the filter stays in sight", () => {
    const section = catalog();
    fireEvent.change(screen.getByLabelText("Employer industry"), { target: { value: "soft" } });

    type("Ac");

    expect(section).not.toHaveClass("searching");
  });
});
