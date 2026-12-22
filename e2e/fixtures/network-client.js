const fs = require("node:fs");
const path = require("node:path");

// Load the same standalone client an external panel can use, without
// exposing test globals from the host build.
async function installNetworkClient(page) {
  const source = fs.readFileSync(path.resolve(__dirname, "../../frontend/packages/plugin-api/basePath.js"), "utf8");
  await page.addScriptTag({ content: `(() => {
    const module = {exports: {}};
    ${source}
    window.fixtureClient = module.exports;
  })();` });
}

module.exports = { installNetworkClient };
