import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import App from "../App.jsx";
import { clearActivity } from "../hosted/activity.js";
import { createHttpHostedApi, createMockHostedApi } from "../hosted/api.js";
import { makeHostedFixtures } from "../hosted/fixtures.js";
import PrivacyPage from "../hosted/PrivacyPage.jsx";
import { newAccountFixtures } from "./newAccount.js";

const tracked = (fixtures = makeHostedFixtures()) => {
  fixtures.me = { ...fixtures.me, activity_tracking: true };
  return createMockHostedApi({ fixtures });
};

const reports = (spy, type) => spy.mock.calls.map(([event]) => event).filter((e) => e.type === type);

async function open(path, client = tracked()) {
  const sent = vi.spyOn(client, "recordActivity");
  render(<App initialPath={path} client={client} />);
  return sent;
}

const matches = async () =>
  (await screen.findAllByRole("link", { name: /Apply now/ }))[0];

const visibility = (state) =>
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state });

afterEach(() => {
  cleanup();
  clearActivity();
  visibility("visible");
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("usage reporting", () => {
  it("sends nothing unless the account says recording is on", async () => {
    const sent = await open("/app/matches", createMockHostedApi());
    fireEvent.click(await matches());
    fireEvent.click(screen.getAllByRole("button", { name: "View details" })[0]);

    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(sent).not.toHaveBeenCalled();
  });

  it("reports one visit per half hour, and only while the page is looked at", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2027-01-02T10:00:00Z"));
    const sent = await open("/app/dashboard");
    await waitFor(() => expect(reports(sent, "visit")).toHaveLength(1));

    fireEvent(document, new Event("visibilitychange"));
    expect(reports(sent, "visit")).toHaveLength(1);

    vi.setSystemTime(new Date("2027-01-02T10:31:00Z"));
    visibility("hidden");
    fireEvent(document, new Event("visibilitychange"));
    expect(reports(sent, "visit")).toHaveLength(1);

    visibility("visible");
    fireEvent(document, new Event("visibilitychange"));
    expect(reports(sent, "visit")).toHaveLength(2);
  });

  it("reports a job being opened, once per opening", async () => {
    const sent = await open("/app/matches");
    fireEvent.click((await screen.findAllByRole("button", { name: "View details" }))[0]);
    await screen.findByRole("dialog");

    const seen = reports(sent, "job_viewed");
    expect(seen).toHaveLength(1);
    expect(seen[0].match_id).toBeTruthy();
    expect(Object.keys(seen[0]).sort()).toEqual(["match_id", "type"]);
  });

  it("reports application links on the card and in the drawer, without holding them up", async () => {
    const sent = await open("/app/matches");
    const link = await matches();
    const notPrevented = fireEvent.click(link);
    fireEvent(link, new MouseEvent("auxclick", { bubbles: true, button: 1 }));
    fireEvent(link, new MouseEvent("auxclick", { bubbles: true, button: 2 }));

    expect(notPrevented).toBe(true);
    expect(reports(sent, "apply_clicked").map((e) => e.surface)).toEqual(["card", "card"]);

    fireEvent.click(screen.getAllByRole("button", { name: "View details" })[0]);
    const drawer = await screen.findByRole("dialog");
    fireEvent.click(drawer.querySelector(".drawer-apply"));
    fireEvent.click(drawer.querySelector(".source-section a"));
    fireEvent.click(drawer.querySelector(".drawer-sticky-action a"));

    expect(reports(sent, "apply_clicked").map((e) => e.surface).slice(2)).toEqual([
      "drawer",
      "drawer_source",
      "drawer_sticky",
    ]);
  });

  it("reports that setup was started", async () => {
    const sent = await open("/onboarding", tracked(newAccountFixtures()));
    await screen.findByRole("button", { name: /Continue to roles/i });

    expect(reports(sent, "onboarding_started")).toHaveLength(1);
    expect(reports(sent, "visit")).toHaveLength(1);
  });

  it("does not report setup for an account that already has one", async () => {
    const sent = await open("/onboarding");
    await screen.findByText(/already/i);

    expect(reports(sent, "onboarding_started")).toHaveLength(0);
  });

  it("carries on when reporting fails", async () => {
    const client = tracked();
    client.recordActivity = vi.fn(() => Promise.reject(new Error("offline")));
    render(<App initialPath="/app/matches" client={client} />);

    fireEvent.click(await matches());
    fireEvent.click(screen.getAllByRole("button", { name: "View details" })[0]);

    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("sends a report that survives leaving the page and never signs anyone out", async () => {
    const fetched = vi.fn(() => Promise.resolve(new Response(null, { status: 401 })));
    vi.stubGlobal("fetch", fetched);
    const signedOut = vi.fn();
    window.addEventListener("hosted-api-unauthorized", signedOut);

    await createHttpHostedApi({ baseUrl: "https://api.example/" }).recordActivity({
      type: "visit",
    });

    const [url, options] = fetched.mock.calls[0];
    expect(url).toBe("https://api.example/api/activity");
    expect(options).toMatchObject({ method: "POST", credentials: "include", keepalive: true });
    expect(options.headers["X-FindSooner-CSRF"]).toBe("1");
    expect(signedOut).not.toHaveBeenCalled();
    window.removeEventListener("hosted-api-unauthorized", signedOut);
  });

  it("is disclosed on the privacy page", () => {
    render(<PrivacyPage navigate={() => {}} />);

    expect(screen.getByRole("heading", { name: "How we measure use" })).toBeInTheDocument();
    expect(screen.getByText(/deleted after 90 days/)).toBeInTheDocument();
    expect(screen.getByText(/It is not anonymous/)).toBeInTheDocument();
  });
});
