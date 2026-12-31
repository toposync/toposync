import type { CameraSourceConfig, CameraContextComposition, CameraPipelinePreset, CameraPipelinesResponse, CameraPipelineSummary } from "../types";

type Label = [string, string];

type RecipeCard = {
  preset: CameraPipelinePreset;
  title: Label;
  purpose: Label;
  tags: Label[];
  requirement?: "mapping" | "area";
  observation?: boolean;
};

const needsMapping: Label = ["Requer mapeamento", "Requires mapping"];
const mappedArea: Label = ["Área mapeada", "Mapped area"];
const calibration: Label = ["Exige boa calibração", "Needs accurate calibration"];

export const CAMERA_PIPELINE_PRESET_CARDS: RecipeCard[] = [
  {
    preset: "presence_area", requirement: "mapping",
    title: ["Pessoas e pets por proximidade", "People and pets by proximity"],
    purpose: ["Reúna pessoas, cães e gatos próximos, mesmo quando estão parados.", "Group nearby people, dogs and cats, even when stationary."],
    tags: [["Recomendado", "Recommended"], needsMapping],
  },
  {
    preset: "people_simple",
    title: ["Detecção simples de pessoas", "Simple people detection"],
    purpose: ["Teste a detecção de pessoas só com o vídeo da câmera.", "Try detecting people using just the camera video."],
    tags: [["Teste fácil", "Easy test"], ["Sem mapeamento", "No mapping"]],
  },
  {
    preset: "external_objects",
    title: ["Objetos rastreados na origem", "Objects tracked by a provider"],
    purpose: ["Registre pessoas, pets e outras classes com as caixas e os horários da integração.",
      "Record people, pets and other classes with timestamps and bounding boxes from an integration."],
    tags: [["Sem captura de vídeo", "No video capture"], ["Mapa opcional", "Optional map"]],
  },
  {
    preset: "event_detection",
    title: ["Detecção local por evento", "Event-triggered local detection"],
    purpose: ["Analise o vídeo quando uma integração indicar movimento ou outro sinal.",
      "Analyze video when an integration reports motion or another signal."],
    tags: [["Requer vídeo", "Requires video"], ["Mapa opcional", "Optional map"]],
  },
  {
    preset: "area_presence", requirement: "area", observation: true,
    title: ["Presença em uma área", "Presence in an area"],
    purpose: ["Acompanhe o que permanece na área desenhada.", "Track what stays in the area you drew."],
    tags: [mappedArea],
  },
  {
    preset: "area_entry", requirement: "area", observation: true,
    title: ["Entrada em uma área", "Area entry"],
    purpose: ["Receba um aviso quando um objeto selecionado entrar na área.", "Get notified when a selected object enters the area."],
    tags: [mappedArea],
  },
  {
    preset: "person_stopped", requirement: "mapping",
    title: ["Pessoa parou", "Person stopped"],
    purpose: ["Defina a velocidade e o tempo que indicam uma parada.", "Set the speed and duration that count as a stop."],
    tags: [calibration],
  },
  {
    preset: "vehicle_stopped", requirement: "mapping",
    title: ["Veículo parou", "Vehicle stopped"],
    purpose: ["Observe quando um veículo chega e para no espaço.", "See when a vehicle arrives and stops in the space."],
    tags: [calibration],
  },
  {
    preset: "people_individual", requirement: "mapping",
    title: ["Pessoas individualmente", "Individual people"],
    purpose: ["Separe as ocorrências de cada pessoa acompanhada.", "Keep separate events for each tracked person."],
    tags: [needsMapping],
  },
  {
    preset: "person_vehicle_interaction", requirement: "mapping",
    title: ["Pessoa próxima de veículo", "Person near a vehicle"],
    purpose: ["Observe quanto tempo alguém fica perto de um veículo, sem inferir intenção.", "Track time spent near a vehicle without inferring intent."],
    tags: [needsMapping],
  },
  {
    preset: "doorbell_visitor", requirement: "area", observation: true,
    title: ["Visitante e campainha", "Visitor and doorbell"],
    purpose: ["Combine a presença na área com o sinal da campainha.", "Combine presence in the area with a doorbell signal."],
    tags: [mappedArea, ["Evento ONVIF", "ONVIF event"]],
  },
  {
    preset: "audio_anomaly", observation: true,
    title: ["Som acima da referência", "Sound above baseline"],
    purpose: ["Compare o volume com uma amostra de som normal.", "Compare volume with a sample of normal sound."],
    tags: [["Requer áudio", "Requires audio"]],
  },
  {
    preset: "visual_state", observation: true,
    title: ["Sensor visual", "Visual sensor"],
    purpose: ["Escolha uma região da imagem e ensine os estados com exemplos.", "Choose an image region and teach its states with examples."],
    tags: [["Avançado", "Advanced"]],
  },
  {
    preset: "area_group_entry", requirement: "area", observation: true,
    title: ["Pessoas entrando juntas", "People entering together"],
    purpose: ["Identifique pessoas que entram na mesma área em sequência.", "Identify people entering the same area in quick succession."],
    tags: [["Em avaliação", "Under evaluation"], mappedArea],
  },
];

