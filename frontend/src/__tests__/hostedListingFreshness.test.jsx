import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import MatchCard from "../hosted/MatchCard.jsx";
import MatchDrawer from "../hosted/MatchDrawer.jsx";
import { normalizeMatch } from "../hosted/matchModel.js";
import { listingFreshnessInfo } from "../hosted/utils.js";

const NOW = new Date("2026-12-16T12:00:00Z");
const hoursAgo = (hours) => new Date(NOW.getTime() - hours * 3_600_000).toISOString();

function freshness(overrides = {}) {
  return {
    state: "recent",
    seen_at: hoursAgo(3),
    seen_via: "employer",
    employer_check_degraded: false,
    ...overrides,
  };
}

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
    matched_at: hoursAgo(30),
    last_matched_at: hoursAgo(30),
    listing_freshness: freshness(),
    ...overrides,
  };
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(NOW);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("what a listing's freshness says", () => {
  it("says nothing when the server sends nothing", () => {
    // A closed listing, or an API that does not report freshness yet.
    for (const value of [null, undefined]) {
      expect(listingFreshnessInfo(value)).toBeNull();
    }
    const older = record();
    delete older.listing_freshness;
    expect(normalizeMatch(older).listing_freshness).toBeNull();
    expect(normalizeMatch(record()).listing_freshness).toEqual(freshness());
  });

  it("credits the employer only when the employer's site reported it", () => {
    const info = listingFreshnessInfo(freshness());

    expect(info.tone).toBe("recent");
    expect(info.summary).toBe("Seen on the employer’s site 3 hours ago");
    expect(info.detail).toContain("doesn’t guarantee the role is still open");
    expect(info.note).toBeNull();
  });

  it("never presents a job-list sighting as the employer's", () => {
    const info = listingFreshnessInfo(
      freshness({ seen_via: "job_list" }),
    );

    expect(info.summary).toBe("Seen on a public job list 3 hours ago");
    expect(info.detail).toContain("haven’t confirmed it with the employer");
    expect(`${info.summary} ${info.detail}`).not.toContain("employer’s site");
  });

  it("does not keep a record recent after it has aged", () => {
    // Loaded ten days ago and still on screen.
    const info = listingFreshnessInfo(freshness({ seen_at: hoursAgo(240) }));

    expect(info.tone).toBe("stale");
    expect(info.summary).toBe("Not seen on the employer’s site recently · last 10 days ago");
    expect(info.detail).not.toContain("A recent sighting");
  });

  it("claims no recent sighting without saying who reported it", () => {
    expect(listingFreshnessInfo(freshness({ seen_via: null })).tone).toBe("unknown");
    const stale = listingFreshnessInfo(
      freshness({ state: "stale", seen_via: null, seen_at: hoursAgo(120) }),
    );
    expect(stale.summary).toBe("Not seen recently · last seen 5 days ago");
  });

  it("flags a listing not seen recently without calling it closed", () => {
    const info = listingFreshnessInfo(
      freshness({ state: "stale", seen_at: hoursAgo(300) }),
    );

    expect(info.tone).toBe("stale");
    expect(info.summary).toBe("Not seen on the employer’s site recently · last 12 days ago");
    expect(info.detail).toContain("doesn’t mean it has closed");
  });

  it("names a job list for a stale list-only listing", () => {
    const info = listingFreshnessInfo(
      freshness({ state: "stale", seen_via: "job_list", seen_at: hoursAgo(72) }),
    );

    expect(info.summary).toBe("Not seen recently · last on a public job list 3 days ago");
  });

  it("says a listing is old without dating a sighting it cannot date", () => {
    for (const [seenVia, summary] of [
      ["job_list", "Not seen recently on a public job list"],
      [null, "Not seen recently"],
    ]) {
      const info = listingFreshnessInfo(
        freshness({ state: "stale", seen_via: seenVia, seen_at: null }),
      );

      expect(info.tone).toBe("stale");
      expect(info.summary).toBe(summary);
      expect(info.detail).toContain("doesn’t mean it has closed");
    }
  });

  it("never calls an undated sighting recent", () => {
    const info = listingFreshnessInfo(freshness({ seen_at: null }));

    expect(info.tone).toBe("unknown");
  });

  it("admits when freshness cannot be determined", () => {
    for (const value of [
      { state: "unknown" },
      freshness({ seen_at: "not a date" }),
      freshness({ state: "something-new" }),
    ]) {
      const info = listingFreshnessInfo(value);
      expect(info.tone).toBe("unknown");
      expect(info.summary).toBe("Listing freshness unknown");
    }
  });

  it("notes degraded collection without implying closure", () => {
    const info = listingFreshnessInfo(
      freshness({ state: "stale", seen_at: hoursAgo(100), employer_check_degraded: true }),
    );

    expect(info.note).toBe(
      "We haven’t been able to fully check this employer’s site recently.",
    );
  });
});

describe("freshness on the card and in the drawer", () => {
  const stale = () =>
    normalizeMatch(
      record({
        listing_freshness: freshness({
          state: "stale",
          seen_at: hoursAgo(300),
          employer_check_degraded: true,
        }),
      }),
    );

  it("adds one line to the card and keeps every match action", () => {
    const toggles = { onToggleSaved: vi.fn(), onToggleApplied: vi.fn(), onDismiss: vi.fn() };
    render(<MatchCard match={stale()} onOpen={vi.fn()} {...toggles} />);

    expect(screen.getByText("Not seen on the employer’s site recently · last 12 days ago")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "☆ Save" }));
    fireEvent.click(screen.getByRole("button", { name: "Mark applied" }));
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(toggles.onToggleSaved).toHaveBeenCalledWith("m1");
    expect(toggles.onToggleApplied).toHaveBeenCalledWith("m1");
    expect(toggles.onDismiss).toHaveBeenCalledWith("m1");
    expect(screen.getByRole("link", { name: "Apply now ↗" })).toBeTruthy();
    // The card stays brief: the explanation belongs to the drawer.
    expect(screen.queryByText(/fully check/)).toBeNull();
  });

  it("shows nothing extra on the card when there is no freshness", () => {
    const { container } = render(
      <MatchCard match={normalizeMatch(record({ listing_freshness: null }))} onOpen={vi.fn()} />,
    );

    expect(container.querySelector(".listing-seen")).toBeNull();
  });

  it("explains in the drawer, with the coverage note", () => {
    render(<MatchDrawer match={stale()} onClose={vi.fn()} />);

    const section = screen.getByRole("region", { name: "Listing freshness" });
    expect(section.textContent).toContain("doesn’t mean it has closed");
    expect(section.textContent).toContain("fully check");
  });

  it("omits the drawer section for a closed listing", () => {
    render(
      <MatchDrawer
        match={normalizeMatch(record({ is_open: false, listing_freshness: null }))}
        onClose={vi.fn()}
      />,
    );

    expect(screen.queryByRole("region", { name: "Listing freshness" })).toBeNull();
  });
});
