import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import NoMatchExplanation from "../hosted/NoMatchExplanation.jsx";
import Onboarding from "../hosted/Onboarding.jsx";
import SettingsPage from "../hosted/SettingsPage.jsx";
import { makeHostedFixtures } from "../hosted/fixtures.js";

const WINDOWED =
  "When you add a company, show its matching openings from the last 90 days on your dashboard, plus ones posted up to 180 days ago that the employer’s own site has listed in the last 48 hours. One catch-up email summarizes only the last 90 days. Some may have been posted before you started watching.";
const taxonomy = { expanded: false, families: [], listed_window_days: 180 };

describe("the conditional 180-day window", () => {
  it("is explained in settings", () => {
    const fixtures = makeHostedFixtures();
    render(
      <SettingsPage
        me={fixtures.me}
        preferences={fixtures.preferences}
        taxonomy={taxonomy}
        savePreferences={vi.fn(async () => {})}
      />,
    );

    expect(screen.getByText(WINDOWED)).toBeInTheDocument();
  });

  it("is explained during setup, and the email is not widened", async () => {
    render(
      <Onboarding
        navigate={() => {}}
        companies={makeHostedFixtures().companies}
        taxonomy={taxonomy}
        savePreferences={vi.fn(async () => {})}
        saveWatchlist={vi.fn(async () => {})}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /Continue to roles/i }));
    fireEvent.click(screen.getByText("Software Engineering").closest("label"));
    fireEvent.click(screen.getByRole("button", { name: /Continue to companies/i }));
    fireEvent.click(await screen.findByRole("button", { name: "Add Stripe" }));
    fireEvent.click(screen.getByRole("button", { name: /Continue to alerts/i }));
    expect(await screen.findByText(WINDOWED)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Activate my watchlist/i }));
    await screen.findByRole("heading", { name: /Your watchlist is active/i });

    expect(
      screen.getByText(/older ones \(up to 180 days\) that the employer’s own site still lists/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/If any from the last 90 days match, we’ll email you one catch-up summary/i),
    ).toBeInTheDocument();
  });

  it("is explained where older postings are left out", () => {
    render(
      <NoMatchExplanation
        kind="company"
        label="Stripe"
        status="ready"
        explanation={{
          scope: "company",
          watched: true,
          paused: false,
          recent_openings_enabled: true,
          listed_window_days: 180,
          open_postings: 1,
          matched: 0,
          dismissed: 0,
          blocked: { not_recent: 1 },
          elsewhere: null,
        }}
      />,
    );

    expect(
      screen.getByText(
        "1 was posted more than 90 days ago and isn’t shown: older openings appear only if posted within 180 days and listed by the employer’s own site in the last 48 hours",
      ),
    ).toBeInTheDocument();
  });
});
