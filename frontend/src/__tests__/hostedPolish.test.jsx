import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import App from "../App.jsx";
import { createMockHostedApi } from "../hosted/api.js";
import { newAccountFixtures } from "./newAccount.js";

function renderApp(path, client = createMockHostedApi()) {
  return { client, ...render(<App initialPath={path} client={client} />) };
}

const signedInAs = (id) => {
  const client = createMockHostedApi({ fixtures: newAccountFixtures() });
  const load = client.getMe.bind(client);
  client.getMe = async () => ({ ...(await load()), id });
  return client;
};

const companiesStep = () =>
  screen.findByRole("heading", { name: /Which companies should we watch/i });

async function chooseUpToACompany() {
  fireEvent.click(await screen.findByRole("button", { name: /Continue to roles/i }));
  fireEvent.click((await screen.findByText("Software Engineering")).closest("label"));
  fireEvent.click(screen.getByRole("button", { name: /Continue to companies/i }));
  await companiesStep();
  fireEvent.click(screen.getByRole("button", { name: "Add Stripe" }));
}

afterEach(() => vi.useRealTimers());

describe("what a new visitor is told", () => {
  it("says the product is for internships and new-grad roles, and where it is strongest", () => {
    renderApp("/");

    expect(screen.getByText(/new internship and new-grad openings and emails you/)).toBeInTheDocument();
    expect(screen.getByText(/Most openings we find are in software and technology/)).toBeInTheDocument();
  });
});

describe("the dashboard greeting", () => {
  it.each([
    [8, "Good morning."],
    [14, "Good afternoon."],
    [21, "Good evening."],
  ])("follows the reader's clock at %i:00", async (hour, greeting) => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 11, 26, hour, 0));
    renderApp("/app/dashboard");

    expect(await screen.findByRole("heading", { name: greeting })).toBeInTheDocument();
  });
});

describe("a half-finished setup", () => {
  it("is where it was left after the page is loaded again", async () => {
    const first = renderApp("/onboarding", signedInAs("user-a"));
    await chooseUpToACompany();
    first.unmount();

    renderApp("/onboarding", signedInAs("user-a"));

    await companiesStep();
    expect(screen.getByRole("button", { name: "Remove Stripe" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Back/ }));
    expect(screen.getByRole("checkbox", { name: /Software Engineering/ })).toBeChecked();
  });

  it("is not shown to another account", async () => {
    const first = renderApp("/onboarding", signedInAs("user-a"));
    await chooseUpToACompany();
    first.unmount();

    renderApp("/onboarding", signedInAs("user-b"));

    expect(await screen.findByRole("button", { name: /Continue to roles/i })).toBeInTheDocument();
  });

  it("is forgotten once the watchlist is active", async () => {
    const first = renderApp("/onboarding", signedInAs("user-a"));
    await chooseUpToACompany();
    fireEvent.click(screen.getByRole("button", { name: /Continue to alerts/i }));
    fireEvent.click(await screen.findByRole("button", { name: "Activate my watchlist" }));
    await screen.findByRole("heading", { name: "Your watchlist is active." });
    first.unmount();

    renderApp("/onboarding", signedInAs("user-a"));

    expect(await screen.findByRole("button", { name: /Continue to roles/i })).toBeInTheDocument();
  });

  it("drops a company that is no longer offered and ignores an unreadable draft", async () => {
    window.sessionStorage.setItem(
      "findsooner.onboarding.user-a",
      JSON.stringify({ step: 3, roles: { role_ids: ["software_engineering"], role_tracks: [] }, companyIds: ["gone"], preferences: {} }),
    );
    const first = renderApp("/onboarding", signedInAs("user-a"));
    await companiesStep();
    expect(screen.getByRole("button", { name: /Continue to alerts/i })).toBeDisabled();
    first.unmount();

    window.sessionStorage.setItem("findsooner.onboarding.user-a", "not json");
    renderApp("/onboarding", signedInAs("user-a"));

    expect(await screen.findByRole("button", { name: /Continue to roles/i })).toBeInTheDocument();
  });
});
