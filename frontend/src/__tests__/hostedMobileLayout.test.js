import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

// Regressions found by walking the app on a phone:
//  - Settings was 422 px wide on a 320-390 px screen, so the page was clipped;
//  - the "no openings for this role" sentence wrapped around its floated
//    heading in the employer suggestions;
//  - four full-width summary tiles pushed every match below the first screen.

const styles = readFileSync(resolve("src/styles.css"), "utf8").replace(
  /\/\*[\s\S]*?\*\//g,
  "",
);

// Every rule body for a selector, in order, so a later override is seen.
function ruleBodies(selector) {
  return [...styles.matchAll(/([^{}]+)\{([^{}]*)\}/g)]
    .filter(([, selectors]) =>
      selectors.split(",").some((item) => item.trim() === selector),
    )
    .map(([, , body]) => body);
}

const columns = (selector) =>
  ruleBodies(selector)
    .map((body) => body.match(/grid-template-columns:\s*([^;]+)/)?.[1].trim())
    .filter(Boolean);

describe("phone layout", () => {
  it("lets the settings columns shrink below their widest content", () => {
    const tracks = columns(".settings-layout");
    expect(tracks.length).toBeGreaterThan(1);
    for (const track of tracks) expect(track).toContain("minmax(0, 1fr)");
    expect(columns(".settings-main")).toContain("minmax(0, 1fr)");
    expect(columns(".role-picker")).toContain("minmax(0, 1fr)");
  });

  it("starts the empty-role sentence below the floated role name", () => {
    expect(ruleBodies(".suggestions fieldset > p").join(";")).toMatch(/clear:\s*both/);
  });

  it("keeps the dashboard summary two tiles wide", () => {
    expect(columns(".dashboard-stats").at(-1)).toBe("1fr 1fr");
  });

  // Seen at 320-390 px: "2 of 7 selected" printed under "Select all".
  it("stacks a role family's count under its name on a phone", () => {
    expect(columns(".role-family-toggle")).toContain("auto minmax(0, 1fr)");
    expect(ruleBodies(".role-family-toggle small").join(";")).toMatch(/grid-column:\s*2/);
  });

  // Seen at 320 px: the fourth view button and the bottom bar ran off the screen.
  it("lets the match views wrap", () => {
    expect(ruleBodies(".match-views").join(";")).toMatch(/flex-wrap:\s*wrap/);
  });

  // "Select all", "Sign out" and "Exit setup" were 19-23 px tall.
  it("gives text buttons a target of at least 24 px", () => {
    expect(ruleBodies(".text-button").join(";")).toMatch(/min-height:\s*(2[4-9]|[3-9]\d)px/);
  });
});
