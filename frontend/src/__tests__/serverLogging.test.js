// Emailed verification and reset links carry a one-time token in the address,
// so the production web server must not write request addresses to its log.

import { spawn } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

import { afterEach, describe, expect, it } from "vitest";

const root = resolve(__dirname, "../..");
let server;
let directory;

afterEach(() => {
  server?.kill();
  if (directory) rmSync(directory, { recursive: true, force: true });
});

function freePort() {
  return new Promise((done) => {
    const probe = createServer();
    probe.listen(0, "127.0.0.1", () => {
      const { port } = probe.address();
      probe.close(() => done(port));
    });
  });
}

describe("production web server", () => {
  it("keeps link tokens out of its output", async () => {
    const { scripts } = JSON.parse(
      readFileSync(join(root, "package.json"), "utf8"),
    );
    const [command, ...options] = scripts.start.split(" ");
    expect(command).toBe("serve");
    directory = mkdtempSync(join(tmpdir(), "serve-log-"));
    writeFileSync(join(directory, "index.html"), "<!doctype html>ok");
    const port = await freePort();
    const args = options.map((option) =>
      option === "dist"
        ? directory
        : option.replace("0.0.0.0:${PORT:-3000}", `127.0.0.1:${port}`),
    );

    let output = "";
    server = spawn(
      process.execPath,
      [join(root, "node_modules/serve/build/main.js"), ...args],
      { env: { ...process.env, NODE_ENV: "production" } },
    );
    server.stdout.on("data", (chunk) => (output += chunk));
    server.stderr.on("data", (chunk) => (output += chunk));

    const url = `http://127.0.0.1:${port}/reset-password?token=not-for-logs`;
    let response;
    for (let attempt = 0; attempt < 50 && !response; attempt += 1) {
      await new Promise((done) => setTimeout(done, 100));
      response = await fetch(url).catch(() => null);
    }
    expect(response?.status).toBe(200);
    await new Promise((done) => setTimeout(done, 300));

    expect(output).not.toContain("not-for-logs");
  }, 20000);
});
