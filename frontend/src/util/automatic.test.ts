declare const require: any;
import {
  categoryReview, changeObservation, editableObservation, effectiveCondition,
  automaticDraft, canStartActivity, configureActivity, confirmedSource, effectivePhotoHours, isObserving, localizedDraft, matchingNotice,
  otherActivitiesResuming, replaceAutomaticResources, sourceInScope, suggestedActivityName,
  type AutomaticSnapshot, type AutomaticScope,
} from "./automatic";

const test = require("node:test").test;
const assert = require("node:assert/strict");

const scope: AutomaticScope = { kind: "camera", camera_ids: ["camera:a"], excluded_camera_ids: [], composition_id: "", area_id: "" };
const snapshot: AutomaticSnapshot = {
  configuration: { revision: 3, enabled: false, intents: [], defaults: {}, blocked_camera_ids: [], denied_features: {} },
  activities: {}, provider_errors: [],
  catalog: [{ id: "vision.presence", kind: "observation", extension_id: "vision", title: { en: "Presence", "pt-BR": "Presença" },
    available: true, required_consents: [], missing_operators: [], scopes: ["camera", "physical_area"] }],
  targets: [
    { id: "camera:camera:a", name: "Front", scope, sources: [], reason: null },
    { id: "area:floor:garage", name: "Garage", scope: { ...scope, kind: "physical_area", camera_ids: ["a", "b"], composition_id: "floor", area_id: "garage" }, sources: [], reason: null },
  ],
};

test("camera and area shortcuts prepare the exact place without enabling or granting permissions", () => {
  const before = structuredClone(snapshot);
  const camera = automaticDraft(snapshot, "pt-BR", "camera:camera:a")!;
  const area = automaticDraft(snapshot, "en", "area:floor:garage")!;
  assert.equal(camera.name, "Presença · Front");
  assert.equal(area.name, "Presence · Garage");
  assert.deepEqual(camera.scope, scope);
  assert.equal(area.scope.kind, "physical_area");
  assert.deepEqual(area.scope.camera_ids, ["a", "b"]);
  assert.deepEqual(area.consents, []);
  assert.equal(area.consequence.capability, "core.record");
  assert.notEqual(camera.id, area.id);
  area.scope.camera_ids.pop();
  assert.deepEqual(snapshot, before);
});

test("missing or unsupported shortcut targets never fall back to another camera", () => {
  assert.equal(automaticDraft(snapshot, "en", "deleted-camera"), null);
  assert.equal(automaticDraft({ ...snapshot, catalog: [] }, "en", "area:floor:garage"), null);
  assert.equal(automaticDraft(snapshot, "en")?.scope.camera_ids[0], "camera:a");
});

test("new activities prefer a basic observation regardless of extension catalog order", () => {
  const basic = snapshot.catalog[0];
  const external = { ...basic, id: "ai.context", required_consents: ["external"] };
  const advanced = { ...basic, id: "vision.pose", advanced: true };
  const catalog = [external, advanced, basic];
  assert.equal(automaticDraft({ ...snapshot, catalog }, "en")?.capability, basic.id);
  const onlyExternal = automaticDraft({ ...snapshot, catalog: [external] }, "en")!;
  assert.equal(onlyExternal.capability, external.id);
  assert.deepEqual(onlyExternal.consents, []);
});

test("detail changes preserve duration and consent; changing the AI profile requires a new specific choice", () => {
  const intent = automaticDraft(snapshot, "en")!;
  intent.condition = { minimum_duration_seconds: 27, resource_parameters: { profile_id: "first", confidence_threshold: .5 } };
  intent.consents = ["external", "recognition"];
  const before = structuredClone(intent);
  const capability = { ...snapshot.catalog[0], required_consents: ["external"], resource_consent_fields: ["profile_id"] };
  const refined = replaceAutomaticResources(intent, capability, { profile_id: "first", confidence_threshold: .8 });
  assert.deepEqual(refined.consents, intent.consents);
  assert.equal(refined.condition.minimum_duration_seconds, 27);
  assert.deepEqual(refined.consequence, intent.consequence);
  const changedProfile = replaceAutomaticResources(refined, capability, { profile_id: "second", confidence_threshold: .8 });
  assert.deepEqual(changedProfile.consents, ["recognition"]);
  assert.deepEqual(intent, before);
});

