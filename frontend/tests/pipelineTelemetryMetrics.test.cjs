const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ts = require("typescript");
const source = fs.readFileSync(path.join(__dirname, "../src/ui/screens/pipelines/telemetryMetrics.ts"), "utf8");
const context = { exports: {} };
vm.runInNewContext(ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText, context);
const build = (...args) => JSON.parse(JSON.stringify(context.exports.buildTelemetryMetricTargets(...args)));
const metric = { id: "external.score", label: "External score", labels: { "pt-BR": "Índice externo" }, unit: "", minimum: 0, maximum: 1 };
const operators = [{ id: "external.filter", telemetry_metrics: [metric] }, { id: "another.filter", telemetry_metrics: [metric] }];
test("discovers external metrics without hardcoded operator identifiers", () => {
 const rows = build(operators, [{ operatorId: "external.filter", nodeId: "first" }, { operatorId: "another.filter", nodeId: "second" }, { operatorId: "missing", nodeId: "absent" }], false, "pt-BR");
 assert.equal(rows.length, 2); assert.equal(rows[0].label, "Índice externo · first"); assert.equal(rows[1].seriesKey, "external.score:second");
});
test("aggregate deduplicates metrics and empty catalogs yield no targets", () => {
 assert.equal(build(operators, [], true, "en").length, 1);
 assert.deepEqual(build([], [], true, "en"), []);
 assert.deepEqual(build(operators, [], false, "en"), []);
});
test("preserves declared ranges and labels for zero-sample metrics", () => {
 const rows = build([{ id: "temperature", telemetry_metrics: [{ ...metric, minimum: -20, maximum: 50, unit: "°C" }] }], [], true, "es");
 assert.equal(rows[0].minimum, -20); assert.equal(rows[0].maximum, 50); assert.equal(rows[0].label, "External score (°C)");
});
