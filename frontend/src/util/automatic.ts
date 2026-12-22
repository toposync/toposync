export type AutomaticScope = {
  kind: "camera" | "physical_area" | "image_region";
  camera_ids: string[];
  excluded_camera_ids: string[];
  composition_id: string;
  area_id: string;
  region?: Record<string, unknown> | null;
};
export type AutomaticSource = { camera_id: string; camera_name: string; source_id: string; source_name: string; clock_domain: string; coverage: string };
export type AutomaticTarget = {
  id: string; name: string; scope: AutomaticScope; sources: AutomaticSource[]; reason: string | null;
  composition?: { name: string; default_name_key?: string | null }; area_name?: string;
  scope_operator?: string; preparations?: Record<string, Record<string, unknown>>;
};
export type AutomaticIntent = {
  id: string; revision: number; name: string; capability: string; scope: AutomaticScope;
  requested: boolean; owner_id: string; condition: Record<string, any>;
  consequence: { capability: string; parameters: Record<string, any> };
  customizations: Record<string, any>; consents: string[];
};
export type AutomaticConfiguration = {
  revision: number; enabled: boolean; intents: AutomaticIntent[];
  defaults: Record<string, Record<string, any>>; blocked_camera_ids: string[];
  denied_features: Record<string, string[]>;
};
export type AutomaticField = { name: string; type: "text" | "number" | "multiple" | "select" | "boolean";
  title: Record<string, string>; default?: any; minimum?: number; maximum?: number; step?: number; required?: boolean;
  choices?: Array<{ value: string; title: Record<string, string> }> };
export type AutomaticCapability = {
  id: string; kind: "observation" | "consequence"; extension_id: string;
  title: Record<string, string>; scopes?: AutomaticScope["kind"][];
  available: boolean; required_consents: string[]; advanced?: boolean;
  live_observation?: boolean;
  managed_status_operator?: string;
  managed_only?: boolean; missing_operators: string[]; fields?: AutomaticField[];
  resource_fields?: AutomaticField[]; resource_hint?: Record<string, string>; resource_operator?: string;
  resource_consent_fields?: string[];
  configuration_panels?: Array<{ operator: string; field: string; minimum_sources: number; title?: Record<string, string> }>;
};
export type AutomaticIssue = {
  code: string; severity: "error" | "warning"; operator: string; processing_server_id: string; model_id?: string;
};
export type AutomaticActivity = { state: string; reason: string | null; requested?: boolean; sources: AutomaticSource[]; issues?: AutomaticIssue[]; limitations?: string[]; last_result?: { at: number; received: number }; diagnostics?: Record<string, Record<string, unknown>>; diagnostics_unavailable?: boolean };
export type ManagedRule = {
  id: string; name: string; capability: string; eligible: boolean; sources: AutomaticSource[];
  composition?: AutomaticTarget["composition"]; camera_name?: string;
  live_observation?: boolean; camera_id?: string; composition_id?: string;
  preparation_issue?: AutomaticIssue;
  live?: { count: number; last_detection_at?: number | null };
  reason: string | null; show_in_review?: boolean; [providerField: string]: unknown;
};
export type ManagedActivity = ManagedRule & AutomaticActivity;
export type AutomaticSnapshot = {
  activation_started_at?: number; captured_at?: number;
  configuration: AutomaticConfiguration; catalog: AutomaticCapability[]; targets: AutomaticTarget[];
  activities: Record<string, AutomaticActivity>; provider_errors: string[];
  provider_error_reasons?: Record<string, "invalid_descriptor" | "provider_unavailable">;
  managed?: ManagedActivity[];
  manual_flows?: Record<string, { state: string; reason: string | null; received?: number; production_revision?: string }>;
};
export type AutomaticPreview = { managed?: ManagedRule[]; activities: Record<string, AutomaticActivity>; pipelines: Array<{ name: string; display_name: string }>; preparations: Record<string, string> };

export function replaceAutomaticIntent(configuration: AutomaticConfiguration, intent: AutomaticIntent): AutomaticConfiguration {
  const exists = configuration.intents.some(item => item.id === intent.id);
  return { ...configuration, intents: exists ? configuration.intents.map(item => item.id === intent.id ? intent : item) : [...configuration.intents, intent] };
}

