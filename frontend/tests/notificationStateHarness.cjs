const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");

const options = { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS };
const periodSource = fs.readFileSync(path.resolve(__dirname, "../src/util/notificationPeriod.ts"), "utf8");
const period = {};
new Function("exports", ts.transpileModule(periodSource, { compilerOptions: options }).outputText)(period);

// Include the same time, merge and in-flight read logic in each isolated App test.
function notificationStateSource(source) {
  const names = new Set(["withinPeriod", "parseIsoMillis", "notificationCreatedMillis", "mergeNotification",
    "includeOngoing", "isOpenRealtimeNotification", "asString", "ongoingGroup", "mergeOngoingPage"]);
  const declarations = source.statements.filter(node =>
    ts.isFunctionDeclaration(node) && names.has(node.name?.text) ||
    ts.isVariableStatement(node) && node.declarationList.declarations.some(item => item.name.getText(source) === "ONGOING_LIMIT")
  );
  const app = source.statements.find(node => ts.isFunctionDeclaration(node) && node.name?.text === "App");
  const read = app.body.statements.filter(ts.isVariableStatement).flatMap(node => node.declarationList.declarations)
    .find(node => node.name.getText(source) === "readNotification");
  return [...declarations.map(node => node.getText(source)),
    "const pendingReads = { current: new Set() };",
    "const readNotification = " + read.initializer.arguments[0].getText(source) + ";"].join("\n");
}

module.exports = { notificationStateSource, activeTimeRange: period.activeTimeRange, isLivePeriod: period.isLivePeriod };
