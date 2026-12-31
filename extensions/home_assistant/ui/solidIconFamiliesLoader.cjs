const fs = require("node:fs");
const path = require("node:path");

// Both the scene and the picker use only classic solid icons. Keep their public
// data shape, but don't ship the duplicate SVG markup, other styles or history.
module.exports = function solidIconFamiliesLoader(source) {
  const license = path.resolve(path.dirname(this.resourcePath), "../LICENSE.txt");
  this.addDependency(license);
  this.emitFile("fontawesome.LICENSE.txt", fs.readFileSync(license));

  const families = Object.create(null);
  for (const [name, family] of Object.entries(JSON.parse(source))) {
    const solid = family.svgs?.classic?.solid;
    if (!solid) continue;
    families[name] = {
      label: family.label,
      search: family.search,
      svgs: { classic: { solid: { viewBox: solid.viewBox, path: solid.path } } },
    };
  }
  if (!Object.keys(families).length) throw new Error("No Font Awesome solid icons found");
  return JSON.stringify(families);
};
