import React from "react";
import { CinematicDirectorConfigCard } from "./PipelinePanels";
import type { ToposyncHost } from "@toposync/plugin-api";

import { createCinematicSettingsPanel } from "./settings/CinematicSettingsPanel";
import { cinematicTranslations } from "./translations";

export function activate(host: ToposyncHost): void {
  host.i18n.registerTranslations(cinematicTranslations);
  host.registerPipelineOperatorPanel({
    id: "cinematic.director_source.panel", operatorId: "cinematic.director_source",
    render: args => <CinematicDirectorConfigCard {...args} />,
  });
  host.registerSettingsPanel(createCinematicSettingsPanel());
}
