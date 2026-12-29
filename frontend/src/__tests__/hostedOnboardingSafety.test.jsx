import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import App from "../App.jsx";
import CompanyCatalog from "../hosted/CompanyCatalog.jsx";
import CompanyRecommendations from "../hosted/CompanyRecommendations.jsx";
import WatchlistPage from "../hosted/WatchlistPage.jsx";
import { HostedApiError, createMockHostedApi } from "../hosted/api.js";
import { makeHostedFixtures } from "../hosted/fixtures.js";

const company = (index) => ({
  id: `co-${index}`,
  name: `Company ${String(index).padStart(3, "0")}`,
  aliases: [],
  coverage: "direct",
  selectable: true,
});
const MANY = Array.from({ length: 205 }, (_, index) => company(index));
const ids = (count) => MANY.slice(0, count).map((item) => item.id);

// An account as sign-up leaves it: default preferences, nothing watched.
function newAccount(change = {}) {
  const fixtures = { ...makeHostedFixtures(), watchlist: [], ...change };
  const client = createMockHostedApi({ fixtures });
  vi.spyOn(client, "updatePreferences");
  vi.spyOn(client, "updateWatchlist");
  return client;
}

const draft = (step, companyIds) =>
  window.sessionStorage.setItem(
    "findsooner.onboarding.user-demo",
    JSON.stringify({
      step,
      roles: { role_ids: ["software_engineering"], role_tracks: [] },
      companyIds,
      preferences: {},
    }),
  );

const open = (client) => render(<App initialPath="/onboarding" client={client} />);
const companiesHeading = () =>
  screen.findByRole("heading", { name: /Which companies should we watch/i });
const continueToAlerts = () => screen.getByRole("button", { name: /Continue to alerts/i });

describe("a returning user", () => {
  it("is not walked through setup again, and nothing is saved", async () => {
    const client = newAccount({ watchlist: makeHostedFixtures().watchlist });
    open(client);

    expect(await screen.findByRole("heading", { name: "You’re already set up." })).toBeInTheDocument();
    expect(screen.getByText(/watching 5 companies/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Continue to roles/i })).toBeNull();
    expect(client.updatePreferences).not.toHaveBeenCalled();
    expect(client.updateWatchlist).not.toHaveBeenCalled();
  });

  it("keeps stored choices when setup stopped before anything was watched", async () => {
    const preferences = {
      ...makeHostedFixtures().preferences,
      role_ids: ["data_science"],
      created_at: "2026-12-01T00:00:00Z",
      updated_at: "2026-12-02T00:00:00Z",
    };
    open(newAccount({ preferences }));

    fireEvent.click(await screen.findByRole("button", { name: /Continue to roles/i }));

    expect(await screen.findByRole("checkbox", { name: /Data Science/ })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: /Software Engineering/ })).not.toBeChecked();
  });
});

