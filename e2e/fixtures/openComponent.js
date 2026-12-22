const path = require("node:path");
const fs = require("node:fs/promises");
const { test } = require("@playwright/test");
const webpack = require("webpack");
const shared = require("./live-panorama/webpack.config");

const scripts = new Map();
async function compile(name) {
  const directory = test.info().outputPath(name);
  const compiler = webpack({
    ...shared, entry: path.join(__dirname, name, "index.tsx"), devtool: false,
    output: { path: directory, filename: "component.js", publicPath: "/" },
    plugins: [new webpack.optimize.LimitChunkCountPlugin({ maxChunks: 1 })],
  });
  try {
    await new Promise((resolve, reject) => compiler.run((error, stats) => {
      if (error) return reject(error);
      if (stats.hasErrors()) return reject(new Error(stats.toString({ all: false, errors: true })));
      resolve();
    }));
    return await fs.readFile(path.join(directory, "component.js"));
  } finally {
    await new Promise((resolve, reject) => compiler.close(error => error ? reject(error) : resolve()));
  }
}

async function openComponent(page, name, prefix = "") {
  if (!scripts.has(name)) scripts.set(name, await compile(name));
  const url = prefix + "/__fixtures__/" + name;
  await page.route(url, route => route.fulfill({ contentType: "text/html", body:
    '<!doctype html><html><head><meta charset="utf-8"></head><body><main id="root"></main><script src="./' + name + '.js"></script></body></html>' }));
  await page.route(url + ".js", route => route.fulfill({ contentType: "application/javascript", body: scripts.get(name) }));
  await page.goto(url);
}

module.exports = { openComponent };
