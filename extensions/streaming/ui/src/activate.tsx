import React from "react";
import { DemandGateConfigCard, PublishVideoConfigCard } from "./PipelinePanels";
import type { ToposyncHost } from "@toposync/plugin-api";

import { createStreamingSettingsPanel } from "./settings/StreamingSettingsPanel";
import { streamingTranslations } from "./translations";

export function activate(host: ToposyncHost): void {
  host.i18n.registerTranslations(streamingTranslations);
  host.registerPipelineOperatorPanel({
    id: "stream.demand_gate.panel", operatorId: "stream.demand_gate",
    render: args => <DemandGateConfigCard {...args} />,
  });
  host.registerPipelineOperatorPanel({
    id: "stream.publish_video.panel", operatorId: "stream.publish_video",
    render: args => <PublishVideoConfigCard {...args} />,
  });
  host.registerSettingsPanel(createStreamingSettingsPanel());
}
