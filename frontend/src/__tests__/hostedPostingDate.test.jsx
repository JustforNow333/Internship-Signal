import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import MatchCard from "../hosted/MatchCard.jsx";
import MatchDrawer from "../hosted/MatchDrawer.jsx";
import { normalizeMatch } from "../hosted/matchModel.js";
import { postedDateInfo } from "../hosted/utils.js";

function match(overrides = {}) {
  return normalizeMatch({
    id: "11111111-1111-4111-8111-111111111111",
    job_id: "22222222-2222-4222-8222-222222222222",
    company_id: "stripe",
    company: "Stripe",
    title: "Software Engineering Intern, Payments",
    location: "New York, NY",
    remote: false,
    role_id: "software_engineering",
    application_url: "https://stripe.com/jobs/1",
    posting_date: null,
    is_open: true,
    match_reasons: [{ code: "company_watched", value: "stripe" }],
    matched_at: "2026-12-26T09:00:00Z",
    last_matched_at: "2026-12-26T09:00:00Z",
    ...overrides,
  });
}

// A newly detected match can be an opening posted months ago, so the card says
// when the employer or list posted it.
describe("posting date", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date(2026, 11, 26, 12, 0, 0));
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("formats the calendar date and ignores missing, invalid and future values", () => {
    expect(postedDateInfo("2026-09-04")).toEqual({ date: "Sep 4, 2026", dateTime: "2026-09-04" });
    expect(postedDateInfo("2026-12-27")).toEqual({ date: "Dec 27, 2026", dateTime: "2026-12-27" });
    for (const value of [null, undefined, "", "Posted 3 days ago", "2026-02-30", "2027-03-01"]) {
      expect(postedDateInfo(value)).toBeNull();
    }
  });

  it("shows the date on the card and in the details", () => {
    const posted = match({ posting_date: "2026-09-04" });
    const card = render(<MatchCard match={posted} onOpen={() => {}} />);
    expect(screen.getByText("Posted Sep 4, 2026").getAttribute("datetime")).toBe("2026-09-04");
    card.unmount();
    render(<MatchDrawer match={posted} onClose={() => {}} />);
    expect(screen.getByText("Posted Sep 4, 2026")).toBeTruthy();
  });

  it("says nothing when the source gave no date", () => {
    render(<MatchCard match={match()} onOpen={() => {}} />);
    expect(screen.queryByText(/^Posted /)).toBeNull();
  });
});
