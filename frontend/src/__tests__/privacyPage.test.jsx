import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import App from "../App.jsx";
import { createMockHostedApi } from "../hosted/api.js";

const HEADING = { name: "How FindSooner handles your data", level: 1 };

function renderAt(path) {
  return render(<App initialPath={path} client={createMockHostedApi()} />);
}

describe("privacy page", () => {
  it.each(["/", "/signup"])("is linked from %s", async (path) => {
    renderAt(path);

    fireEvent.click(await screen.findByRole("link", { name: /privacy/i }));

    expect(await screen.findByRole("heading", HEADING)).toBeInTheDocument();
  });

  it("names what is stored, who processes it and how to delete it", () => {
    renderAt("/privacy");

    const text = document.body.textContent;
    for (const fact of [
      /email address/i,
      /one-way hash/i,
      /education level/i,
      /Railway/,
      /Cloudflare/,
      /Resend/,
      /Delete account/,
      /backup/i,
    ]) {
      expect(text).toMatch(fact);
    }
  });

  it("says backups can outlast anything deleted from the live database", () => {
    renderAt("/privacy");

    expect(document.body.textContent).toMatch(
      /Backup copies made before something was deleted may still hold it/,
    );
  });

  it("lists what usage records cover, and limits what they leave out", () => {
    renderAt("/privacy");

    const text = document.body.textContent.replace(/\s+/g, " ");
    expect(text).toMatch(/follow, unfollow or pause companies, ask for an employer,/);
    expect(text).toMatch(/This record does not include what you type or search/);
    expect(text).not.toMatch(/We do not record what you type/);
  });

  it("says when it was last updated", () => {
    renderAt("/privacy");

    const date = screen.getByText("December 31, 2026");
    expect(date).toHaveAttribute("dateTime", "2026-12-31");
    expect(date.parentElement.textContent).toBe(
      "Last updated December 31, 2026",
    );
  });

  it("shows a contact address only when one is configured", () => {
    renderAt("/privacy");
    expect(document.querySelector('a[href^="mailto:"]')).toBeNull();
    // Never invite a request the page gives no way to send.
    expect(document.body.textContent).not.toMatch(/contact us/i);
  });

  it("says who to contact about access, correction and deletion", () => {
    vi.stubEnv("VITE_CONTACT_EMAIL", "help@example.com");
    renderAt("/privacy");

    const link = screen.getByRole("link", { name: "help@example.com" });
    expect(link.parentElement.textContent).toMatch(
      /contact us .*access to your personal information.*corrected or deleted/i,
    );
    vi.unstubAllEnvs();
  });

  it("shows the configured contact address", () => {
    vi.stubEnv("VITE_CONTACT_EMAIL", "help@example.com");
    renderAt("/privacy");

    expect(
      screen.getByRole("link", { name: "help@example.com" }),
    ).toHaveAttribute("href", "mailto:help@example.com");
    vi.unstubAllEnvs();
  });
});
