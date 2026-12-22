import React from "react";
import { HomeAssistantBooleanStateConfigCard, HomeAssistantNotifyConfigCard } from "./pipelines/ActionPanels";
import { SpeechPanel } from "./pipelines/SpeechPanel";
import type { ToposyncHost } from "@toposync/plugin-api";

import { createHomeAssistantElementType } from "./elements/HomeAssistantElementType";
import { createHomeAssistantSettingsPanel } from "./settings/HomeAssistantSettingsPanel";
import { createAddHomeAssistantTool } from "./tools/addHomeAssistantTool";
import { homeAssistantTranslations } from "./translations";

export function activate(host: ToposyncHost): void {
  host.i18n.registerTranslations(homeAssistantTranslations);
  host.registerPipelineOperatorPanel({ id: "home-assistant-speech", operatorId: "home_assistant.speak", render: (args) => <SpeechPanel {...args} /> });
  host.registerPipelineOperatorPanel({
    id: "home-assistant-notify", operatorId: "home_assistant.notify",
    render: args => <HomeAssistantNotifyConfigCard {...args} />,
    renderSummary: config => String(config.notify_service || ""),
  });
  host.registerPipelineOperatorPanel({
    id: "home-assistant-boolean-state", operatorId: "home_assistant.boolean_state",
    render: args => <HomeAssistantBooleanStateConfigCard {...args} />,
    renderSummary: config => String(config.target_mode === "existing_input_boolean"
      ? config.existing_entity_id || "" : config.managed_name || config.managed_entity_key || ""),
  });
  host.registerSettingsPanel(createHomeAssistantSettingsPanel());
  host.registerElementType(createHomeAssistantElementType(host.i18n));
  host.registerEditorTool(createAddHomeAssistantTool(host.i18n));
}
