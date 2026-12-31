import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import MatchCard from "../hosted/MatchCard.jsx";
import MatchDrawer from "../hosted/MatchDrawer.jsx";
import { normalizeMatch } from "../hosted/matchModel.js";

afterEach(cleanup);

function record(overrides = {}) {
  return {
    id: "m1",
    job_id: "j1",
    company_id: "stripe",
    company: "Stripe",
    title: "Software Engineering Intern",
    location: "New York, NY",
    remote: false,
    remote_status: "",
    role_id: "software_engineering",
    career_level: "internship",
    application_url: "https://example.com/apply",
    posting_date: null,
    deadline: null,
    is_open: true,
    match_reasons: [{ code: "company_watched", value: "stripe" }],
    matched_at: "2026-12-30T00:00:00Z",
    last_matched_at: "2026-12-30T00:00:00Z",
    ...overrides,
  };
}

const show = (Component, location) =>
  render(<Component match={normalizeMatch(record({ location }))} onOpen={vi.fn()} onClose={vi.fn()} />);

describe("a listing that only counts its locations", () => {
  it.each([["2 Locations"], ["14 Locations"], ["1 Location"]])(
    "says %s are not confirmed, on the card and in the details",
    (location) => {
      for (const Component of [MatchCard, MatchDrawer]) {
        show(Component, location);
        expect(screen.getByText(new RegExp(`${location} . not confirmed`, "i"))).toBeInTheDocument();
        cleanup();
      }
    },
  );

  it("explains in the details what to check", () => {
    show(MatchDrawer, "2 Locations");
    expect(screen.getByText(/does not say where/i)).toBeInTheDocument();
  });

  it.each([["New York, NY"], ["Taiwan, Hsinchu; Taiwan, Taipei"], ["2 Locations Plaza, Austin"], [""]])(
    "adds nothing to %j",
    (location) => {
      for (const Component of [MatchCard, MatchDrawer]) {
        show(Component, location);
        expect(screen.queryByText(/not confirmed|does not say where/i)).not.toBeInTheDocument();
        cleanup();
      }
    },
  );
});
