import { describe, expect, it } from "vitest";
import {
  contentSecurityPolicy,
  serveConfig,
} from "../../securityHeaders.js";

const policy = (base) =>
  Object.fromEntries(
    contentSecurityPolicy(base)
      .split("; ")
      .map((directive) => [
        directive.split(" ")[0],
        directive.split(" ").slice(1).join(" "),
      ]),
  );

describe("built-site security headers", () => {
  it("allows the bundle's own files and calls to the configured API only", () => {
    const directives = policy("https://api.findsooner.com/");

    expect(directives["default-src"]).toBe("'none'");
    expect(directives["script-src"]).toBe("'self'");
    expect(directives["style-src"]).toBe("'self'");
    expect(directives["connect-src"]).toBe("'self' https://api.findsooner.com");
    expect(directives["frame-ancestors"]).toBe("'none'");
    expect(contentSecurityPolicy("https://api.findsooner.com")).not.toContain(
      "unsafe",
    );
  });

  it("stays same-origin when the API has no separate address", () => {
    expect(policy("")["connect-src"]).toBe("'self'");
    expect(policy(undefined)["connect-src"]).toBe("'self'");
    expect(policy("/api-root")["connect-src"]).toBe("'self'");
  });

  it("applies every header to every path", () => {
    const [rule] = serveConfig("https://api.findsooner.com").headers;

    expect(rule.source).toBe("**");
    expect(rule.headers.map((header) => header.key)).toEqual([
      "Content-Security-Policy",
      "Strict-Transport-Security",
      "X-Content-Type-Options",
      "X-Frame-Options",
      "Referrer-Policy",
      "Permissions-Policy",
    ]);
  });
});
