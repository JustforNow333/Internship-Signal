// A shared browser must keep nothing of one account for the next.

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import App from "../App.jsx";
import { createMockHostedApi } from "../hosted/api.js";

const FILTER_PREFIX = "findsooner.match-filters.";

const storedFilterKeys = () =>
  Object.keys(window.sessionStorage).filter((key) =>
    key.startsWith(FILTER_PREFIX),
  );

const signInHeading = () =>
  screen.findByRole("heading", { name: "Sign in to FindSooner" });

async function openMatchesAndSearch(client) {
  render(<App initialPath="/app/matches" client={client} />);
  fireEvent.change(await screen.findByRole("searchbox"), {
    target: { value: "my private search" },
  });
  await waitFor(() => expect(storedFilterKeys()).toHaveLength(1));
}

function visit(url) {
  window.history.pushState({}, "", url);
}

afterEach(() => {
  visit("/");
  window.localStorage.clear();
});

describe("account data on a shared browser", () => {
  it("forgets the stored match filters on sign out", async () => {
    await openMatchesAndSearch(createMockHostedApi());

    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));

    await signInHeading();
    expect(storedFilterKeys()).toEqual([]);
  });

  it("forgets the stored match filters when the session has ended", async () => {
    await openMatchesAndSearch(createMockHostedApi());

    act(() => {
      window.dispatchEvent(new CustomEvent("hosted-api-unauthorized"));
    });

    await signInHeading();
    expect(storedFilterKeys()).toEqual([]);
  });

  it.each(["sign out", "an ended session"])(
    "forgets a half-finished setup on %s",
    async (how) => {
      await openMatchesAndSearch(createMockHostedApi());
      window.sessionStorage.setItem(
        "findsooner.onboarding.some-account",
        JSON.stringify({ step: 2 }),
      );

      act(() => {
        if (how === "sign out")
          fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
        else window.dispatchEvent(new CustomEvent("hosted-api-unauthorized"));
      });

      await signInHeading();
      expect(
        Object.keys(window.sessionStorage).filter((key) =>
          key.startsWith("findsooner.onboarding."),
        ),
      ).toEqual([]);
    },
  );

  it("drops account data that arrives after sign out", async () => {
    const client = createMockHostedApi();
    const matches = await client.getMatches();
    let deliver;
    client.getMatches = vi.fn(
      () =>
        new Promise((resolve) => {
          deliver = resolve;
        }),
    );
    const getMe = vi.spyOn(client, "getMe");
    visit("/app/dashboard");
    render(<App client={client} />);
    await waitFor(() => expect(client.getMatches).toHaveBeenCalled());

    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    await signInHeading();
    await act(async () => deliver(matches));
    act(() => {
      visit("/app/dashboard");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });

    // The late answer was not kept: the dashboard asks again.
    await waitFor(() => expect(getMe).toHaveBeenCalledTimes(2));
  });

  it("reloads the account after it changes in another tab", async () => {
    const client = createMockHostedApi();
    render(<App initialPath="/app/dashboard" client={client} />);
    await screen.findByRole("button", {
      name: "Account settings for alex@example.com",
    });
    const me = await client.getMe();
    client.getMe = () =>
      Promise.resolve({ ...me, id: "user-other", email: "sam@example.com" });

    act(() => {
      window.dispatchEvent(
        new StorageEvent("storage", { key: "findsooner.account-changed" }),
      );
    });

    expect(
      await screen.findByRole("button", {
        name: "Account settings for sam@example.com",
      }),
    ).toBeInTheDocument();
  });

  it("tells other tabs when this one signs out", async () => {
    const client = createMockHostedApi();
    render(<App initialPath="/app/dashboard" client={client} />);
    await screen.findByRole("heading", { name: /^Good (morning|afternoon|evening)\.$/ });
    expect(window.localStorage.getItem("findsooner.account-changed")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));

    await signInHeading();
    const note = window.localStorage.getItem("findsooner.account-changed");
    expect(note).toMatch(/^\d+$/);
    expect(window.localStorage).toHaveLength(1);
  });
});

describe("one-time links", () => {
  it("removes a reset token from the address bar and still uses it", async () => {
    const client = createMockHostedApi();
    const resetPassword = vi.spyOn(client, "resetPassword");
    visit("/reset-password?token=one-time-reset");
    render(<App client={client} />);

    expect(window.location.search).toBe("");
    fireEvent.change(screen.getByLabelText(/^New password/), {
      target: { value: "a new password" },
    });
    fireEvent.change(screen.getByLabelText("Confirm new password"), {
      target: { value: "a new password" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Update password" }));

    await screen.findByRole("heading", { name: "Password updated" });
    expect(resetPassword).toHaveBeenCalledWith({
      token: "one-time-reset",
      password: "a new password",
    });
  });

  it("removes a verification token and submits it once", async () => {
    const client = createMockHostedApi();
    const verifyEmail = vi.spyOn(client, "verifyEmail");
    visit("/verify-email?token=one-time-verify");
    render(<App client={client} />);

    expect(window.location.search).toBe("");
    await waitFor(() =>
      expect(verifyEmail).toHaveBeenCalledWith({ token: "one-time-verify" }),
    );
    expect(verifyEmail).toHaveBeenCalledOnce();
  });

  it("does not reuse a link token after leaving the page", async () => {
    const client = createMockHostedApi();
    visit("/reset-password?token=one-time-reset");
    render(<App client={client} />);
    fireEvent.click(screen.getByRole("link", { name: "FindSooner home" }));
    await screen.findByRole("heading", { name: "Never apply late again." });
    const resetPassword = vi.spyOn(client, "resetPassword");

    act(() => {
      visit("/reset-password");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    fireEvent.click(screen.getByRole("button", { name: "Update password" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "missing its token",
    );
    expect(resetPassword).not.toHaveBeenCalled();
  });
});
