type CatalogModel = {
  modelId: string;
  availability: "available" | "manifest_only" | "incompatible";
  artifactExists: boolean;
  availabilityReason?: string;
};

export type VisionCatalogSelectionState = "checking" | "failed" | "unavailable" | "model_missing" | "select_model" | "resolved";

/** Only a successful catalog for the current server can establish readiness.
 * Static picker fallbacks are labels, never evidence of installed artifacts.
 */
export function resolveVisionCatalogSelection<T extends CatalogModel>(input: {
  serverId: string;
  responseServerId?: string;
  responseOk: boolean;
  loading: boolean;
  error: string | null;
  items: readonly T[] | null;
  modelId: string;
}): { state: VisionCatalogSelectionState; item: T | null; ready: boolean; readyItems: T[] } {
  const empty = (state: VisionCatalogSelectionState) => ({ state, item: null, ready: false, readyItems: [] as T[] });
  if (input.loading) return empty("checking");
  if (input.error) return empty("failed");
  if (input.responseServerId !== input.serverId) return empty("checking");
  if (!input.responseOk || input.items === null) return empty("unavailable");
  const items = input.items.filter((item) => item.availabilityReason !== "fallback");
  const isReady = (item: T) => item.availability === "available" && item.artifactExists === true;
  const readyItems = items.filter(isReady);
  const item = items.find((candidate) => candidate.modelId === input.modelId) ?? null;
  return {
    state: item ? "resolved" : input.modelId ? "model_missing" : "select_model",
    item,
    ready: item !== null && isReady(item),
    readyItems,
  };
}


export function selectHumanMotionModels(input: {
  serverId: string;
  responseServerId: string;
  responseOk: boolean;
  detection: readonly (CatalogModel & { classesSource?: string; badgeIds?: string[] })[] | null;
  pose: readonly CatalogModel[] | null;
}): { detection: string; pose: string } | null {
  const ready = <T extends CatalogModel>(items: readonly T[] | null) => resolveVisionCatalogSelection({
    ...input, items, loading: false, error: null, modelId: "",
  }).readyItems;
  // O preset usa somente taxonomia e esqueletos já suportados pelo contrato.
  const detectors = ready(input.detection).filter(item => item.classesSource === "coco80");
  const detection = detectors.find(item => item.badgeIds?.includes("recommended")) ?? detectors[0];
  const poses = ready(input.pose);
  const pose = ["mediapipe_pose_33", "rtmpose_halpe26"].map(id => poses.find(item => item.modelId === id)).find(Boolean);
  return detection && pose ? { detection: detection.modelId, pose: pose.modelId } : null;
}


export function isVisionModelPreparationActive(status?: string): boolean {
  return ["queued", "downloading", "verifying", "installing", "canceling"].includes(status ?? "");
}

const palmModels = { palm_detection: "mediapipe_palm_detection", hand_landmarks: "mediapipe_hand_21" } as const;
type PalmTask = keyof typeof palmModels;

export function selectPalmModels<T extends CatalogModel & { installJob?: { status: string } | null }>(
  catalog: (task: PalmTask) => readonly T[] | undefined,
) {
  return (Object.keys(palmModels) as PalmTask[]).map(task => {
    const modelId = palmModels[task];
    const item = catalog(task)?.find(value => value.modelId === modelId && value.availabilityReason !== "fallback");
    const installing = isVisionModelPreparationActive(item?.installJob?.status);
    return { modelId, item, installing, ready: !installing && item?.availability === "available" && item.artifactExists };
  });
}
