import "@testing-library/jest-dom";

window.scrollTo = () => {};

// Matches remembers its filters for the tab, which tests share.
afterEach(() => window.sessionStorage.clear());