export function recipeSources(sources: CameraSourceConfig[], preset: CameraPipelinePreset | null) {
  return sources.filter(source => source.enabled && (source.kind === "video" ||
    (preset === "external_objects" && source.kind === "data")));
}

export function visibleCameraPipelines(response: CameraPipelinesResponse | null): CameraPipelineSummary[] {
  const flows = new Map<string, CameraPipelineSummary>();
  for (const pipeline of response?.pipelines ?? []) {
    if (pipeline.implicit || pipeline.name.startsWith("implicit__")) continue;
    flows.set(pipeline.name, pipeline);
  }
  return [...flows.values()];
}

export function mappedForSource(compositions: CameraContextComposition[], sourceId: string): CameraContextComposition[] {
  if (!sourceId) return [];
  return compositions.filter(composition => composition.camera_elements.some(element => {
    const mapping = element.mapping;
    if (!(mapping?.live_mapping ?? element.has_mapping)) return false;
    if (mapping?.live_source_ids) return mapping.live_source_ids.includes(sourceId);
    return !mapping?.source_id || mapping.source_id === sourceId;
  }));
}

export function canUseRecipe(card: RecipeCard, compositions: CameraContextComposition[], sourceId: string): boolean {
  if (!card.requirement) return true;
  const mapped = mappedForSource(compositions, sourceId);
  return card.requirement === "area" ? mapped.some(space => space.areas.some(area => area.vertices_count >= 3)) : mapped.length > 0;
}

export function recipeTitle(preset: CameraPipelinePreset, locale: string): string | undefined {
  return CAMERA_PIPELINE_PRESET_CARDS.find(card => card.preset === preset)?.title[locale.startsWith("pt") ? 0 : 1];
}

export function recipeNotification(preset: CameraPipelinePreset, locale: string) {
  const text = (pt: string, en: string) => locale.startsWith("pt") ? pt : en;
  switch (preset) {
    case "presence_area":
      return { notification_title: text("{{camera_name}} · Presença detectada", "{{camera_name}} · Presence detected") };
    case "people_simple":
    case "people_individual":
      return {
        notification_title: text("{{camera_name}} · Pessoa detectada", "{{camera_name}} · Person detected"),
        notification_description: text("Confira a imagem registrada.", "Review the saved image."),
      };
    case "vehicle_stopped":
      return { notification_title: text("{{camera_name}} · Veículo parado", "{{camera_name}} · Vehicle stopped") };
    case "person_stopped":
      return { notification_title: text("{{camera_name}} · Pessoa parada", "{{camera_name}} · Person stopped") };
    case "person_vehicle_interaction":
      return {
        notification_title: text("{{camera_name}} · Pessoa próxima de veículo", "{{camera_name}} · Person near a vehicle"),
        notification_description: text(
          "{{payload.spatial_relation_event.visits.description}}Pessoa próxima de veículo por {{payload.spatial_relation_event.dwell_seconds}} s",
          "{{payload.spatial_relation_event.visits.description}}Person near a vehicle for {{payload.spatial_relation_event.dwell_seconds}} s",
        ),
      };
    case "audio_anomaly":
      return {
        notification_title: text("Som acima da referência", "Sound above baseline"),
        notification_description: text("Volume acima da amostra de referência. Confira o contexto.", "Volume above the reference sample. Check the context."),
      };
    case "doorbell_visitor":
      return { notification_title: text("{{camera_name}} · Pessoa próxima ao sinal da campainha", "{{camera_name}} · Person seen near the time of a doorbell signal") };
    default:
      return {};
  }
}

export function recipeCreationError(error: unknown, locale: string) {
  const text = (pt: string, en: string) => locale.startsWith("pt") ? pt : en;
  const status = (error as { status?: number } | null)?.status;
  const reason = error instanceof Error ? error.message : "";
  if (status === 401 || status === 403) {
    return text("Sem permissão para criar fluxos nesta câmera.", "You do not have permission to create flows on this camera.");
  }
  if (status === 409 && /already exists/i.test(reason)) {
    return text("Já existe um fluxo com esse nome. Escolha outro.", "A flow with this name already exists. Choose another name.");
  }
  if (/mapping|mapped|composition|calibration/i.test(reason)) {
    return text("Confira o mapeamento desta fonte no espaço escolhido.", "Check the mapping of this source in the selected space.");
  }
  if (/model|artifact/i.test(reason)) {
    return text("Atualize o estado do modelo em Processamento.", "Refresh the model status under Processing.");
  }
  if (!status || status >= 500) {
    return text("Sem confirmação do servidor. Confira a lista de fluxos antes de tentar de novo.", "No confirmation from the server. Check the list of flows before retrying.");
  }
  return text("Revise os dados da receita e tente criar o fluxo de novo.", "Review the recipe settings and try creating the flow again.");
}
