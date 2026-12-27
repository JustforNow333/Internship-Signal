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

  it("shows a contact address only when one is configured", () => {
    renderAt("/privacy");
    expect(document.querySelector('a[href^="mailto:"]')).toBeNull();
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
