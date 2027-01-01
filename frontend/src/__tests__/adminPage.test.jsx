import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import App from "../App.jsx";
import { HostedApiError, createHttpHostedApi, createMockHostedApi } from "../hosted/api.js";
import { overview, userDetail, users } from "./adminFixtures.js";

const answers = (path, params) => {
  if (path === "overview") return overview();
  if (path === "users") return users(params);
  return userDetail();
};

function ownerClient(answer = answers) {
  const client = createMockHostedApi();
  client.admin = vi.fn(async (path, params) => answer(path, params));
  return client;
}

const refused = (status, message) =>
  ownerClient(() => {
    throw new HostedApiError(message, status);
  });

const show = (client) => render(<App initialPath="/admin" client={client} />);
const section = (name) => screen.getByRole("heading", { name }).closest("section");
const tile = (label, within_ = document.body) =>
  within(within_).getByText(label, { selector: ".admin-tile-label" }).closest(".admin-tile");
const asked = (client) => client.admin.mock.calls.map(([path, params]) => ({ path, ...params }));

afterEach(cleanup);

describe("who sees the dashboard", () => {
  it("shows everyone else the ordinary page", async () => {
    show(createMockHostedApi());

    await waitFor(() => expect(screen.queryByText("Loading…")).not.toBeInTheDocument());
    expect(screen.queryByText("Owner dashboard")).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Never apply late again." })).toBeInTheDocument();
  });

  it("says nothing about a dashboard until the server answers", () => {
    const client = createMockHostedApi();
    client.admin = () => new Promise(() => {});
    show(client);

    expect(screen.queryByText(/dashboard/i)).not.toBeInTheDocument();
  });

  it("asks an owner with an old session to sign in again", async () => {
    const client = refused(403, "Sign in again to open the dashboard.");
    const logout = vi.spyOn(client, "logout");
    show(client);

    fireEvent.click(await screen.findByRole("button", { name: "Sign out and sign in again" }));

    await waitFor(() => expect(logout).toHaveBeenCalled());
    expect(await screen.findByRole("heading", { name: /sign in|welcome back/i })).toBeInTheDocument();
  });

  it("offers a retry when the request fails", async () => {
    let failing = true;
    const client = ownerClient((path) => {
      if (failing) throw new HostedApiError("Request failed (500)", 500);
      return answers(path);
    });
    show(client);
    await screen.findByRole("alert");
    failing = false;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));

    expect(await screen.findByRole("heading", { name: "Owner dashboard" })).toBeInTheDocument();
  });
});

describe("overview", () => {
  it("shows counts, comparisons and what was not recorded", async () => {
    show(ownerClient());
    await screen.findByRole("heading", { name: "Owner dashboard" });
    const period = section("In this range");

    expect(tile("New signups", period)).toHaveTextContent("3▲ 2 more than the 7 days before");
    expect(tile("Users who got a match", period)).toHaveTextContent("▼ 2 fewer");
    expect(tile("Matches generated", period)).toHaveTextContent("Same as the 7 days before");
    expect(tile("Job detail views", period)).toHaveTextContent("—Not recorded");
    expect(tile("Alert emails accepted", period)).toHaveTextContent("7");
    expect(screen.getByText(/6 accounts counted/)).toHaveTextContent(
      "Recording since Dec 26, 2026. Activity records are kept 90 days. Part of this range was not recorded.",
    );
  });

  it("says when recording stopped", async () => {
    show(
      ownerClient((path, params) => ({
        ...answers(path, params),
        recording: {
          enabled: false,
          since: "2026-12-26",
          until: "2026-12-29",
          coverage: "none",
          retention_days: 90,
        },
      })),
    );

    expect(await screen.findByText(/6 accounts counted/)).toHaveTextContent(
      "Recording is off. The records held run from Dec 26, 2026 to Dec 29, 2026 and are kept 90 days. This range was not recorded.",
    );
  });

  it("shows funnel percentages against the registered accounts", async () => {
    show(ownerClient());
    await screen.findByRole("heading", { name: "Owner dashboard" });
    const steps = within(section("Signup funnel")).getAllByRole("listitem");

    expect(steps[1]).toHaveTextContent("Verified their email5 · 83%");
    expect(steps[2]).toHaveTextContent("2 · 33%");
  });

  it("omits percentages for very small groups", async () => {
    show(
      ownerClient(() => ({
        ...overview(),
        funnel: [
          { stage: "registered", label: "Registered", count: 4 },
          { stage: "verified", label: "Verified their email", count: 3 },
        ],
      })),
    );
    await screen.findByRole("heading", { name: "Owner dashboard" });

    expect(section("Signup funnel")).not.toHaveTextContent("%");
  });

  it("reads a chart by keyboard and offers a table", async () => {
    show(ownerClient());
    await screen.findByRole("heading", { name: "Owner dashboard" });
    const chart = screen.getByRole("group", { name: /^Active users by day/ });

    fireEvent.keyDown(chart, { key: "ArrowRight" });
    expect(chart.closest("figure")).toHaveTextContent("Dec 25: not recorded");
    fireEvent.keyDown(chart, { key: "ArrowRight" });
    expect(chart.closest("figure")).toHaveTextContent("Dec 26: 2 active");

    fireEvent.click(screen.getByRole("button", { name: "Show as a table" }));
    const table = screen.getByRole("table", { name: "Daily figures" });
    expect(within(table).getAllByRole("row")).toHaveLength(8);
    expect(within(table).getAllByRole("row")[1]).toHaveTextContent("Dec 25, 2026—00——");
  });

  it("uses no inline styles, which the site's policy refuses", async () => {
    const { container } = show(ownerClient());
    await screen.findByRole("heading", { name: "Owner dashboard" });

    expect(container.querySelector("[style]")).toBeNull();
  });
});

