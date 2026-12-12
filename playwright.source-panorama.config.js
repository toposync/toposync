const { defineConfig } = require("@playwright/test");
const { mkdirSync, mkdtempSync } = require("node:fs");
const { homedir } = require("node:os");
const path = require("node:path");

const base = path.join(homedir(), ".codex", "task-artifacts", "toposync", "onboarding-primeira-notificacao");
const child = typeof process.send === "function" && process.env.TOPOSYNC_SOURCE_PANORAMA_OWNER === String(process.ppid);
if (!child) {
  mkdirSync(base, { recursive: true, mode: 0o700 });
  process.env.TOPOSYNC_SOURCE_PANORAMA_RUN = mkdtempSync(path.join(base, "panorama-interface-"));
  process.env.TOPOSYNC_SOURCE_PANORAMA_OWNER = String(process.pid);
  console.log("Evidências da panorâmica em " + process.env.TOPOSYNC_SOURCE_PANORAMA_RUN);
}
const directory = process.env.TOPOSYNC_SOURCE_PANORAMA_RUN;
if (!directory || path.dirname(directory) !== base) throw new Error("Diretório de teste inválido.");
process.env.TOPOSYNC_SOURCE_PANORAMA_EVIDENCE_DIRECTORY ||= path.join(directory, "capturas");
const port = Number(process.env.TOPOSYNC_SOURCE_PANORAMA_FIXTURE_PORT ?? 8108);
if (!Number.isInteger(port) || port < 1024 || port > 65535 || port === 5178) throw new Error("Porta da câmera simulada inválida.");

module.exports = defineConfig({
  testDir: "./e2e",
  testMatch: "source-panorama.spec.js",
  workers: 1,
  fullyParallel: false,
  timeout: 90_000,
  expect: { timeout: 12_000 },
  outputDir: path.join(directory, "test-results"),
  reporter: [["list"], ["json", { outputFile: path.join(directory, "results.json") }]],
  use: {
    baseURL: "http://127.0.0.1:5178", headless: true,
    viewport: { width: 1440, height: 1000 },
    trace: "retain-on-failure", screenshot: "only-on-failure",
  },
  webServer: [
    {
      command: `.venv/bin/python tests/source_panorama_browser_fixture.py --port ${port} --data-dir "$TOPOSYNC_SOURCE_PANORAMA_RUN/data"`,
      url: `http://127.0.0.1:${port}/api/__source_panorama_fixture`,
      timeout: 60_000,
      reuseExistingServer: process.env.TOPOSYNC_REUSE_SOURCE_PANORAMA_TEST_SERVER === "1",
    },
    {
      command: `TOPOSYNC_FRONTEND_PORT=5178 TOPOSYNC_BACKEND_PORT=${port} npm --workspace @toposync/frontend run dev -- --host 127.0.0.1`,
      url: "http://127.0.0.1:5178", timeout: 60_000,
      reuseExistingServer: process.env.TOPOSYNC_REUSE_SOURCE_PANORAMA_TEST_SERVER === "1",
    },
  ],
});
