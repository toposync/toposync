const { defineConfig } = require("@playwright/test");
const os = require("node:os");
const path = require("node:path");

// Runs against the production frontend and a disposable, authenticated server.
// Traces, videos and request recordings must not retain downloaded credentials.
module.exports = defineConfig({
  testDir: "./e2e",
  testMatch: /agent-access\.journey\.js$/,
  outputDir: path.join(os.tmpdir(), "toposync-agent-browser-" + process.pid),
  timeout: 60_000,
  expect: { timeout: 8_000 },
  workers: 1,
  use: { trace: "off", video: "off", screenshot: "off", viewport: { width: 1366, height: 830 } },
});