test("editing recognition calibration renews its consent without changing observation duration", () => {
  const intent = automaticDraft(snapshot, "en")!;
  intent.condition = { minimum_duration_seconds: 12, resource_parameters: { policies: [] } };
  intent.consents = ["recognition", "external"];
  const capability = { ...snapshot.catalog[0], required_consents: ["recognition"], resource_consent_fields: ["policies"] };
  const changed = replaceAutomaticResources(intent, capability, { policies: [{ calibration_revision: "reviewed" }] });
  assert.deepEqual(changed.consents, ["external"]);
  assert.equal(changed.condition.minimum_duration_seconds, 12);
  assert.deepEqual(changed.consequence, intent.consequence);
});

function guidedSnapshot() {
  const copy = structuredClone(snapshot);
  copy.catalog.push({
    id: "core.record", kind: "consequence", title: { en: "Record" }, extension_id: "core",
    available: true, required_consents: [], missing_operators: [],
    fields: [{ name: "notice", type: "select", title: {}, choices: [{ value: "in_app", title: {} }] }],
  });
  const place = copy.targets[1];
  place.name = "Térreo · Garagem";
  place.scope.camera_ids = [];
  place.sources = ["a", "b"].map(id => ({
    camera_id: id, camera_name: "Camera " + id, source_id: "main", source_name: "Main",
    clock_domain: "local", coverage: "mapped_candidate",
  }));
  return copy;
}

test("the guide narrows automatic area coverage to the confirmed camera, without implicit photo consent", () => {
  const data = guidedSnapshot();
  const place = data.targets[1];
  const selected = { cameraId: "b", sourceId: "main" };
  const intent = automaticDraft(data, "pt-BR", place.id, selected)!;
  assert.equal(intent.name, "Presença · Garagem");
  assert.equal(intent.scope.composition_id, "floor");
  assert.equal(intent.scope.area_id, "garage");
  assert.deepEqual(intent.scope.camera_ids, ["b"]);
  assert.deepEqual(intent.consequence.parameters, { notice: "in_app", captures_enabled: false });
  assert.deepEqual(intent.consents, []);
  assert.equal(confirmedSource(place.sources.filter(source => sourceInScope(intent.scope, source)), selected), true);
  assert.equal(confirmedSource(place.sources, selected), false);
  assert.equal(automaticDraft(data, "en", place.id, { ...selected, sourceId: "changed" }), null);
  assert.equal(automaticDraft(data, "en", place.id, { ...selected, cameraId: "" }), null);
  assert.equal(automaticDraft(data, "en", data.targets[0].id, selected), null);
  assert.equal(automaticDraft(data, "en", undefined, selected), null);
  assert.equal(suggestedActivityName(data.targets[0], data.catalog[0], "pt-BR"), "Presença · Front");
  assert.equal(automaticDraft({ ...data, catalog: snapshot.catalog }, "en", place.id, selected), null);
  assert.deepEqual(place.scope.camera_ids, []);
});

test("returning to the guide reuses an internal alert for the same area and camera", () => {
  const data = guidedSnapshot();
  const place = data.targets[1];
  const selected = { cameraId: "b", sourceId: "main" };
  const intent = automaticDraft(data, "pt-BR", place.id, selected)!;
  data.configuration = configureActivity(data.configuration, intent, false);
  assert.equal(matchingNotice(data, place, selected)?.id, intent.id);
  assert.equal(matchingNotice(data, place, { ...selected, cameraId: "a" }), undefined);
  data.configuration.intents[0].condition.categories = ["car"];
  assert.equal(matchingNotice(data, place, selected), undefined);
  data.configuration.intents[0].condition.categories = ["person"];
  data.configuration.intents[0].consequence.parameters.notice = "simulated";
  assert.equal(matchingNotice(data, place, selected), undefined);
});

test("saving for later preserves the global pause and starting lists only other requested activities", () => {
  const data = guidedSnapshot();
  const intent = automaticDraft(data, "en")!;
  const waiting = { ...intent, id: "another" };
  const paused = { ...intent, id: "paused", requested: false };
  data.configuration.intents = [waiting, paused];
  const later = configureActivity(data.configuration, intent, false);
  assert.equal(later.enabled, false);
  assert.equal(later.intents.at(-1)?.requested, false);
  assert.deepEqual(otherActivitiesResuming(later, intent.id), [waiting]);
  const started = configureActivity(later, intent, true);
  assert.equal(started.enabled, true);
  assert.equal(started.intents.length, 3);
  assert.equal(started.intents.at(-1)?.requested, true);
  assert.deepEqual(otherActivitiesResuming(started, intent.id), []);
  assert.equal(configureActivity(started, intent, false).enabled, true);
  assert.deepEqual(data.configuration.intents, [waiting, paused]);
});

