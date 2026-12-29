// Fixtures for an account that has not set up yet: nothing watched. The demo
// account already watches five companies, so setup is not offered to it.
import { makeHostedFixtures } from "../hosted/fixtures.js";

export const newAccountFixtures = (overrides = {}) => ({
  ...makeHostedFixtures(),
  watchlist: [],
  ...overrides,
});