describe("a restored draft", () => {
  it("drops employers that are gone or unavailable and says so", async () => {
    const fixtures = makeHostedFixtures();
    const [first, second] = fixtures.companies;
    fixtures.companies = [first, { ...second, selectable: false }, ...fixtures.companies.slice(2)];
    draft(3, ["gone", second.id, first.id]);

    open(newAccount({ companies: fixtures.companies }));

    await companiesHeading();
    expect(screen.getByText(/2 employers you had picked are no longer available/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: `Remove ${first.name}` })).toBeInTheDocument();
    expect(continueToAlerts()).toBeEnabled();
  });

  it("returns to the company step rather than activating an empty watchlist", async () => {
    draft(4, ["gone"]);
    const client = newAccount();

    open(client);

    await companiesHeading();
    expect(continueToAlerts()).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Activate my watchlist" })).toBeNull();
    expect(client.updateWatchlist).not.toHaveBeenCalled();
  });

  it("names an employer withdrawn while setup was open, and saves the rest", async () => {
    const fixtures = makeHostedFixtures();
    const [first, second] = fixtures.companies;
    draft(4, [first.id, second.id]);
    const client = newAccount();
    const list = client.listCompanies.bind(client);
    const save = client.updateWatchlist.bind(client);
    let refused = false;
    client.updateWatchlist = vi.fn(async (input) => {
      if (!refused) {
        refused = true;
        client.listCompanies = async () =>
          (await list()).map((item) => (item.id === second.id ? { ...item, selectable: false } : item));
        throw new HostedApiError("Watchlist contains an unsupported company.", 400);
      }
      return save(input);
    });
    open(client);

    fireEvent.click(await screen.findByRole("button", { name: "Activate my watchlist" }));

    await companiesHeading();
    expect(screen.getByText(/1 employer you had picked is no longer available/i)).toBeInTheDocument();
    fireEvent.click(continueToAlerts());
    fireEvent.click(await screen.findByRole("button", { name: "Activate my watchlist" }));
    await screen.findByRole("heading", { name: "Your watchlist is active." });
    expect(client.updateWatchlist).toHaveBeenLastCalledWith({
      companies: [{ company_id: first.id, paused: false }],
    });
  });

  it("keeps the choices when saving fails, so it can be tried again", async () => {
    const [first] = makeHostedFixtures().companies;
    draft(4, [first.id]);
    const client = newAccount();
    client.updateWatchlist = vi.fn().mockRejectedValue(new HostedApiError("The service is busy.", 503));
    const view = open(client);

    fireEvent.click(await screen.findByRole("button", { name: "Activate my watchlist" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("The service is busy.");
    view.unmount();
    open(newAccount());

    expect(await screen.findByRole("button", { name: "Activate my watchlist" })).toBeInTheDocument();
  });

  it("over the limit cannot continue until it is trimmed", async () => {
    draft(3, ids(201));

    open(newAccount({ companies: MANY }));

    await companiesHeading();
    expect(continueToAlerts()).toBeDisabled();
    expect(screen.getByText(/remove 1 to continue/i)).toBeInTheDocument();
  });
});

describe("the 200-company limit", () => {
  const addButton = (index) => screen.getByRole("button", { name: `Add ${company(index).name}` });

  it("stops single additions in the catalog and says why", () => {
    render(<CompanyCatalog companies={MANY} selectedIds={ids(200)} onToggle={vi.fn()} onSelectMany={vi.fn()} />);

    expect(addButton(200)).toBeDisabled();
    expect(screen.getByText(/your watchlist is full \(200 companies\)/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: `Remove ${company(0).name}` })).toBeEnabled();
  });

  it("does not offer a suggested group that would not fit", async () => {
    const group = {
      role_id: "software_engineering",
      role_label: "Software Engineering",
      companies: [199, 200, 201].map((index) => ({
        company_id: `co-${index}`,
        company: company(index).name,
        open_now: 2,
        new_last_30_days: 1,
      })),
      earlier: [],
    };
    const onSelectMany = vi.fn();
    render(
      <CompanyRecommendations
        load={async () => ({ groups: [group] })}
        requestKey="k"
        selectedIds={[]}
        room={1}
        onToggle={vi.fn()}
        onSelectMany={onSelectMany}
      />,
    );

    await screen.findByRole("heading", { name: "Suggested for your choices" });
    expect(screen.queryByRole("button", { name: /^Select all/ })).toBeNull();
    expect(screen.getByText(/room for 1 more company/i)).toBeInTheDocument();
  });

  it("disables unticked suggestions once the watchlist is full", async () => {
    const group = {
      role_id: "software_engineering",
      role_label: "Software Engineering",
      companies: [200, 201].map((index) => ({
        company_id: `co-${index}`,
        company: company(index).name,
        open_now: 1,
        new_last_30_days: 0,
      })),
      earlier: [],
    };
    render(
      <CompanyRecommendations
        load={async () => ({ groups: [group] })}
        requestKey="k"
        selectedIds={["co-200"]}
        room={0}
        onToggle={vi.fn()}
        onSelectMany={vi.fn()}
      />,
    );

    expect(await screen.findByRole("checkbox", { name: /Company 201/ })).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: /Company 200/ })).toBeEnabled();
  });

  it("stops a 201st company on the watchlist page without calling the server", () => {
    const saveWatchlist = vi.fn();
    render(
      <WatchlistPage
        companies={MANY}
        watchlist={ids(200).map((id) => ({ company_id: id, paused: false }))}
        saveWatchlist={saveWatchlist}
        requestCompany={vi.fn()}
      />,
    );

    const adds = screen.getAllByRole("button", { name: "+ Add to watchlist" });
    expect(adds).toHaveLength(5);
    adds.forEach((button) => expect(button).toBeDisabled());
    expect(screen.getByText(/your watchlist is full \(200 companies\)/i)).toBeInTheDocument();
    fireEvent.click(adds[0]);
    expect(saveWatchlist).not.toHaveBeenCalled();
  });
});