describe("range and test accounts", () => {
  it("asks for the chosen range and only then includes test accounts", async () => {
    const client = ownerClient();
    show(client);
    await screen.findByRole("heading", { name: "Owner dashboard" });
    expect(asked(client)).toEqual([{ path: "overview", range: "30d" }]);

    fireEvent.click(screen.getByRole("button", { name: "Today" }));
    fireEvent.click(screen.getByRole("checkbox", { name: /Include test accounts \(2\)/ }));

    await waitFor(() =>
      expect(asked(client).at(-1)).toEqual({ path: "overview", range: "today", include_test: true }),
    );
  });

  it("asks for a custom range once both dates are given", async () => {
    const client = ownerClient();
    show(client);
    await screen.findByRole("heading", { name: "Owner dashboard" });
    fireEvent.click(screen.getByRole("button", { name: "Custom" }));
    fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-12-01" } });
    fireEvent.change(screen.getByLabelText("To"), { target: { value: "2026-12-10" } });
    fireEvent.click(screen.getByRole("button", { name: "Show" }));

    await waitFor(() =>
      expect(asked(client).at(-1)).toEqual({
        path: "overview",
        range: "custom",
        start: "2026-12-01",
        end: "2026-12-10",
      }),
    );
  });
});

describe("users", () => {
  const openUsers = async (client) => {
    show(client);
    await screen.findByRole("heading", { name: "Owner dashboard" });
    fireEvent.click(screen.getByRole("button", { name: "Users" }));
    return screen.findByRole("table", { name: "Accounts by code" });
  };

  it("lists accounts by code, marking test ones and unrecorded figures", async () => {
    const table = await openUsers(ownerClient());
    const rows = within(table).getAllByRole("row");

    expect(rows[1]).toHaveTextContent("FS-7KQ2M");
    expect(rows[1]).toHaveTextContent("3 ▲2");
    expect(rows[2]).toHaveTextContent("FS-9HXR4Test");
    expect(rows[2]).toHaveTextContent("—");
    expect(table.textContent).not.toContain("@");
    expect(screen.getByText(/they are minimums, and a dash means unknown/)).toBeInTheDocument();
  });

  it("sorts, filters and pages on the server", async () => {
    const client = ownerClient();
    await openUsers(client);

    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() => expect(asked(client).at(-1)).toMatchObject({ path: "users", page: 2 }));
    await screen.findByText(/Page 2 of 2/);
    fireEvent.click(screen.getByRole("button", { name: /^Matches/ }));
    await waitFor(() =>
      expect(asked(client).at(-1)).toMatchObject({ sort: "matches", order: "desc", page: 1 }),
    );
    fireEvent.click(await screen.findByRole("button", { name: /^Matches/ }));
    await waitFor(() => expect(asked(client).at(-1)).toMatchObject({ order: "asc" }));
    fireEvent.change(screen.getByLabelText("Verification"), { target: { value: "true" } });
    await waitFor(() => expect(asked(client).at(-1)).toMatchObject({ verified: "true" }));
    fireEvent.change(screen.getByLabelText("Verification"), { target: { value: "" } });
    await waitFor(() => expect(asked(client).at(-1)).not.toHaveProperty("verified"));
  });

  it("does not count returns that were never recorded", async () => {
    const client = ownerClient((path, params) => {
      const answer = answers(path, params);
      return path.startsWith("users/")
        ? { ...answer, returning: { ...answer.returning, returned_days: null, complete: false } }
        : answer;
    });
    const table = await openUsers(client);

    fireEvent.click(within(table).getByRole("button", { name: "FS-7KQ2M" }));

    await screen.findByRole("heading", { name: "Timeline" });
    expect(section("Coming back")).toHaveTextContent("ago; some days since were not recorded.");
  });

  const openAccount = async (change) => {
    const client = ownerClient((path, params) => {
      const answer = answers(path, params);
      return path.startsWith("users/") ? change(answer) : answer;
    });
    const table = await openUsers(client);
    fireEvent.click(within(table).getByRole("button", { name: "FS-7KQ2M" }));
    await screen.findByRole("heading", { name: "Timeline" });
  };

  it("calls an incomplete count a minimum, and a week nobody watched not recorded", async () => {
    await openAccount((answer) => ({
      ...answer,
      returning: {
        ...answer.returning,
        complete: false,
        weeks: [
          { week: 1, active: null, over: true },
          { week: 2, active: null, over: false },
        ],
      },
    }));

    expect(section("Coming back")).toHaveTextContent(
      "active on at least 2 days since signup day; some days were not recorded.",
    );
    const [, first, second] = within(section("Coming back")).getAllByRole("row");
    expect(first).toHaveTextContent("Not recorded");
    expect(second).toHaveTextContent("Not known yet");
  });

  it("claims no number of returns when nothing was seen and not every day was", async () => {
    await openAccount((answer) => ({
      ...answer,
      returning: { ...answer.returning, returned_days: null, complete: false },
    }));

    expect(section("Coming back")).toHaveTextContent(
      "Registered 5 days ago; some days since were not recorded.",
    );
    expect(section("Coming back")).not.toHaveTextContent("active on");
  });

  it("marks funnel steps that may be higher than counted", async () => {
    const client = ownerClient((path, params) => {
      const answer = answers(path, params);
      return path === "overview"
        ? {
            ...answer,
            funnel: answer.funnel.map((stage) =>
              stage.stage === "applied" ? { ...stage, at_least: true } : stage,
            ),
          }
        : answer;
    });
    show(client);
    await screen.findByRole("heading", { name: "Signup funnel" });

    const steps = within(section("Signup funnel")).getAllByRole("listitem");
    expect(steps.at(-1)).toHaveTextContent("at least 2");
    expect(steps.at(-1)).not.toHaveTextContent("%");
    expect(steps[0]).not.toHaveTextContent("at least");
  });

  it("says when recording was switched off for part of the time", async () => {
    const client = ownerClient((path, params) => {
      const answer = answers(path, params);
      return { ...answer, recording: { ...answer.recording, interrupted: true } };
    });
    show(client);

    expect(
      await screen.findByText(/Recording was switched off for part of the time\./),
    ).toBeInTheDocument();
  });

  it("reads naturally for an account that registered today", async () => {
    await openAccount((answer) => ({
      ...answer,
      returning: { ...answer.returning, days_since_registration: 0, returned_days: 0, weeks: [] },
      notifications: { by_status: {}, recent: [] },
    }));

    expect(section("Coming back")).toHaveTextContent("Registered today.");
    expect(section("Coming back")).not.toHaveTextContent("0 days");
    expect(section("Alert emails").textContent.match(/No alert emails/g)).toHaveLength(1);
  });

  it("counts one day in the singular", async () => {
    await openAccount((answer) => ({
      ...answer,
      returning: { ...answer.returning, days_since_registration: 1, returned_days: 1 },
    }));

    expect(section("Coming back")).toHaveTextContent(
      "Registered 1 day ago; active on 1 day since signup day.",
    );
  });

  it("opens one account and comes back", async () => {
    const client = ownerClient();
    const table = await openUsers(client);

    fireEvent.click(within(table).getByRole("button", { name: "FS-7KQ2M" }));

    expect(await screen.findByRole("heading", { name: "Timeline" })).toBeInTheDocument();
    expect(section("Timeline")).toHaveTextContent("Clicked an application link");
    expect(section("Alert emails")).toHaveTextContent("Accepted by provider: 2");
    expect(section("Coming back")).toHaveTextContent("Not known yet");
    expect(asked(client)).toContainEqual({ path: "users/FS-7KQ2M", range: "30d" });
    fireEvent.click(screen.getByRole("button", { name: "← All users" }));
    expect(await screen.findByRole("table", { name: "Accounts by code" })).toBeInTheDocument();
  });
});

describe("the request itself", () => {
  it("is a credentialed GET with the chosen parameters", async () => {
    const fetched = vi.fn(() => Promise.resolve(new Response("{}", { status: 200 })));
    vi.stubGlobal("fetch", fetched);

    await createHttpHostedApi({ baseUrl: "https://api.example" }).admin("users", {
      range: "7d",
      page: 2,
    });

    const [url, options] = fetched.mock.calls[0];
    expect(url).toBe("https://api.example/api/admin/users?range=7d&page=2");
    expect(options.method || "GET").toBe("GET");
    expect(options.credentials).toBe("include");
    vi.unstubAllGlobals();
  });
});
