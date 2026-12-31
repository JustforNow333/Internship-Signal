import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import App from "../App.jsx";
import AppShell from "../hosted/AppShell.jsx";
import { SigninPage, SignupPage } from "../hosted/AuthPages.jsx";
import { FeedbackDialog } from "../hosted/Feedback.jsx";
import LandingPage from "../hosted/LandingPage.jsx";
import { createMockHostedApi } from "../hosted/api.js";
import { newAccountFixtures } from "./newAccount.js";

const SUPPORT = "support@findsooner.com";

const clipboard = (writeText) =>
  Object.defineProperty(window.navigator, "clipboard", {
    configurable: true,
    value: writeText && { writeText },
  });

beforeEach(() => vi.stubEnv("VITE_CONTACT_EMAIL", SUPPORT));
afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
  delete window.navigator.clipboard;
});

const nothing = () => {};
const shell = () => (
  <AppShell path="/app/dashboard" navigate={nothing} email="a@example.com" onLogout={nothing}>
    <p>page</p>
  </AppShell>
);
const PAGES = [
  ["the landing page", () => <LandingPage navigate={nothing} />],
  ["sign up", () => <SignupPage navigate={nothing} client={createMockHostedApi()} />],
  ["sign in", () => <SigninPage navigate={nothing} client={createMockHostedApi()} />],
  ["the signed-in pages", shell],
];

const footer = () => screen.getByText("Need help or have feedback?").closest(".support-footer");
const copyButton = (within_) => within(within_).getByRole("button", { name: "Copy email address" });

describe("the support footer", () => {
  it.each(PAGES)("shows the address on %s", (_name, page) => {
    render(page());

    const link = within(footer()).getByRole("link", { name: SUPPORT });
    expect(link).toHaveAttribute("href", `mailto:${SUPPORT}`);
    expect(copyButton(footer())).toBeInTheDocument();
  });

  it("is shown during setup", async () => {
    render(
      <App
        initialPath="/onboarding"
        client={createMockHostedApi({ fixtures: newAccountFixtures() })}
      />,
    );
    await screen.findByRole("button", { name: /Continue to roles/i });

    expect(within(footer()).getByRole("link", { name: SUPPORT })).toBeInTheDocument();
  });

  it("is shown when setup cannot load", async () => {
    const client = createMockHostedApi({ fixtures: newAccountFixtures() });
    vi.spyOn(client, "listCompanies").mockRejectedValue(new Error("offline"));
    render(<App initialPath="/onboarding" client={client} />);
    await screen.findByRole("heading", { name: "We couldn’t load this page" });

    expect(within(footer()).getByRole("link", { name: SUPPORT })).toBeInTheDocument();
  });

  it("is left out when no address is configured", () => {
    vi.stubEnv("VITE_CONTACT_EMAIL", "");
    render(shell());

    expect(screen.queryByText("Need help or have feedback?")).toBeNull();
  });

  it("copies the address and says so", async () => {
    const writeText = vi.fn().mockResolvedValue();
    clipboard(writeText);
    render(shell());

    fireEvent.click(copyButton(footer()));

    expect(await screen.findByText("Email address copied.")).toBeInTheDocument();
    expect(writeText).toHaveBeenCalledWith(SUPPORT);
  });

  it.each([
    ["the browser refuses", () => clipboard(vi.fn().mockRejectedValue(new Error("denied")))],
    ["there is no clipboard", () => clipboard(undefined)],
  ])("says what to do when %s", async (_name, arrange) => {
    arrange();
    render(shell());

    fireEvent.click(copyButton(footer()));

    expect(
      await screen.findByText("Couldn’t copy. Select the address and copy it."),
    ).toBeInTheDocument();
  });

  it("announces the result to screen readers", () => {
    render(shell());

    expect(footer().querySelector("[aria-live='polite']")).not.toBeNull();
  });
});

describe("the feedback dialog", () => {
  it("shows the address before any email app is opened", () => {
    const openMail = vi.fn();
    render(<FeedbackDialog contact={SUPPORT} onClose={nothing} openMail={openMail} />);

    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByRole("link", { name: SUPPORT })).toBeInTheDocument();
    expect(copyButton(dialog)).toBeInTheDocument();
    expect(openMail).not.toHaveBeenCalled();
  });

  it("copies the address without asking for a category first", async () => {
    const writeText = vi.fn().mockResolvedValue();
    clipboard(writeText);
    render(<FeedbackDialog contact={SUPPORT} onClose={nothing} openMail={nothing} />);

    fireEvent.click(copyButton(screen.getByRole("dialog")));

    expect(await screen.findByText("Email address copied.")).toBeInTheDocument();
    expect(writeText).toHaveBeenCalledWith(SUPPORT);
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
