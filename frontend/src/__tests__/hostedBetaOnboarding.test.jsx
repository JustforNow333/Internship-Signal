import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import App from "../App.jsx";
import { createMockHostedApi } from "../hosted/api.js";
import { makeHostedFixtures } from "../hosted/fixtures.js";

const track = (id, label, legacy = false) => ({
  id,
  label,
  legacy,
  description: `${label} roles`,
});

const taxonomy = (trackEmails) => ({
  expanded: true,
  track_emails: trackEmails,
  families: [
    {
      id: "technology",
      label: "Technology",
      tracks: [track("software_engineering", "Software Engineering", true)],
    },
    {
      id: "marketing",
      label: "Marketing",
      tracks: [track("product_marketing", "Product Marketing")],
    },
  ],
});

async function finishSetup({ roles, trackEmails = false }) {
  const client = createMockHostedApi({
    fixtures: { ...makeHostedFixtures(), taxonomy: taxonomy(trackEmails) },
  });
  render(<App initialPath="/onboarding" client={client} />);
  fireEvent.click(
    await screen.findByRole("button", { name: /Continue to roles/i }),
  );
  for (const family of roles) {
    fireEvent.click(
      screen.getByRole("button", { name: `Select all ${family}` }),
    );
  }
  fireEvent.click(
    screen.getByRole("button", { name: /Continue to companies/i }),
  );
  fireEvent.click(await screen.findByRole("button", { name: "Add Stripe" }));
  fireEvent.click(screen.getByRole("button", { name: /Continue to alerts/i }));
  fireEvent.click(
    screen.getByRole("button", { name: /Activate my watchlist/i }),
  );
  await screen.findByRole("heading", { name: /Your watchlist is active/ });
  return document.querySelector(".confirmation-card").textContent;
}

describe("finishing setup with Beta roles", () => {
  it("promises no email when only Beta roles are chosen", async () => {
    const text = await finishSetup({ roles: ["Marketing"] });

    expect(text).toMatch(/Beta roles do not send email alerts/);
    expect(text).not.toMatch(/get notified/);
    expect(text).not.toMatch(/catch-up summary/);
  });

  it("says which matches stay in the app when the choice is mixed", async () => {
    const text = await finishSetup({ roles: ["Technology", "Marketing"] });

    expect(text).toMatch(/get notified/);
    expect(text).toMatch(/only a Beta role finds appear in the app/);
  });

  it("is unchanged for today's categories", async () => {
    const text = await finishSetup({ roles: ["Technology"] });

    expect(text).toMatch(/get notified/);
    expect(text).not.toMatch(/Beta/);
  });

  it("is unchanged once Beta roles send email", async () => {
    const text = await finishSetup({ roles: ["Marketing"], trackEmails: true });

    expect(text).toMatch(/get notified/);
    expect(text).not.toMatch(/Beta/);
  });
});
