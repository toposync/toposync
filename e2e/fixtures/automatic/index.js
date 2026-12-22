// The former settings URL redirects to Pipelines. Exercise the retained component in isolation.
const { openComponent } = require("../openComponent");
module.exports = { openAutomaticComponent: (page, prefix) => openComponent(page, "automatic", prefix) };
