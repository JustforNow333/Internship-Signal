// Response headers for the built site, written into dist/serve.json for `serve`.
// The content policy allows the bundle's own files and calls to the API only.

function apiOrigin(baseUrl) {
  if (!baseUrl) return null;
  try {
    return new URL(baseUrl).origin;
  } catch {
    // A relative base is the site's own origin, which 'self' already covers.
    return null;
  }
}

export function contentSecurityPolicy(apiBaseUrl) {
  const connect = ["'self'", apiOrigin(apiBaseUrl)].filter(Boolean).join(" ");
  return [
    "default-src 'none'",
    "script-src 'self'",
    "style-src 'self'",
    "img-src 'self' data:",
    "font-src 'self'",
    `connect-src ${connect}`,
    "manifest-src 'self'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
  ].join("; ");
}

export function serveConfig(apiBaseUrl) {
  return {
    headers: [
      {
        source: "**",
        headers: [
          ["Content-Security-Policy", contentSecurityPolicy(apiBaseUrl)],
          ["Strict-Transport-Security", "max-age=31536000"],
          ["X-Content-Type-Options", "nosniff"],
          ["X-Frame-Options", "DENY"],
          ["Referrer-Policy", "strict-origin-when-cross-origin"],
          [
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
          ],
        ].map(([key, value]) => ({ key, value })),
      },
    ],
  };
}

export function securityHeadersPlugin(apiBaseUrl) {
  return {
    name: "findsooner-security-headers",
    apply: "build",
    generateBundle() {
      this.emitFile({
        type: "asset",
        fileName: "serve.json",
        source: `${JSON.stringify(serveConfig(apiBaseUrl), null, 2)}\n`,
      });
    },
  };
}
