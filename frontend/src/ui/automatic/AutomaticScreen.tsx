import type { PipelineOperatorPanel } from "@toposync/plugin-api";
import React, { useEffect, useRef, useState } from "react";
import { fetchAutomatic, previewAutomatic, retryAutomaticProviders, saveAutomatic, useAutomaticInFlow } from "../../util/api";
import { isDesktop, readPreferences, type Preferences } from "../../util/desktopNotifications";
import { i18n } from "../../util/i18n";
import { compositionDisplayName } from "../../util/compositionName";
import {
  automaticDraft, canStartActivity, categoryReview, changeObservation, configureActivity, confirmedSource,
  editableObservation, effectiveCondition, effectivePhotoHours,
  isObserving, localizedDraft, matchingNotice, otherActivitiesResuming, placeLabel, replaceAutomaticIntent,
  replaceAutomaticResources, sameAutomaticTarget, sourceInScope,
} from "../../util/automatic";
import type {
  AutomaticActivity, AutomaticConfiguration, AutomaticField, AutomaticIntent, AutomaticIssue, AutomaticPreview,
  AutomaticSnapshot, AutomaticTarget, ConfirmedCamera, ManagedActivity,
} from "../../util/automatic";
import { AutomaticNotice } from "../notifications/AutomaticNotice";
import { automaticIssueMessage, automaticRetention, automaticSchedule, automaticText, AutomaticMessage } from "./messages";
import { navigate } from "../router";
import "./automatic.css";

type Props = {
  onOpenPanel: (id: string) => void;
  onOpenFlows: () => void;
  onOpenProcessingServers: () => void;
  onOpenNotices: (id: string) => void;
  onDirtyChange: (dirty: boolean) => void;
  operatorPanels: Record<string, PipelineOperatorPanel>;
  renderAutomaticPreparation?: (props: { issue: AutomaticIssue; onRefresh: () => void }) => React.ReactNode;
  areaPreview?: React.ReactNode;
  onStarted?: () => void;
};
type Editor = {
  intent: AutomaticIntent;
  configuration: AutomaticConfiguration;
  named: boolean;
  camera?: ConfirmedCamera;
  photosChosen?: boolean;
};
function observationEditor(snapshot: AutomaticSnapshot, intent: AutomaticIntent, named: boolean, camera?: ConfirmedCamera): Editor {
  const capability = snapshot.catalog.find(item => item.kind === "observation" && item.id === intent.capability);
  return { intent: editableObservation(snapshot.configuration, intent, capability), configuration: snapshot.configuration, named, camera };
}

type Review = { configuration: AutomaticConfiguration; preview: AutomaticPreview; intentId?: string; managedOnly: boolean };

function failureMessage(reason: unknown, fallback: AutomaticMessage): AutomaticMessage {
  const status = (reason as { status?: number })?.status;
  return status === 401 ? "signIn" : status === 403 ? "denied" : fallback;
}

function shortcut() {
  const params = new URLSearchParams(window.location.search);
  const target = params.get("automatic_target");
  const camera = params.has("automatic_camera") || params.has("automatic_source")
    ? { cameraId: params.get("automatic_camera") || "", sourceId: params.get("automatic_source") || "" } : undefined;
  return { target, camera };
}

function clearShortcut() {
  const location = new URL(window.location.href);
  if (!location.searchParams.has("automatic_target") && !location.searchParams.has("automatic_camera")
    && !location.searchParams.has("automatic_source")) return;
  for (const key of ["automatic_target", "automatic_camera", "automatic_source"]) location.searchParams.delete(key);
  window.history.replaceState(window.history.state, "", location.pathname + location.search + location.hash);
}