test("missing detector, policy block or absent preview prevent starting, and photos cannot outlive the event", () => {
  const ready = { state: "preparing", reason: null, sources: [], issues: [] };
  assert.equal(canStartActivity(ready), true);
  assert.equal(canStartActivity({ ...ready, issues: [{
    code: "vision_model_artifact_missing", severity: "error", operator: "vision.detect", processing_server_id: "local",
  }] }), false);
  assert.equal(canStartActivity({ ...ready, state: "blocked" }), false);
  assert.equal(canStartActivity(undefined), false);
  assert.equal(effectivePhotoHours({}), 24);
  assert.equal(effectivePhotoHours({ capture_retention_hours: 72, retention_days: .5 }), 12);
  assert.equal(effectivePhotoHours({ capture_retention_hours: 5, retention_days: 7 }), 5);
});

test("a recent observation from an active demand is distinct from camera availability", () => {
  const activity = { state: "active", reason: null, sources: [], last_result: { at: 123, received: 1 } };
  assert.equal(isObserving(activity, 123.5), true);
  assert.equal(isObserving(activity, 124), false);
  assert.equal(isObserving(activity, 122), false);
  assert.equal(isObserving(activity, undefined), false);
  assert.equal(isObserving({ ...activity, state: "waiting" }, 123.5), false);
});

test("language changes translate only the suggested activity name and preserve the exact area name", () => {
  const data = guidedSnapshot();
  const place = data.targets[1];
  place.name = "Piso · A · Garagem · Sul";
  place.area_name = "Garagem · Sul";
  place.composition = { name: "Piso · A" };
  const intent = automaticDraft(data, "pt-BR", place.id, { cameraId: "b", sourceId: "main" })!;
  assert.equal(intent.name, "Presença · Garagem · Sul");
  const translated = localizedDraft(intent, false, place, data.catalog[0], "en");
  assert.equal(translated.name, "Presence · Garagem · Sul");
  assert.deepEqual({ ...translated, name: intent.name }, intent);
  assert.equal(localizedDraft(translated, false, place, data.catalog[0], "pt-BR").name, intent.name);
  assert.equal(localizedDraft(intent, true, place, data.catalog[0], "en"), intent);
  assert.equal(localizedDraft(intent, false, undefined, data.catalog[0], "en"), intent);
});

test("the guided presence notice uses high priority when supported", () => {
  const data = guidedSnapshot();
  data.catalog.find(item => item.id === "core.record")!.fields!.push({
    name: "notice_priority", type: "select", title: {}, choices: [{ value: "high", title: {} }],
  });
  const draft = automaticDraft(data, "en", data.targets[1].id, { cameraId: "b", sourceId: "main" })!;
  assert.deepEqual(draft.consequence.parameters, { notice: "in_app", captures_enabled: false, notice_priority: "high" });
});


test("observation changes preserve the effective selection, target and schedule without granting consent", () => {
  const original = automaticDraft(snapshot, "en")!;
  const schedule = { enabled: false };
  original.consents = ["recognition"];
  original.condition = { categories: ["person"], resource_parameters: { private: true } };
  original.customizations = { categories: ["car"], schedule };
  const configuration = { ...snapshot.configuration, defaults: {
    [original.capability]: { categories: ["other"] }, gestures: { categories: ["person"] },
  } };
  const gestures = { ...snapshot.catalog[0], id: "gestures", fields: [{
    name: "categories", type: "multiple" as const, title: {}, default: ["person"],
    choices: [{ value: "person", title: {} }],
  }] };
  const initial = editableObservation(configuration, original, snapshot.catalog[0]);
  const next = changeObservation(initial, gestures);
  assert.deepEqual(next.scope, original.scope);
  assert.deepEqual(next.condition.schedule, schedule);
  assert.deepEqual(next.consents, []);
  assert.deepEqual(next.condition.resource_parameters, {});
  assert.deepEqual(categoryReview(next, gestures), { selected: ["car"], incompatible: ["car"], invalid: true });
  next.condition.categories = [];
  assert.deepEqual(effectiveCondition(configuration, next).categories, []);
  assert.ok(categoryReview(next, gestures).invalid);
  next.condition.categories = ["person"];
  assert.ok(!categoryReview(next, gestures).invalid);
  assert.deepEqual(effectiveCondition(configuration, next).categories, ["person"]);
  const place = snapshot.targets[1];
  const moved = changeObservation(initial, gestures, place);
  assert.deepEqual(moved.scope, place.scope);
  assert.deepEqual(moved.condition.categories, ["car"]);
  assert.equal(moved.condition.native_observation, null);
  assert.deepEqual(moved.condition.schedule, schedule);
  assert.deepEqual(original.customizations.categories, ["car"]);
  assert.deepEqual(original.consents, ["recognition"]);
});
