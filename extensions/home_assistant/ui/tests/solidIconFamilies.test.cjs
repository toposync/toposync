const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const compact = require("../solidIconFamiliesLoader.cjs");

test("the scene and picker retain every solid SVG, label, search term and the Font Awesome license", () => {
  const resourcePath = require.resolve("@fortawesome/fontawesome-free/metadata/icon-families.json");
  const license = require.resolve("@fortawesome/fontawesome-free/LICENSE.txt");
  const source = fs.readFileSync(resourcePath, "utf8");
  const files = new Map();
  const dependencies = new Set();
  const result = compact.call({
    resourcePath,
    addDependency: file => dependencies.add(file),
    emitFile: (name, content) => files.set(name, content),
  }, source);

  const original = JSON.parse(source);
  const catalog = JSON.parse(result);
  const names = Object.keys(original).filter(name => original[name].svgs?.classic?.solid);
  assert.ok(names.length > 0);
  assert.deepEqual(Object.keys(catalog), names);
  for (const name of names) {
    const { label, search, svgs } = original[name];
    const { viewBox, path } = svgs.classic.solid;
    assert.deepEqual(catalog[name], { label, search, svgs: { classic: { solid: { viewBox, path } } } }, name);
  }
  assert.ok(dependencies.has(license));
  assert.deepEqual(files.get("fontawesome.LICENSE.txt"), fs.readFileSync(license));
  assert.ok(Buffer.byteLength(result) < Buffer.byteLength(JSON.stringify(original)) / 2);
});