export function AutomaticScreen({ onOpenPanel, onOpenFlows, onOpenProcessingServers, onOpenNotices, onDirtyChange, operatorPanels, renderAutomaticPreparation, areaPreview, onStarted }: Props) {
  const { locale } = i18n.useI18n();
  const t = (key: AutomaticMessage, values?: Record<string, string>) => automaticText(locale, key, values);
  const title = (value: Record<string, string> | undefined, fallback: string) => value?.[locale] || value?.en || fallback;
  const [snapshot, setSnapshot] = useState<AutomaticSnapshot | null>(null);
  const [error, setError] = useState<AutomaticMessage | null>(null);
  const [busy, setBusy] = useState(false);
  const [invalidPanels, setInvalidPanels] = useState<string[]>([]);
  const [flowReview, setFlowReview] = useState<{ id: string; revision: string } | null>(null);
  const [reload, setReload] = useState({ retryProviders: false });
  const [providerCheck, setProviderCheck] = useState<"idle" | "checking" | "checked" | "failed">("idle");
  const providerStatus = useRef<HTMLParagraphElement>(null);
  const checkingProviders = providerCheck === "checking";
  const [choosing, setChoosing] = useState(false);
  const [editing, setEditing] = useState<Editor | null>(null);
  const [pendingReview, setReview] = useState<Review | null>(null);
  const [desktop, setDesktop] = useState<Preferences>();
  useEffect(() => {
    if (!isDesktop()) return;
    let active = true;
    const refresh = () => readPreferences().then(
      value => { if (active) setDesktop(value); },
      () => { if (active) setDesktop(undefined); },
    );
    void refresh();
    window.addEventListener("focus", refresh);
    return () => { active = false; window.removeEventListener("focus", refresh); };
  }, [pendingReview]);
  const [resumeConfirmed, setResumeConfirmed] = useState(false);
  const [startedAt, setStartedAt] = useState<Record<string, number>>({});
  const [existing, setExisting] = useState<string | null>(null);
  const [unconfirmed, setUnconfirmed] = useState<AutomaticConfiguration | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const returnRule = useRef(window.history.state?.automaticNoticeRule as string | undefined);
  const noticeButton = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!snapshot || !returnRule.current) return;
    noticeButton.current?.focus();
    returnRule.current = undefined;
    const { automaticNoticeRule, ...state } = window.history.state || {};
    window.history.replaceState(state, "");
  }, [snapshot]);
  const shortcutHandled = useRef(false);
  const [entry] = useState(shortcut);
  const dirty = Boolean(editing || pendingReview);
  const formId = React.useId();
  const request = useRef(false);
  const mounted = useRef(false);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useEffect(() => { setInvalidPanels([]); }, [editing?.intent.id]);
  useEffect(() => { onDirtyChange(dirty); return () => onDirtyChange(false); }, [dirty, onDirtyChange]);
  useEffect(() => {
    if (!dirty) return;
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ""; };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);

  useEffect(() => {
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const load = async (retryProviders = false) => {
      try {
        const next = retryProviders ? await retryAutomaticProviders(abort.signal) : await fetchAutomatic(abort.signal);
        if (abort.signal.aborted) return;
        if (retryProviders && snapshot && next.configuration.revision < snapshot.configuration.revision) {
          throw new Error("Stale Automatic snapshot");
        }
        if (!next.provider_errors?.length && providerStatus.current?.parentElement?.contains(document.activeElement)) {
          providerStatus.current.focus();
        }
        if (retryProviders) setProviderCheck("checked");
        setSnapshot(previous => !previous || next.configuration.revision >= previous.configuration.revision ? next : previous);
        setError(previous => previous === "loadError" || previous === "signIn" || previous === "denied" ? null : previous);
        if ((entry.target || entry.camera) && !shortcutHandled.current) {
          shortcutHandled.current = true;
          const intent = automaticDraft(next, locale, entry.target || undefined, entry.camera);
          const place = next.targets.find(item => item.id === entry.target);
          const found = entry.camera && place && matchingNotice(next, place, entry.camera);
          if (!intent || found || !entry.camera) clearShortcut();
          if (found) setExisting(found.id);
          else if (intent) setEditing(observationEditor(next, intent, false, entry.camera));
          else setError(entry.camera ? "cameraChanged" : "shortcutUnavailable");
        }
        timer = setTimeout(load, 3000);
      } catch (reason) {
        if (!abort.signal.aborted) {
          const failure = failureMessage(reason, "loadError");
          if (retryProviders) setProviderCheck(failure === "loadError" ? "failed" : "idle");
          if (!retryProviders || failure !== "loadError") {
            setError(previous => failure === "loadError" && previous ? previous : failure);
          }
          if (failure === "loadError") timer = setTimeout(load, 5000);
        }
      }
    };
    // A manual check supersedes the old poll. Only this first request may issue a POST.
    void load(reload.retryProviders);
    return () => { abort.abort(); clearTimeout(timer); };
  }, [reload]);
  useEffect(() => { heading.current?.focus(); }, [Boolean(editing), Boolean(pendingReview), choosing]);

  const run = async (action: () => Promise<void>) => {
    if (request.current || !mounted.current) return;
    request.current = true;
    setBusy(true); setError(null);
    try { await action(); }
    finally { request.current = false; setBusy(false); }
  };

  const refreshDraft = async (attempted?: AutomaticConfiguration) => {
    try {
      const current = await fetchAutomatic();
      setSnapshot(current);
      setUnconfirmed(null);
      setReview(null);
      // A creation may have succeeded even if the response never reached the browser.
      if (attempted && editing && !editing.configuration.intents.some(item => item.id === editing.intent.id)
        && current.configuration.intents.some(item => item.id === editing.intent.id)) {
        clearShortcut();
        setEditing(null); setExisting(editing.intent.id);
        return;
      }
      setEditing(previous => previous && { ...previous, configuration: current.configuration });
      setError("conflict");
    } catch {
      if (attempted) setUnconfirmed(attempted);
      setError(attempted ? "verifySave" : "loadError");
    }
  };

  const commit = (configuration: AutomaticConfiguration, preparations?: Record<string, string>, affected: string[] = []) => run(async () => {
    try {
      const saved = await saveAutomatic(configuration, configuration.revision, preparations);
      if (!mounted.current) return;
      clearShortcut();
      setSnapshot(previous => ({ ...previous!, ...saved }));
      setStartedAt(previous => {
        const next = { ...previous };
        for (const intent of saved.configuration.intents) {
          if (!saved.configuration.enabled || !intent.requested) delete next[intent.id];
          else if (affected.includes(intent.id) && saved.activation_started_at) next[intent.id] = saved.activation_started_at;
        }
        return next;
      });
      setEditing(null); setReview(null); setExisting(null); setReload({ retryProviders: false });
      if (editing?.camera && saved.configuration.enabled && saved.configuration.intents.some(intent =>
        intent.id === editing.intent.id && intent.requested && intent.consequence.parameters.notice === "in_app"
        && affected.includes(intent.id) && canStartActivity(saved.activities[intent.id]))) onStarted?.();
    } catch (reason) {
      const status = (reason as { status?: number })?.status;
      if (status === 409) await refreshDraft();
      else if (!status || status >= 500) await refreshDraft(configuration);
      else setError(failureMessage(reason, "saveError"));
    }
  });

  const prepare = (configuration: AutomaticConfiguration, intentId?: string, managedOnly = false) => run(async () => {
    setResumeConfirmed(false);
    try {
      const preview = await previewAutomatic(configuration, configuration.revision);
      setReview({ configuration, preview, intentId, managedOnly });
    } catch (reason) {
      if ((reason as { status?: number })?.status === 409) await refreshDraft();
      else { setReview(null); setError(failureMessage(reason, "previewError")); }
    }
  });
  const useInFlow = (intentId: string, productionRevision?: string) => run(async () => {
    if (!snapshot) return;
    try { await useAutomaticInFlow(intentId, snapshot.configuration.revision, productionRevision); setFlowReview(null); setReload({ retryProviders: false }); }
    catch (reason) { setError(failureMessage(reason, "saveError")); }
  });
  if (!snapshot || error === "signIn" || error === "denied") return <div lang={locale} role={error ? "alert" : "status"}>
    {t(error || "loading")}{error && <button className="chipButton" onClick={() => setReload({ retryProviders: false })}>{t("retry")}</button>}
  </div>;
  const { configuration, catalog, targets } = snapshot;
  const allRules = snapshot.managed || [];
  const managed = allRules.filter(rule => !rule.live_observation);
  const liveRules = allRules.filter(rule => rule.live_observation);
  const hasManaged = allRules.some(rule => rule.eligible);
  const liveEnabled = configuration.defaults["core.live_observation"]?.enabled === true;
  const liveCapability = catalog.find(item => item.live_observation);
  const detectorSetup = liveRules.find(rule => rule.preparation_issue)?.preparation_issue;
  const openCamera = (cameraId: string) => {
    if (!liveCapability) return;
    const panelId = liveCapability.extension_id;
    const query = new URLSearchParams({ panel: panelId, camera_id: cameraId, section: "mapping" });
    navigate(`/settings?${query}`);
    onOpenPanel(panelId);
  };
  const needsReview = allRules.some(rule => rule.reason === "source_preparation_changed" || rule.reason === "owner_review_required");
  const observations = catalog.filter(item => item.kind === "observation" && !item.managed_only);
  const consequences = catalog.filter(item => item.kind === "consequence" && !item.managed_only);
  const target = editing ? targets.find(item => sameAutomaticTarget(editing.intent.scope, item)) : undefined;
  const capability = observations.find(item => item.id === editing?.intent.capability);
  const draft = editing && localizedDraft(editing.intent, editing.named, target, capability, locale);
  const categories = draft && categoryReview(draft, capability);
  const invalidObservation = !!draft && (!capability?.available || !capability.scopes?.includes(draft.scope.kind)
    || categories?.invalid);
  const categoryLabel = (value: string) => title(observations.flatMap(item => item.fields || [])
    .filter(field => field.name === "categories").flatMap(field => field.choices || [])
    .find(choice => choice.value === value)?.title, value);
  // A language change only updates an untouched suggestion. The reviewed scope and consent stay intact.
  const review = pendingReview && draft && pendingReview.intentId === draft.id ? {
    ...pendingReview,
    configuration: replaceAutomaticIntent(pendingReview.configuration, { ...draft, requested: true }),
  } : pendingReview;
  const consequence = consequences.find(item => item.id === draft?.consequence.capability);
  const selectedSources = target?.sources.filter(source => draft && sourceInScope(draft.scope, source)) || [];
  const guided = editing?.camera;
  const invalidCamera = guided && (target?.id !== entry.target || !confirmedSource(selectedSources, guided));
  const locked = Boolean(unconfirmed) || busy || checkingProviders;
  const reviewBlocked = locked || invalidCamera || invalidObservation || invalidPanels.length > 0 || (!!guided && !editing.photosChosen);
  const missingProviders = snapshot.provider_errors?.length > 0;
  const providerReasons = new Set(snapshot.provider_errors?.map(id => snapshot.provider_error_reasons?.[id]));
  const update = (values: Partial<AutomaticIntent>) => {
    setEditing(current => current && { ...current, intent: { ...current.intent, ...values } });
    setReview(null);
  };
  const begin = (placeId: string) => {
    const intent = automaticDraft(snapshot, locale, placeId);
    if (!intent) { setError("unavailableChoice"); return; }
    setError(null); setReview(null); setChoosing(false);
    setEditing(observationEditor(snapshot, intent, false));
  };
  const choosePlace = (place: AutomaticTarget) => {
    const next = capability?.available && capability.scopes?.includes(place.scope.kind) ? capability : observations.find(item => item.available && item.scopes?.includes(place.scope.kind));
    if (!next) { setError("unavailableChoice"); return; }
    setError(null);
    if (draft) update(changeObservation(draft, next, place));
  };
  const renderFields = (fields: AutomaticField[] = [], values: Record<string, any>, change: (next: Record<string, any>) => void) => fields.map(field => {
    const value = values[field.name] ?? field.default;
    if (field.type === "boolean") return <label className="formChoice" key={field.name}><input type="checkbox" checked={value === true} onChange={event => change({ ...values, [field.name]: event.target.checked })} /> {title(field.title, field.name)}</label>;
    if (field.type === "select") return <label className="field" key={field.name}><span>{title(field.title, field.name)}</span><select className="input" required={field.required} value={value ?? ""} onChange={event => change({ ...values, [field.name]: event.target.value })}><option value="" disabled>—</option>{value && !field.choices?.some(choice => choice.value === value) && <option value={value} disabled>{String(value)} · {t("unavailable")}</option>}{field.choices?.map(choice => <option key={choice.value} value={choice.value}>{title(choice.title, choice.value)}</option>)}</select></label>;
    if (field.type === "multiple") return <fieldset className="formSection" key={field.name}><legend>{title(field.title, field.name)}</legend><div className="formChoices">{field.choices?.map(choice => <label className="formChoice" key={choice.value}><input type="checkbox" checked={Array.isArray(value) && value.includes(choice.value)} onChange={event => change({ ...values, [field.name]: event.target.checked ? [...(value || []), choice.value] : (value || []).filter((entry: string) => entry !== choice.value) })} /> {title(choice.title, choice.value)}</label>)}</div></fieldset>;
    return <label className="field" key={field.name}><span>{title(field.title, field.name)}</span><input className="input" type={field.type} required={field.required} min={field.minimum} max={field.maximum} step={field.type === "number" ? field.step ?? "any" : undefined} value={value ?? ""} onChange={event => change({ ...values, [field.name]: field.type === "number" ? event.target.valueAsNumber : event.target.value })} /></label>;
  });
  const renderOperator = (operator: string, config: Record<string, unknown>, change: (value: Record<string, unknown>) => void) => {
    const panel = operatorPanels[operator];
    if (!panel || !draft) return <p role="status">{t("preparationUnavailable")}</p>;
    return panel.render({ i18n, operatorId: operator, stepUid: draft.id, nodeId: draft.id,
      processingServerId: "local", cameraId: draft.scope.camera_ids[0], purpose: "automatic",
      observationCapability: draft.capability,
      sources: selectedSources,
      observationCategories: categories?.selected ?? [],
      onValidityChange: valid => setInvalidPanels(previous => previous.includes(operator) === !valid ? previous : valid ? previous.filter(item => item !== operator) : [...previous, operator]),
      config, showAdvanced: true, updateConfig: patch => change({ ...config, ...patch }), replaceConfig: change });
  };
  const observationSummary = (intent: AutomaticIntent) => {
    const observation = observations.find(item => item.id === intent.capability);
    const condition = effectiveCondition(configuration, intent);
    return <><dl>{[
      ...(observation?.fields || []).map(field => ({ field, values: condition })),
      ...(observation?.resource_fields || []).map(field => ({ field, values: condition.resource_parameters || {} })),
    ].map(({ field, values }) => {
      const value = values[field.name] ?? field.default;
      const label = (entry: unknown) => {
        const fallback = typeof entry === "number" ? entry.toLocaleString(locale)
          : typeof entry === "boolean" ? t(entry ? "yes" : "no") : String(entry ?? "—");
        return title(field.choices?.find(choice => choice.value === entry)?.title, fallback);
      };
      return <React.Fragment key={field.name}><dt>{title(field.title, field.name)}</dt><dd>{
        Array.isArray(value) ? new Intl.ListFormat(locale).format(value.map(label)) : label(value)
      }</dd></React.Fragment>;
    })}</dl>{observation?.resource_operator && operatorPanels[observation.resource_operator]?.renderSummary?.(condition.resource_parameters || {})}{observation?.configuration_panels?.map(panel => <React.Fragment key={panel.field}>{operatorPanels[panel.operator]?.renderSummary?.(condition[panel.field] || {})}</React.Fragment>)}</>;
  };
  const stateText = (state: string) => automaticText(locale, (['active', 'waiting', 'paused', 'blocked', 'unavailable', 'outside_schedule', 'preparing'].includes(state) ? state : 'unavailable') as AutomaticMessage);
  const managedCapabilities = catalog.filter(item => item.managed_only && item.kind === "observation"
    && managed.some(rule => rule.capability === item.id));
  const renderManaged = (rule: ManagedActivity, settings: AutomaticConfiguration, preview: boolean) => {
    const operator = catalog.find(item => item.id === rule.capability)?.managed_status_operator;
    const render = operator ? operatorPanels[operator]?.renderStatus : undefined;
    const stateLabel = stateText(rule.state);
    const name = rule.composition && typeof rule.camera_name === "string"
      ? [compositionDisplayName(rule.composition, locale), rule.camera_name].filter(Boolean).join(" · ")
      : rule.name;
    return <div key={rule.id} role="group" aria-label={name}>
      {render ? render({ ...rule, name, parameters: settings.defaults[rule.capability] || {},
        preview, automatic_enabled: settings.enabled, state_label: stateLabel })
        : <p><strong>{name}</strong> · {stateLabel}</p>}
      {!preview && Boolean(rule.notice_filter) && <button type="button" className="chipButton"
        ref={returnRule.current === rule.id ? noticeButton : undefined}
        onClick={() => onOpenNotices(rule.id)}>{t("notices")}</button>}
    </div>;
  };

  const setting = (place: AutomaticTarget) => t(place.scope.kind === "physical_area" ? "area" : place.scope.kind === "image_region" ? "region" : "whole");
  const placeName = (place?: AutomaticTarget) => place?.composition && place.area_name
    ? compositionDisplayName(place.composition, locale) + " · " + place.area_name : place?.name || t("unavailable");
  const selectPlace = (choose: (place: AutomaticTarget) => void) => <label className="field">
    <span>{t("where")}</span>
    <select className="input" required value={target?.id || ""} onChange={event => {
      const place = targets.find(item => item.id === event.target.value);
      if (place) choose(place);
    }}>
      <option value="" disabled>{t("choosePlace")}</option>
      {targets.map(place => <option key={place.id} value={place.id}>{placeName(place)} · {setting(place)}</option>)}
    </select>
  </label>;
  const scheduleLabel = (intent: AutomaticIntent) => automaticSchedule(locale, intent.condition.schedule);
  const photoRetention = (values: Record<string, unknown>) => automaticRetention(locale, "retention", effectivePhotoHours(values));
  const eventRetention = (values: Record<string, unknown>) => automaticRetention(locale, "eventRetention", Number(values.retention_days ?? 1) * 24);
  const summary = (intent: AutomaticIntent, activity?: AutomaticActivity) => {
    const place = targets.find(item => sameAutomaticTarget(intent.scope, item));
    const action = consequences.find(item => item.id === intent.consequence.capability);
    const observation = observations.find(item => item.id === intent.capability);
    const parameters = intent.consequence.parameters;
    const recording = intent.consequence.capability === "core.record";
    const notify = recording && parameters.notice === "in_app";
    const eligible = desktop?.enabled && (desktop.minimum_priority === "low"
      || parameters.notice_priority === "high"
      || (desktop.minimum_priority === "medium" && parameters.notice_priority !== "low"));
    const categories = effectiveCondition(configuration, intent).categories
      ?? observation?.fields?.find(field => field.name === "categories")?.default;
    const person = intent.capability === "vision.presence" && Array.isArray(categories)
      && categories.length === 1 && categories[0] === "person";
    return <div className="automaticSummary">
      {notify && person && place && intent.scope.kind === "physical_area"
        ? <strong>{t("guidedTitle", { place: placeLabel(place) })}</strong>
        : <strong>{title(observation?.title, intent.capability)} · {placeName(place)}</strong>}
      <p>{scheduleLabel(intent)}{activity?.sources.map(source => <React.Fragment key={source.camera_id}> · {source.camera_name}</React.Fragment>)}</p>
      {notify && person && intent.scope.kind === "physical_area" && <p>{t("scopeHint")}</p>}
      {recording ? <>
        <p>{notify ? t("notice") : parameters.notice === "simulated" ? t("simulated") : t("onlyRecord")}</p>
        {notify && <p>{t(parameters.notice_priority === "high" ? "highPriority" : parameters.notice_priority === "low" ? "lowPriority" : "mediumPriority")}</p>}
        {notify && desktop && <p>{t(eligible ? "desktopEnabled" : "desktopFiltered")}</p>}
        <p>{parameters.captures_enabled ? photoRetention(parameters) : t(notify ? "noPhotos" : "noImages")}</p>
        <p>{eventRetention(parameters)}</p>
      </> : <p>{title(action?.title, intent.consequence.capability)}</p>}
      {intent.consents.map(consent => <p key={consent}>{t(consent as AutomaticMessage)}</p>)}
    </div>;
  };
  const issueText = (activity?: AutomaticActivity) => t(automaticIssueMessage(activity?.reason, activity?.state));
  const diagnostic = (code: string) => <div>{t("diagnosticCode")} · <code translate="no">{code}</code></div>;
  const activityState = (intent: AutomaticIntent, activity?: AutomaticActivity) => {
    if (!intent.requested) return t("savedPaused");
    if (!configuration.enabled) return t("globallyPaused");
    if (!canStartActivity(activity)) return t("needsAttention");
    if (error !== "loadError" && isObserving(activity, snapshot.captured_at)) return t("observing");
    if (activity?.state === "waiting") {
      const sources = activity.diagnostics?.native_observation?.sources as Array<{ video?: string }> | undefined;
      if (sources?.length && sources.every(source => source.video !== "healthy")) return t("waitingForVideo");
    }
    return stateText(activity?.state || "unavailable");
  };
  const reviewed = review && !review.managedOnly ? review.configuration.intents.filter(intent =>
    review.intentId ? review.intentId === intent.id : intent.requested) : [];
  const resuming = review && !review.managedOnly
    ? otherActivitiesResuming(editing?.configuration || configuration, review.intentId) : [];
  const affected = [...new Set([...reviewed, ...resuming].map(intent => intent.id))];
  // Only approve provider rules shown during global activation or their own calibration review.
  const reviewedRules = review && (review.managedOnly || !configuration.enabled)
    ? review.preview.managed?.filter(rule => rule.show_in_review !== false) || [] : [];
  const reviewedIds = [...affected, ...reviewedRules.map(rule => rule.id)];
  const canBegin = !!review && !invalidCamera && !invalidObservation
    && (reviewed.length > 0 || (!review.intentId && reviewedRules.some(rule => rule.eligible)))
    && reviewed.every(intent => canStartActivity(review.preview.activities[intent.id]))
    && (!guided || confirmedSource(review.preview.activities[review.intentId!]?.sources || [], guided));
  const reviewStale = !!review && review.configuration.revision !== configuration.revision;
  const reviewedPreparations = (ids: string[]) => Object.fromEntries(
    Object.entries(review?.preview.preparations || {}).filter(([id]) => ids.includes(id)),
  );
  const destinations = (values: Record<string, any>) => draft && update({ consequence: { ...draft.consequence, parameters: values } });
  const parameters = draft?.consequence.parameters || {};
  const selectedActivity = existing && configuration.intents.find(item => item.id === existing);

  return <section lang={locale} aria-label={t("title")} className="automaticScreen formGrid">
    {error && <div role="alert" className="automaticIssue">
      <p>{t(error)}</p>
      {(unconfirmed || error === "loadError") && <button className="chipButton" disabled={busy || checkingProviders}
        onClick={() => unconfirmed ? void run(() => refreshDraft(unconfirmed)) : setReload({ retryProviders: false })}>{t("retry")}</button>}
    </div>}
    {(missingProviders || providerCheck !== "idle") && <div className={missingProviders ? "automaticIssue" : undefined}>
      <p role="status" ref={providerStatus} tabIndex={-1}>
        {!missingProviders ? t("providersRecovered") : t(providerCheck === "checked" ? "providersStillUnavailable" : "providers")}
      </p>
      {missingProviders && <>
        {providerReasons.has("invalid_descriptor") && <p>{t("invalidProvider")}</p>}
        {providerReasons.has("provider_unavailable") && <p>{t("unavailableProvider")}</p>}
        {providerCheck === "failed" && <p role="alert">{t("providerCheckFailed")}</p>}
        <button className="chipButton" type="button" aria-disabled={locked} onClick={() => {
          if (locked) return;
          setProviderCheck("checking");
          setReload({ retryProviders: true });
        }}>{t(checkingProviders ? "checkingProviders" : "retryProviders")}</button>
      </>}
    </div>}
    {invalidCamera && <p role="alert">{t("cameraChanged")}</p>}
    {invalidObservation && !review && (guided || !categories?.invalid) &&
      <p role="alert">{t(categories?.invalid ? "checkCategory" : "unavailableChoice")}</p>}
    {choosing && <div className="formSection">
      <h3 tabIndex={-1} ref={heading}>{t("add")}</h3>
      {selectPlace(place => begin(place.id))}
      <button type="button" className="chipButton" onClick={() => { setChoosing(false); setError(null); }}>{t("cancel")}</button>
    </div>}
    {editing && draft && !review && <form aria-labelledby={formId} aria-busy={busy} onSubmit={event => {
      event.preventDefault();
      if (reviewBlocked) return;
      void prepare(configureActivity(editing.configuration, draft, true), draft.id);
    }} className="formGrid">
      <h3 ref={heading} id={formId} tabIndex={-1}>{guided && target ? t("guidedTitle", { place: placeLabel(target) }) : t("edit")}</h3>
      {guided ? <>
        <div className="automaticGuide">
          {!invalidCamera && areaPreview}
          <div className="automaticSummary">
            <strong>{placeName(target)} · {selectedSources[0]?.camera_name || t("unavailable")}</strong>
            <p>{scheduleLabel(draft)}</p>
            <p>{t("scopeHint")}</p>
            <p>{t("framing")}</p>
            <details><summary>{t("details")}</summary><p>{t("continuous")}</p></details>
          </div>
        </div>
        <fieldset className="formSection" disabled={locked}>
          <legend>{t("notice")}</legend>
          <p>{t("localOnly")}</p>
          <div className="formChoices" role="radiogroup" aria-label={t("photos")} aria-required="true" aria-describedby={formId + "-photos"}>
            {([true, false] as const).map(save => <label key={String(save)} className="formChoice">
              <input type="radio" required name="photos" value={save ? "photos" : "text"}
                checked={!!editing.photosChosen && parameters.captures_enabled === save}
                onChange={() => { destinations({ ...parameters, captures_enabled: save }); setEditing(current => current && { ...current, photosChosen: true }); }} />
              {t(save ? "savePhotos" : "textOnly")}
            </label>)}
          </div>
          <p role="status" id={formId + "-photos"}>{editing.photosChosen
            ? parameters.captures_enabled ? photoRetention(parameters) : t("noPhotos")
            : automaticRetention(locale, "photoChoice", effectivePhotoHours(parameters))}</p>
          <p>{eventRetention(parameters)}</p>
        </fieldset>
      </> : <>
      <fieldset disabled={locked} className="formSection"><legend>{t("where")}</legend>
        {selectPlace(choosePlace)}
        {target && <fieldset className="formSection"><legend>{t("sources")}</legend>
          {target.sources.map(source => <label className="formChoice" key={source.camera_id}>
            <input type="checkbox" checked={sourceInScope(draft.scope, source)} onChange={event => {
              const scope = structuredClone(draft.scope);
              if (event.target.checked && scope.camera_ids.length && !scope.camera_ids.includes(source.camera_id)) scope.camera_ids.push(source.camera_id);
              scope.excluded_camera_ids = event.target.checked ? scope.excluded_camera_ids.filter(id => id !== source.camera_id)
                : [...new Set([...scope.excluded_camera_ids, source.camera_id])];
              update({ scope, consents: [] });
            }} /> {source.camera_name} · {source.source_name}
          </label>)}
          {!selectedSources.length && <p role="status">{t("noSources")}</p>}
        </fieldset>}
        {draft.scope.kind === "physical_area" && <p>{t("coverage")}</p>}
        {target?.scope_operator && renderOperator(target.scope_operator, draft.scope.region || {}, region => update({ scope: { ...draft.scope, region } }))}
        {capability?.configuration_panels?.filter(panel => selectedSources.length >= panel.minimum_sources || draft.condition[panel.field]).map(panel =>
          <details key={panel.operator} open={Boolean(draft.condition[panel.field]?.enabled) || selectedSources.length > 1}>
            <summary>{title(panel.title, t("prepareSources"))}</summary>
            {renderOperator(panel.operator, draft.condition[panel.field] || target?.preparations?.[panel.operator] || {}, value =>
              update({ condition: { ...draft.condition, [panel.field]: value }, consents: panel.field === "association" ? draft.consents.filter(consent => consent !== "recognition") : draft.consents }))}
          </details>)}
      </fieldset>
      <fieldset disabled={locked} className="formSection"><legend>{t("what")}</legend>
        <label className="field"><span>{t("what")}</span><select className="input" value={draft.capability} onChange={event => {
          const next = observations.find(item => item.id === event.target.value);
          if (next) update(changeObservation(draft, next));
        }}>{!capability && <option value={draft.capability} disabled>{draft.capability} · {t("unavailable")}</option>}{observations.filter(item => item.id === draft.capability || item.scopes?.includes(draft.scope.kind)).map(item => <option key={item.id} value={item.id} disabled={!item.available}>{title(item.title, item.id)}{!item.available ? ` · ${t("unavailable")}` : ""}</option>)}</select></label>
        {renderFields(capability?.fields, draft.condition, condition => update({
          condition, ...(condition.categories !== draft.condition.categories ? { consents: [] } : {}),
        }))}
        {categories?.invalid && <div role="alert" className="automaticIssue">
          <p>{t(categories.incompatible.length ? "incompatibleCategories" : "checkCategory")}</p>
          {categories.incompatible.map(value => <button key={value} type="button" className="chipButton"
            onClick={() => update({ condition: { ...draft.condition, categories: categories.selected.filter(item => item !== value) }, consents: [] })}>
            {t("removeCategory", { category: categoryLabel(value) })}
          </button>)}
        </div>}
        {(!!capability?.resource_fields?.length || capability?.resource_operator) && <details open><summary>{t("refinements")}</summary><p>{title(capability.resource_hint, "")}</p>{capability.resource_operator ? renderOperator(capability.resource_operator, draft.condition.resource_parameters || {}, resource_parameters => update(replaceAutomaticResources(draft, capability, resource_parameters))) : renderFields(capability.resource_fields, draft.condition.resource_parameters || {}, resource_parameters => update(replaceAutomaticResources(draft, capability, resource_parameters)))}</details>}
        {Object.keys(draft.customizations).length > 0 && <p>{t("customizations")}: {Object.keys(draft.customizations).join(", ")}</p>}
      </fieldset>
      <fieldset disabled={locked} className="formSection"><legend>{t("when")}</legend>
        <label className="field"><span>{t("when")}</span><select className="input" value={draft.condition.schedule ? "schedule" : "always"} onChange={event => update({ condition: { ...draft.condition, schedule: event.target.value === "always" ? null : { enabled: true, timezone: Intl.DateTimeFormat().resolvedOptions().timeZone, weekdays: ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], start_time: "08:00", end_time: "18:00" } } })}><option value="always">{t("always")}</option><option value="schedule">{t("schedule")}</option></select></label>
        {draft.condition.schedule && <><label className="field"><span>{t("timezone")}</span><input required className="input" value={draft.condition.schedule.timezone} onChange={event => update({ condition: { ...draft.condition, schedule: { ...draft.condition.schedule, timezone: event.target.value } } })} /></label><div className="formChoices">{(["start_time", "end_time"] as const).map((key, index) => <label className="field" key={key}><span>{t(index ? "end" : "start")}</span><input required className="input" type="time" value={draft.condition.schedule[key]} onChange={event => update({ condition: { ...draft.condition, schedule: { ...draft.condition.schedule, [key]: event.target.value } } })} /></label>)}</div><fieldset className="formSection"><legend>{t("weekdays")}</legend>{(["mon", "tue", "wed", "thu", "fri", "sat", "sun"] as const).map(day => <label className="formChoice" key={day}><input type="checkbox" checked={draft.condition.schedule.weekdays.includes(day)} onChange={event => update({ condition: { ...draft.condition, schedule: { ...draft.condition.schedule, weekdays: event.target.checked ? [...draft.condition.schedule.weekdays, day] : draft.condition.schedule.weekdays.filter((value: string) => value !== day) } } })} /> {t(day)}</label>)}</fieldset></>}
      </fieldset>
      <fieldset disabled={locked} className="formSection"><legend>{t("action")}</legend>
        <label className="field"><span>{t("action")}</span><select className="input" value={draft.consequence.capability} onChange={event => update({ consequence: { capability: event.target.value, parameters: {} }, consents: [] })}>{!consequence && <option value={draft.consequence.capability} disabled>{draft.consequence.capability} · {t("unavailable")}</option>}{consequences.map(item => <option key={item.id} value={item.id} disabled={!item.available}>{title(item.title, item.id)}</option>)}</select></label>
        {draft.consequence.capability === "core.record" ? <>
          {renderFields(consequence?.fields?.filter(field => field.name === "notice"), parameters, destinations)}
          {parameters.notice === "in_app" && renderFields(consequence?.fields?.filter(field => field.name === "notice_priority"), parameters, destinations)}
          <p>{t(parameters.notice === "in_app" ? "localOnly" : parameters.notice === "simulated" ? "simulated" : "onlyRecord")}</p>
          <label className="formChoice"><input type="checkbox" checked={parameters.captures_enabled === true}
            onChange={event => destinations({ ...parameters, captures_enabled: event.target.checked })} />{t("savePhotos")}</label>
          <p>{parameters.captures_enabled ? photoRetention(parameters) : t("noImages")}</p>
          <p>{eventRetention(parameters)}</p>
          <details><summary>{t("advanced")}</summary><div className="formGrid">
            {renderFields(consequence?.fields?.filter(field => field.name !== "notice" && field.name !== "captures_enabled"
              && (parameters.captures_enabled || !field.name.startsWith("capture_"))), parameters, destinations)}
          </div></details>
        </> : renderFields(consequence?.fields, parameters, destinations)}
        {[...new Set([...(capability?.required_consents || []), ...(consequence?.required_consents || [])])].map(consent =>
          <label className="formChoice" key={consent}><input type="checkbox" required checked={draft.consents.includes(consent)}
            onChange={event => update({ consents: event.target.checked ? [...draft.consents, consent] : draft.consents.filter(value => value !== consent) })} />
            {t(consent as AutomaticMessage)}</label>)}
      </fieldset>
      </>}
      <label className="field"><span>{t("name")}</span>
        <input className="input" required disabled={locked} maxLength={160} value={draft.name} onChange={event => {
          const name = event.target.value;
          setEditing(current => current && { ...current, named: true, intent: { ...current.intent, name } });
        }} />
      </label>
      <div className="formActions">
        <button className="primaryButton" type="submit" disabled={reviewBlocked}>
          {busy ? t("busy") : t("review")}
        </button>
        <button className="chipButton" type="button" disabled={locked} onClick={() => { clearShortcut(); setEditing(null); setError(null); }}>{t("cancel")}</button>
      </div>
    </form>}

    {review && <section aria-label={t("review")} aria-busy={busy} className="formSection automaticReview">
      <h3 ref={heading} tabIndex={-1}>{t(review.managedOnly ? "reviewSource" : "reviewTitle")}</h3>
      {reviewed.map(intent => {
        const activity = review.preview.activities[intent.id];
        const ready = canStartActivity(activity);
        const sameCamera = !guided || (!invalidCamera && confirmedSource(activity?.sources || [], guided));
        return <div className="formGrid" key={intent.id}>
          <div className="automaticGuide">
            {guided && sameCamera && areaPreview}
            {summary(intent, activity)}
          </div>
          {!sameCamera && <p role="alert">{t("cameraChanged")}</p>}
          {!ready && editing && <p role="status">{t("unavailableHint")}</p>}
          {ready && !reviewStale && activity.issues && sameCamera && <strong role="status">{t("ready")}</strong>}
          {!reviewStale && sameCamera && activity?.issues?.map(issue => <React.Fragment key={[issue.code, issue.operator, issue.processing_server_id, issue.model_id].join(":")}>
            {renderAutomaticPreparation?.({ issue, onRefresh: () => { void prepare(review.configuration, review.intentId, review.managedOnly); } })}
          </React.Fragment>)}
          {!ready && !activity?.issues?.length && <p role="status">{issueText(activity)}</p>}
          <details><summary>{t("details")}</summary>
            <p>{intent.name}</p>
            {observationSummary(intent)}
            {activity?.reason && diagnostic(activity.reason)}
            {activity?.issues?.map((issue, index) => <React.Fragment key={index}>{diagnostic(issue.code)}</React.Fragment>)}
          </details>
        </div>;
      })}
      {reviewedRules.map(rule => {
        const status = review.preview.activities[rule.id];
        return renderManaged({ ...rule, ...status, state: status?.state || "unavailable", reason: status?.reason ?? rule.reason },
          review.configuration, true);
      })}
      {!!resuming.length && <div className="automaticIssue">
        <strong>{t(resuming.length === 1 ? "resumeOne" : "resumeOthers")}</strong>
        <ul id={formId + "-resuming"}>{resuming.map(intent => <li key={intent.id}>{intent.name}</li>)}</ul>
        <label className="formChoice"><input type="checkbox" disabled={locked} checked={resumeConfirmed}
          aria-describedby={formId + "-resuming"} onChange={event => setResumeConfirmed(event.target.checked)} />
          {t(resuming.length === 1 ? "allowResumeOne" : "allowResume")}</label>
      </div>}
      {invalidObservation && <p role="alert">{t(categories?.invalid ? "checkCategory" : "unavailableChoice")}</p>}
      {reviewStale && <p role="alert">{t("conflict")}</p>}
      {editing && <p>{t("laterHint")}</p>}
      <div className="formActions">
        {reviewStale ? <button className="primaryButton" disabled={locked} onClick={() => void run(() => refreshDraft())}>{t("retry")}</button>
          : <button className="primaryButton" disabled={!canBegin || locked || (!!resuming.length && !resumeConfirmed)}
            onClick={() => void commit(review.configuration, reviewedPreparations(reviewedIds), affected)}>
            {t(review.managedOnly ? "confirm" : review.intentId ? "startActivity" : "enable")}
          </button>}
        {editing && draft && <button className="chipButton" disabled={locked || reviewStale || invalidObservation} onClick={() =>
          void commit(configureActivity(editing.configuration, draft, false), reviewedPreparations([draft.id]))}>
          {t("saveLater")}
        </button>}
        <button className="chipButton" disabled={locked} onClick={() => { setReview(null); setError(null); }}>{editing ? t("back") : t("cancel")}</button>
      </div>
    </section>}

    {!dirty && !choosing && <>
      <div className="formSection">
        <strong>{t(configuration.enabled ? "automaticOn" : "globallyPaused")}
          {configuration.enabled && !targets.some(place => place.scope.kind === "camera") && <> · {t("awaitingCameras")}</>}
        </strong>
        {liveCapability && <>
          <label className="formChoice">
            <input type="checkbox" checked={liveEnabled} disabled={locked}
              onChange={event => void commit({ ...configuration, defaults: {
                ...configuration.defaults, "core.live_observation": { enabled: event.target.checked },
              } })} />
            {t("liveDetection")}
          </label>
          <p>{t("liveHint")}</p>
        </>}
        {liveRules.filter(rule => !rule.composition_id).map(rule => {
          const views = liveRules.filter(view => view.camera_id === rule.camera_id && view.composition_id);
          const last = rule.live?.last_detection_at;
          const active = configuration.enabled && rule.state === "active" && !error;
          const cameraId = rule.camera_id;
          return <div className="automaticLiveCamera" key={rule.id} role="group" aria-label={rule.name}>
            <div>
              <strong>{rule.name}</strong> · {!configuration.enabled ? t("paused") : active ? t("detecting")
                : error ? t("unavailable") : issueText(rule)}
              {active && last && <span> · {t("lastDetection", { time: new Date(last * 1000).toLocaleTimeString(locale) })}</span>}
              {views.map(view => <div key={view.id}>
                {view.composition && compositionDisplayName(view.composition, locale)} · {
                  !configuration.enabled ? t("paused") : error ? t("unavailable") :
                  view.state === "active" ? t("mapped") : issueText(view)}
              </div>)}
            </div>
            {!views.length && rule.eligible && liveCapability && cameraId && <button type="button" className="chipButton" disabled={locked}
              onClick={() => openCamera(cameraId)}>
              {t("mapCamera")}
            </button>}
          </div>;
        })}
        {detectorSetup && renderAutomaticPreparation?.({
          issue: detectorSetup,
          onRefresh: () => setReload({ retryProviders: true }),
        })}
        {detectorSetup &&
          <button className="chipButton" disabled={locked} onClick={onOpenProcessingServers}>{t("processingServers")}</button>}
        {needsReview && <button className="chipButton" disabled={locked}
          onClick={() => void prepare(configuration, undefined, true)}>{t("reviewSource")}</button>}
      </div>
      {selectedActivity && <p role="status">{t("shown")}</p>}
      {configuration.intents.slice().sort((left, right) => Number(right.id === existing) - Number(left.id === existing)).map(intent => {
        const activity = snapshot.activities[intent.id];
        const flow = snapshot.manual_flows?.["manual_" + intent.id];
        const observation = observations.find(item => item.id === intent.capability);
        const place = targets.find(item => sameAutomaticTarget(intent.scope, item));
        const waiting = intent.requested && configuration.enabled && !canStartActivity(activity);
        return <article className="card formGrid" key={intent.id}>
          <h3>{intent.name}</h3>
          <strong role="status">{activityState(intent, activity)}</strong>
          {waiting && <p>{issueText(activity)}</p>}
          {activity?.diagnostics_unavailable && <p role="status">{t("diagnosticsUnavailable")}</p>}
          {intent.consequence.capability === "core.record" && intent.consequence.parameters.notice === "in_app" &&
            <AutomaticNotice intent={intent} activity={activity} startedAt={startedAt[intent.id]}
              observing={error !== "loadError" && isObserving(activity, snapshot.captured_at)} place={place ? placeLabel(place) : intent.name} />}
          <div className="formActions">
            <button className="chipButton" disabled={locked}
              onClick={() => setEditing(observationEditor(snapshot, intent, true))}>{t("edit")}</button>
            {intent.requested && configuration.enabled
              ? <button className="chipButton" disabled={locked}
                  onClick={() => void commit(replaceAutomaticIntent(configuration, { ...intent, requested: false }))}>
                  {waiting ? t("cancelStart") : t("pauseActivity")}
                </button>
              : <button className="chipButton" disabled={locked}
                  onClick={() => {
                    const editor = observationEditor(snapshot, intent, true);
                    setEditing(editor);
                    if (observation?.available && observation.scopes?.includes(intent.scope.kind)
                      && !categoryReview(editor.intent, observation).invalid) {
                      void prepare(configureActivity(configuration, editor.intent, true), intent.id);
                    }
                  }}>{t("resumeActivity")}</button>}
          </div>
          <p>{t("pauseResult")}</p>
          <details><summary>{t("details")}</summary>
            {summary(intent, activity)}
            {observationSummary(intent)}
            {observation?.configuration_panels?.map(panel => activity?.diagnostics?.[panel.field] && <React.Fragment key={panel.field}>
              {operatorPanels[panel.operator]?.renderStatus?.(activity.diagnostics[panel.field])}
            </React.Fragment>)}
            {activity?.reason && diagnostic(activity.reason)}
          </details>
          <details><summary>{t("manualOptions")}</summary>
          <p>{t("manualFlowHint")}</p>{flow ? <div><p>{t("manualFlow")}: {stateText(flow.state)} <button className="chipButton" onClick={onOpenFlows}>{t("flows")}</button></p>{flow.production_revision && (flowReview?.id === intent.id ? <div role="group" aria-label={t("reviewFlow")}><p>{t("reviewFlowHint")}</p>
      <p>{title(observation?.title, intent.capability)} · {placeName(place)}</p>
      {observationSummary(intent)}<button className="chipButton" disabled={locked} onClick={() => void useInFlow(intent.id, flowReview.revision)}>{t("acceptFlow")}</button> <button className="chipButton" disabled={locked} onClick={() => setFlowReview(null)}>{t("cancel")}</button></div> : <button className="chipButton" disabled={locked} onClick={() => setFlowReview({ id: intent.id, revision: flow.production_revision! })}>{t("reviewFlow")}</button>)}{flow.reason && <details><summary>{t("details")}</summary><code>{flow.reason}</code></details>}</div> : <button className="chipButton" disabled={locked || activity?.state === "blocked" || activity?.state === "unavailable"} onClick={() => void useInFlow(intent.id)}>{t("useInFlow")}</button>}
          </details>
        </article>;
      })}
      <div className="formActions">
        <button className={configuration.intents.length || hasManaged ? "chipButton" : "primaryButton"} disabled={locked || !targets.length}
          onClick={() => { setChoosing(true); setError(null); }}>{t("add")}</button>
        <button className="chipButton" disabled={locked} onClick={() => {
          const next = { ...configuration, enabled: !configuration.enabled };
          if (next.enabled && (hasManaged || configuration.intents.some(intent => intent.requested))) void prepare(next);
          else void commit(next);
        }}>{configuration.enabled ? t("pause") : t("enable")}</button>
      </div>
      {managed.length > 0 && <details ref={node => { if (node && returnRule.current) node.open = true; }}><summary>{managedCapabilities.length === 1
        ? title(managedCapabilities[0].title, managedCapabilities[0].id) : t("managedActivities")}</summary>
        {managed.map(rule => renderManaged(rule, configuration, false))}
        {managed.some(rule => rule.action === "processing_servers") && <button className="chipButton" disabled={locked} onClick={onOpenProcessingServers}>{t("processingServers")}</button>}
        {managedCapabilities.map(item =>
          <fieldset disabled={locked} key={item.id} aria-label={title(item.title, item.id)}>
            {managedCapabilities.length > 1 && <legend>{title(item.title, item.id)}</legend>}
            {(item.fields || []).filter(field => field.type === "boolean").map(field => <label key={field.name} className="formChoice">
              <input type="checkbox" checked={Boolean(configuration.defaults[item.id]?.[field.name] ?? field.default)}
                onChange={event => void commit({...configuration, defaults: {...configuration.defaults,
                  [item.id]: {...configuration.defaults[item.id], [field.name]: event.target.checked}}})} />
              {title(field.title, field.name)}
            </label>)}
          </fieldset>)}
      </details>}
      <details><summary>{t("manualOptions")}</summary>
        <p>{t("pauseHint")}</p><button className="chipButton" onClick={onOpenFlows}>{t("flows")}</button>
      </details>
      <details><summary>{t("privacy")}</summary><p>{t("blockHint")}</p>
        {targets.filter(item => item.scope.kind === "camera").map(place => {
          const id = place.scope.camera_ids[0];
          const blocked = configuration.blocked_camera_ids.includes(id);
          return <p key={place.id}>{place.name} <button className="chipButton" disabled={locked}
            onClick={() => void commit({ ...configuration, blocked_camera_ids: blocked
              ? configuration.blocked_camera_ids.filter(value => value !== id) : [...configuration.blocked_camera_ids, id] })}>
            {blocked ? t("unblock") : t("block")}</button></p>;
        })}
      </details>
    </>}
  </section>;
}