export function effectiveCondition(configuration: AutomaticConfiguration, intent: AutomaticIntent) {
  return { ...configuration.defaults[intent.capability], ...intent.condition, ...intent.customizations };
}

function categoryField(capability?: AutomaticCapability) {
  return capability?.fields?.find(field => field.type === "multiple" && field.name === "categories");
}

// Materialize editable values in one layer so overrides cannot undo a removal on the server.
export function editableObservation(configuration: AutomaticConfiguration, intent: AutomaticIntent, capability?: AutomaticCapability): AutomaticIntent {
  const effective = effectiveCondition(configuration, intent);
  const condition = { ...intent.condition };
  const customizations = { ...intent.customizations };
  const field = categoryField(capability);
  const categories = effective.categories ?? field?.default;
  if (field || categories !== undefined) {
    condition.categories = Array.isArray(categories) ? [...new Set(categories)] : [];
    delete customizations.categories;
  }
  if (effective.schedule !== undefined) {
    condition.schedule = effective.schedule;
    delete customizations.schedule;
  }
  return { ...intent, condition, customizations };
}

export function changeObservation(draft: AutomaticIntent, next: AutomaticCapability, place?: AutomaticTarget): AutomaticIntent {
  const changed = draft.capability !== next.id;
  const condition = { ...draft.condition };
  const customizations = { ...draft.customizations };
  if (changed) {
    condition.resource_parameters = {};
    delete customizations.resource_parameters;
    if (categoryField(next)) condition.categories ??= [];
    condition.schedule ??= null;
  }
  if (place) {
    condition.association = null;
    condition.native_observation = null;
    delete customizations.association;
    delete customizations.native_observation;
  }
  return { ...draft, capability: next.id, condition, customizations, consents: [],
    scope: place ? structuredClone(place.scope) : draft.scope };
}

export function categoryReview(draft: AutomaticIntent, capability?: AutomaticCapability) {
  const field = categoryField(capability);
  const selected: string[] = draft.condition.categories ?? [];
  const allowed = new Set(field?.choices?.map(choice => choice.value));
  const incompatible = selected.filter(value => !allowed.has(value));
  return { selected, incompatible, invalid: incompatible.length > 0 || (!!field && !selected.length) };
}

export function replaceAutomaticResources(intent: AutomaticIntent, capability: AutomaticCapability, parameters: Record<string, unknown>): AutomaticIntent {
  const consentChanged = capability.resource_consent_fields?.some(field => intent.condition.resource_parameters?.[field] !== parameters[field]);
  return { ...intent, condition: { ...intent.condition, resource_parameters: parameters },
    consents: consentChanged ? intent.consents.filter(consent => !capability.required_consents.includes(consent)) : intent.consents };
}

export function sameAutomaticTarget(scope: AutomaticScope, target: AutomaticTarget): boolean {
  return scope.kind === target.scope.kind && (scope.kind === "physical_area"
    ? scope.composition_id === target.scope.composition_id && scope.area_id === target.scope.area_id
    : scope.camera_ids[0] === target.scope.camera_ids[0]);
}

export type ConfirmedCamera = { cameraId: string; sourceId: string };

export function sourceInScope(scope: AutomaticScope, source: AutomaticSource) {
  return (!scope.camera_ids.length || scope.camera_ids.includes(source.camera_id))
    && !scope.excluded_camera_ids.includes(source.camera_id);
}

export function confirmedSource(sources: AutomaticSource[], camera: ConfirmedCamera) {
  return sources.length === 1 && sources[0].camera_id === camera.cameraId && sources[0].source_id === camera.sourceId;
}

export function placeLabel(place: AutomaticTarget) {
  return place.scope.kind === "physical_area" ? place.area_name || place.name.replace(/^.*? · /, "") : place.name;
}

export function suggestedActivityName(place: AutomaticTarget, observation: AutomaticCapability, locale: string) {
  const title = observation.title[locale] || observation.title.en || observation.id;
  return (`${title} · ${placeLabel(place)}`).slice(0, 160).replace(/[\uD800-\uDBFF]$/, "");
}

export function localizedDraft(intent: AutomaticIntent, named: boolean, place: AutomaticTarget | undefined,
  observation: AutomaticCapability | undefined, locale: string) {
  if (named || !place || !observation) return intent;
  const name = suggestedActivityName(place, observation, locale);
  return intent.name === name ? intent : { ...intent, name };
}

export function automaticDraft(snapshot: AutomaticSnapshot, locale: string, targetId?: string, camera?: ConfirmedCamera): AutomaticIntent | null {
  const place = targetId ? snapshot.targets.find(item => item.id === targetId) : snapshot.targets[0];
  if (!place) return null;
  if (camera && (!targetId || !camera.cameraId || !camera.sourceId || place.scope.kind !== "physical_area"
    || !confirmedSource(place.sources.filter(source => source.camera_id === camera.cameraId), camera))) return null;
  const observations = snapshot.catalog.filter(item => item.kind === "observation" && !item.managed_only && item.available && item.scopes?.includes(place.scope.kind));
  const observation = camera ? observations.find(item => item.id === "vision.presence")
    : observations.find(item => !item.advanced && item.required_consents.length === 0) || observations[0];
  if (!observation) return null;
  const scope = structuredClone(place.scope);
  if (camera) {
    if (!snapshot.catalog.some(item => item.id === "core.record" && !item.managed_only && item.available
      && item.fields?.some(field => field.name === "notice" && field.choices?.some(choice => choice.value === "in_app")))) return null;
    scope.camera_ids = [camera.cameraId];
    scope.excluded_camera_ids = [];
  }
  const supportsHigh = snapshot.catalog.some(item => item.id === "core.record"
    && item.fields?.some(field => field.name === "notice_priority" && field.choices?.some(choice => choice.value === "high")));
  return {
    id: crypto.randomUUID().replace(/-/g, ""), revision: 1,
    name: suggestedActivityName(place, observation, locale),
    capability: observation.id, scope, requested: true,
    owner_id: "", condition: camera ? { categories: ["person"], schedule: null } : {},
    consequence: { capability: "core.record", parameters: camera ? { notice: "in_app", captures_enabled: false, ...(supportsHigh && observation.id === "vision.presence" ? {notice_priority: "high"} : {}) } : {} },
    customizations: {}, consents: [],
  };
}

export function matchingNotice(snapshot: AutomaticSnapshot, place: AutomaticTarget, camera: ConfirmedCamera) {
  return snapshot.configuration.intents.find(intent => sameAutomaticTarget(intent.scope, place)
    && intent.capability === "vision.presence" && intent.consequence.capability === "core.record"
    && (effectiveCondition(snapshot.configuration, intent).categories ?? ["person"]).includes("person")
    && intent.consequence.parameters.notice === "in_app"
    && confirmedSource(place.sources.filter(source => sourceInScope(intent.scope, source)), camera));
}

export function configureActivity(configuration: AutomaticConfiguration, intent: AutomaticIntent, start: boolean) {
  return { ...replaceAutomaticIntent(configuration, { ...intent, requested: start }), enabled: start || configuration.enabled };
}

export function otherActivitiesResuming(configuration: AutomaticConfiguration, intentId?: string) {
  return configuration.enabled ? [] : configuration.intents.filter(intent => intent.requested && intent.id !== intentId);
}

export function canStartActivity(activity?: AutomaticActivity) {
  return !!activity && ["preparing", "waiting", "active", "outside_schedule"].includes(activity.state)
    && !activity.issues?.some(issue => issue.severity === "error");
}

export function isObserving(activity: AutomaticActivity | undefined, capturedAt?: number) {
  if (activity?.state !== "active" || !activity.last_result || !capturedAt) return false;
  // The demand registry discards observations after one second. Both times come from the same server.
  const age = capturedAt - activity.last_result.at;
  return age >= 0 && age < 1;
}

export function effectivePhotoHours(parameters: Record<string, unknown>) {
  return Math.min(Number(parameters.capture_retention_hours ?? 24), Number(parameters.retention_days ?? 1) * 24);
}
