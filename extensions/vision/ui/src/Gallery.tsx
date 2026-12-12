import React, { useEffect, useId, useRef, useState } from "react";
import type { HostI18n, HostUi, Notification } from "@toposync/plugin-api";
import { changed, photoUrl, read, write, type AlbumOrder, type GalleryData, type Identity, type Observation, type Occurrence, type Operation, type Species } from "./api";
import { styles } from "./styles";

type Translate = (key: string, params?: Record<string, unknown>) => string;
function useText(i18n: HostI18n): Translate {
  const { t } = i18n.useI18n();
  return (key, params) => t(`ext.vision.identity.${params?.count === 1 && ["selection", "selectedRecords", "references", "visits"].includes(key) ? `${key}One` : key}`, params);
}
const portraitEvent = "toposync:identity-portrait-changed";
const portraitChanged = () => window.dispatchEvent(new Event(portraitEvent));
function useRevision(includePortrait = false) {
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const update = () => setRevision(value => value + 1);
    window.addEventListener("toposync:identity-gallery-changed", update);
    if (includePortrait) window.addEventListener(portraitEvent, update);
    return () => {
      window.removeEventListener("toposync:identity-gallery-changed", update);
      window.removeEventListener(portraitEvent, update);
    };
  }, [includePortrait]);
  return revision;
}
// Keep the draft mounted while the returning window rechecks its private data.
function notificationWindowActive() {
  return !document.hidden && document.hasFocus();
}
function useIdentityAccess() {
  const [version, setVersion] = useState<number | null>(null);
  useEffect(() => {
    let generation = 0;
    let active = false;
    const leave = () => { active = false; setVersion(null); };
    const resume = () => {
      if (!active && notificationWindowActive()) { active = true; setVersion(++generation); }
    };
    const visibility = () => { if (notificationWindowActive()) resume(); else leave(); };
    window.addEventListener("blur", leave);
    window.addEventListener("pagehide", leave);
    window.addEventListener("focus", resume);
    window.addEventListener("pageshow", resume);
    document.addEventListener("visibilitychange", visibility);
    visibility();
    return () => {
      window.removeEventListener("blur", leave);
      window.removeEventListener("pagehide", leave);
      window.removeEventListener("focus", resume);
      window.removeEventListener("pageshow", resume);
      document.removeEventListener("visibilitychange", visibility);
    };
  }, []);
  return version;
}
const occurrencePollingIntervalMs = 2000;
const occurrencePollingWindowMs = 60_000;

function temporaryReadFailure(cause: unknown) {
  const status = (cause as { status?: number })?.status;
  return status === undefined || status === 0 || status >= 500;
}
function useLoad<T>(path: string | null, refreshKey = "", occurrenceDeadline = 0, accessVersion: number | null = 0) {
  const revision = useRevision(true);
  const [validated, setValidated] = useState(0);
  const earlyRetryPath = useRef<string | null>(null);
  const [state, setState] = useState<{ data?: T; path?: string; loading: boolean; waiting?: boolean; temporary?: boolean; error: boolean }>({ loading: true, error: false });
  useEffect(() => {
    if (accessVersion === null) return;
    if (path === null) { setState({ loading: false, error: false }); return; }
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    setState((previous) => ({ data: previous.path === path ? previous.data : undefined, path, loading: true, error: false }));
    const load = async () => {
      try {
        const data = await read<T>(path, controller.signal);
        if (!controller.signal.aborted) {
          setValidated(accessVersion);
          setState({ data, path, loading: false, error: false });
          if ((data as { closed?: boolean }).closed === false && Date.now() < occurrenceDeadline && document.visibilityState === "visible") {
            timer = setTimeout(() => { void load(); }, Math.min(occurrencePollingIntervalMs, occurrenceDeadline - Date.now()));
          }
        }
      } catch (cause) {
        if (controller.signal.aborted) return;
        const status = (cause as { status?: number })?.status;
        // A recent occurrence can reach notifications before the recognition branch.
        // Access errors stop immediately and clear previously visible identity data.
        if (status === 404 && Date.now() < occurrenceDeadline && document.visibilityState === "visible") {
          setState({ path, loading: false, waiting: true, error: false });
          const remaining = occurrenceDeadline - Date.now();
          // Publication and recognition run in parallel. Give a just-published visit one early retry.
          const justPublished = remaining >= occurrencePollingWindowMs - occurrencePollingIntervalMs;
          const early = justPublished && earlyRetryPath.current !== path;
          if (early) earlyRetryPath.current = path;
          const interval = early ? 250 : occurrencePollingIntervalMs;
          timer = setTimeout(() => { void load(); }, Math.min(interval, remaining));
        } else setState({ path, loading: false, error: true, temporary: temporaryReadFailure(cause) });
      }
    };
    void load();
    return () => { controller.abort(); if (timer) clearTimeout(timer); };
  }, [path, revision, refreshKey, occurrenceDeadline, accessVersion]);
  return { ...state, checkingAccess: path !== null && Boolean(state.data) && validated !== accessVersion };
}
function occurrenceDeadline(notification: Notification): number {
  const timestamp = Date.parse(notification.updatedAt ?? notification.createdAt ?? "");
  return Number.isFinite(timestamp) ? timestamp + occurrencePollingWindowMs : 0;
}
type PhotoPage = { observations: Observation[]; revision: number; next_cursor: string | null };
function usePhotos(path: string | null, accessVersion: number | null = 0, retry = 0) {
  const revision = useRevision();
  const [validated, setValidated] = useState(0);
  const [state, setState] = useState<{ data?: PhotoPage; path?: string; loading: boolean; temporary?: boolean; error: boolean }>({ loading: false, error: false });
  const pageWindow = useRef({ path, count: 1 });
  const operation = useRef<AbortController>();
  const locked = useRef(false);
  useEffect(() => {
    operation.current?.abort(); locked.current = false;
    if (accessVersion === null) return;
    if (path === null) { setState({ loading: false, error: false }); return; }
    const controller = new AbortController(); operation.current = controller;
    setState((previous) => ({ data: previous.path === path ? previous.data : undefined, path, loading: true, error: false }));
    if (pageWindow.current.path !== path) pageWindow.current = { path, count: 1 };
    const reload = async () => {
      const data = await read<PhotoPage>(path, controller.signal);
      let pages = 1;
      while (!controller.signal.aborted && pages < pageWindow.current.count && data.next_cursor) {
        const next = await read<PhotoPage>(`${path}&cursor=${encodeURIComponent(data.next_cursor)}`, controller.signal);
        if (next.revision !== data.revision) throw new Error("gallery revision changed");
        data.observations.push(...next.observations);
        data.next_cursor = next.next_cursor;
        pages++;
      }
      if (!controller.signal.aborted) {
        pageWindow.current.count = pages;
        setValidated(accessVersion);
        setState({ data, path, loading: false, error: false });
      }
    };
    void reload().catch(cause => { if (!controller.signal.aborted) setState({ path, loading: false, error: true, temporary: temporaryReadFailure(cause) }); });
    return () => operation.current?.abort();
  }, [path, revision, accessVersion, retry]);
  const more = async () => {
    const cursor = state.data?.next_cursor;
    if (!path || !cursor || state.loading || locked.current) return;
    locked.current = true;
    const controller = new AbortController(); operation.current = controller;
    setState((previous) => ({ ...previous, loading: true, error: false }));
    try {
      const data = await read<PhotoPage>(`${path}&cursor=${encodeURIComponent(cursor)}`, controller.signal);
      if (!controller.signal.aborted) {
        pageWindow.current.count++;
        setState((previous) => ({ path, loading: false, error: false, data: { ...data, observations: [...(previous.data?.observations || []), ...data.observations] } }));
      }
    } catch (cause) {
      if (!controller.signal.aborted) {
        const status = (cause as { status?: number })?.status;
        // Revoked access must clear cached photos/cursors before a later retry.
        setState((previous) => status === 401 || status === 403
          ? { path, loading: false, error: true }
          : { ...previous, loading: false, error: true, temporary: temporaryReadFailure(cause) });
      }
    }
    finally { if (operation.current === controller) locked.current = false; }
  };
  return { ...state, more, checkingAccess: path !== null && Boolean(state.data) && validated !== accessVersion };
}
function useMutation() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const locked = useRef(false);
  const retryKey = useRef<{ signature: string; key: string }>();
  const run = async (path: string, body: Record<string, unknown>, method = "POST", onSaved = changed): Promise<boolean> => {
    if (locked.current) return false;
    locked.current = true; setBusy(true); setError("");
    try {
      let payload = body;
      if (path === "/curation") {
        const signature = JSON.stringify([path, method, body]);
        if (retryKey.current?.signature !== signature) {
          const key = crypto.randomUUID?.() ?? Array.from(crypto.getRandomValues(new Uint8Array(16)),
            byte => byte.toString(16).padStart(2, "0")).join("");
          retryKey.current = { signature, key };
        }
        payload = { ...body, request_key: retryKey.current.key };
      }
      await write(path, payload, method);
      retryKey.current = undefined; onSaved(); return true;
    } catch (cause) {
      const status = (cause as { status?: number })?.status;
      if (status === 401 || status === 403) changed();
      const text = String(cause);
      if (status === 409 && text.includes("suggestion changed;")) setError("suggestionWithdrawn");
      else if (path === "/curation" && temporaryReadFailure(cause)) setError("checkSaved");
      else setError(status === 409 || text.includes("revision") || text.includes("changed") ? "conflict" : "error");
      return false;
    } finally { locked.current = false; setBusy(false); }
  };
  return { busy, error, run, reload: () => { setError(""); changed(); } };
}
function ErrorMessage({ t, message = "error", onRetry = changed, retryButton }: { t: Translate; message?: string; onRetry?: () => void; retryButton?: React.Ref<HTMLButtonElement> }) {
  return <div className="identityError" role="alert"><p>{t(message)}</p><button type="button" className="chipButton" ref={retryButton} onClick={onRetry}>{t("retry")}</button></div>;
}
type RetentionPreview = { enabled: boolean; revision: number; eligible_observations: number; eligible_references: number; eligible_history: number; eligible_occurrences: number; maintenance_error: string | null };
function Retention({ t }: { t: Translate }) {
  const heading = useRef<HTMLElement>(null);
  const [open, setOpen] = useState(false);
  const [acknowledged, setAcknowledged] = useState(false);
  const preview = useLoad<RetentionPreview>(open ? "/retention-preview" : null);
  const { busy, error, run } = useMutation();
  const data = preview.data;
  useEffect(() => { setAcknowledged(false); }, [data?.revision, open]);
  return <details open={open} onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary ref={heading}>{t("retention")}</summary>
    {open && (preview.error ? <ErrorMessage t={t} /> : !data ? <p role="status">{t("loading")}</p> : <div className="identityForm">
      <p role="status">{t(data.enabled ? "retentionActive" : "retentionInactive")}</p>
      <p>{t("retentionPeriods")}</p><p className="identityMuted">{t("retentionEffect")}</p>
      <p>{t("retentionImpact", { photos: data.eligible_observations, references: data.eligible_references, history: data.eligible_history, visits: data.eligible_occurrences })}</p>
      {data.maintenance_error && <p role="alert">{t("retentionFailure")}</p>}
      {!data.enabled && <label><input type="checkbox" checked={acknowledged} disabled={busy || preview.loading} onChange={(event) => setAcknowledged(event.target.checked)} />{t("retentionConsent")}</label>}
      {error && <ErrorMessage t={t} message={error} />}
      <div className="identityActions"><button type="button" className="chipButton" disabled={busy || preview.loading || (!data.enabled && !acknowledged)} onClick={() => { void run("/retention", { enabled: !data.enabled, expected_revision: data.revision }, "PUT").then((saved) => { if (saved) heading.current?.focus(); }); }}>{t(busy ? "saving" : data.enabled ? "retentionDisable" : "retentionEnable")}</button></div>
    </div>)}
  </details>;
}
function Photo({ observation, portrait = false, full = false, t, onAvailability }: { observation: Pick<Observation,"id" | "has_image">; portrait?: boolean; full?: boolean; t: Translate; onAvailability?: (loaded: boolean) => void }) {
  const [framing, setFraming] = useState<"close" | "wide">("wide");
  const [failedId, setFailedId] = useState<string | null>(null);
  if (observation.has_image === false || failedId === observation.id) return <span className="identityMuted">{t("photoUnavailable")}</span>;
  return <img className={full ? "identityFullPhoto" : portrait ? "identityPortrait" : "identityPhoto"} src={photoUrl(observation.id)} alt={t("photo")} loading="lazy" referrerPolicy="no-referrer" data-framing={framing} onLoad={event => {
    const { naturalWidth, naturalHeight } = event.currentTarget;
    const ratio = naturalWidth / naturalHeight;
    setFraming(ratio >= 0.64 && ratio <= 1.15 ? "close" : "wide");
    onAvailability?.(true);
  }} onError={() => { setFailedId(observation.id); onAvailability?.(false); }} />;
}
function GalleryPhotoButton({ observation, index, t, onInspect, onAvailability }: {
  observation: Observation; index: number; t: Translate; onInspect: (button: HTMLButtonElement) => void;
  onAvailability?: (id: string, loaded: boolean) => void;
}) {
  const [attempt, setAttempt] = useState(0);
  const [failed, setFailed] = useState(false);
  const { id, has_image: hasImage } = observation;
  React.useLayoutEffect(() => () => onAvailability?.(id, false), [id, hasImage, onAvailability]);
  const retry = failed && hasImage !== false;
  return <button type="button" className="identityPhotoButton" disabled={hasImage === false}
    aria-label={t(retry ? "retryPhoto" : "viewPhotoNumber", { index })} onClick={event => {
      if (retry) { setFailed(false); setAttempt(value => value + 1); }
      else onInspect(event.currentTarget);
    }}>
    <Photo key={attempt} observation={observation} t={t} onAvailability={loaded => {
      setFailed(!loaded);
      onAvailability?.(id, loaded);
    }} />
    {retry && <span>{t("retryPhoto", { index })}</span>}
  </button>;
}
function ReferencePhoto({ observation, index, approved, selected, onSelect, onInspect, purpose, onAvailability, t }: {
  observation: Observation; index: number; approved: boolean; selected: boolean; purpose?: string; onAvailability: (id: string, available: boolean) => void; onSelect: (selected: boolean) => void; onInspect: (button: HTMLButtonElement) => void; t: Translate;
}) {
  const [loaded, setLoaded] = useState<boolean | null>(null);
  const [attempt, setAttempt] = useState(0);
  const retry = useRef<HTMLButtonElement>(null);
  const checkbox = useRef<HTMLInputElement>(null);
  const returnFocus = useRef(false);
  React.useLayoutEffect(() => {
    if (loaded && returnFocus.current && checkbox.current) {
      const target = checkbox.current.disabled ? checkbox.current.closest("label") : checkbox.current;
      target?.focus();
    }
    returnFocus.current = false;
  }, [loaded]);
  React.useEffect(() => () => onAvailability(observation.id, false), [observation.id, onAvailability]);
  const label = !approved && purpose ? purpose : t(approved ? "approvedPhoto" : "usePhoto", { index });
  return <div className="identityReferencePhoto">
    <label tabIndex={-1}>
      <Photo key={attempt} observation={observation} t={t} onAvailability={(available) => {
        returnFocus.current = available && retry.current === document.activeElement;
        setLoaded(available);
        onAvailability(observation.id, available);
        if (!available && selected) onSelect(false);
      }} />
      <span><input ref={checkbox} type="checkbox" aria-label={label} disabled={approved || !loaded} checked={approved || selected} onChange={(event) => onSelect(event.target.checked)} />{label}</span>
    </label>
    {loaded === false && <p className="identityMuted">{t("referenceUnavailable")}</p>}
    {loaded && <button type="button" className="chipButton" onClick={event => onInspect(event.currentTarget)}>{t("viewPhotoNumber", { index })}</button>}
    {(loaded === false || (attempt > 0 && loaded === null)) && <button ref={retry} type="button" className="chipButton" aria-disabled={loaded === null}
      onClick={() => { if (loaded === false) { setLoaded(null); setAttempt(value => value + 1); } }}>{t("retryPhoto", { index })}</button>}
  </div>;
}
function GroupReviewPhoto({ observation, checked, onSelect, t }: {
  observation: Observation; checked: boolean; onSelect: (checked: boolean) => void; t: Translate;
}) {
  const [loaded, setLoaded] = useState(false);
  return <>
    <Photo observation={observation} full t={t} onAvailability={setLoaded} />
    <label><input type="checkbox" disabled={!observation.editable || (!loaded && !checked)} checked={checked}
      onChange={event => onSelect(event.target.checked)} />{t("selectForIdentification")}</label>
  </>;
}
function ProfilePhoto({ observation, profile, writable, busy, t, onChoose }: {
  observation: Observation; profile: Identity; writable: boolean; busy: boolean; t: Translate;
  onChoose: (id: string | null) => void;
}) {
  const [loaded, setLoaded] = useState(false);
  const selected = profile.portrait_selected && profile.representative_id === observation.id;
  return <>
    <Photo observation={observation} full t={t} onAvailability={setLoaded} />
    {writable && observation.editable && observation.confirmed && observation.identity_id === profile.id &&
      <button type="button" className="chipButton" aria-disabled={busy || (!selected && !loaded)}
        onClick={() => { if (!busy && (selected || loaded)) onChoose(selected ? null : observation.id); }}>{t(selected ? "automaticProfilePhoto" : "useProfilePhoto")}</button>}
  </>;
}
function PhotoInspector({ observation, navigation, t, onClose, children }: {
  observation: Pick<Observation, "id">; t: Translate; onClose: () => void;
  navigation?: { photos: Observation[]; select: (id: string) => void }; children?: React.ReactNode;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => { heading.current?.focus(); }, []);
  const index = navigation?.photos.findIndex(item => item.id === observation.id) ?? -1;
  const multiple = Boolean(navigation && index >= 0 && navigation.photos.length > 1);
  const navigationFocused = useRef(false);
  React.useLayoutEffect(() => {
    if (!multiple && navigationFocused.current && document.activeElement === document.body) heading.current?.focus();
    if (!multiple) navigationFocused.current = false;
  }, [multiple]);
  const previous = navigation?.photos[index - 1];
  const next = navigation?.photos[index + 1];
  return <section className="identityInspector" aria-label={t("photo")}>
    <div className="identityToolbar"><h3 tabIndex={-1} ref={heading} aria-live="polite">{multiple && navigation
      ? t("visitPhotoPosition", { index: index + 1, total: navigation.photos.length }) : t("photo")}</h3>
      <button type="button" className="chipButton" onClick={onClose}>{t("backToPhotos")}</button></div>
    {children ?? <Photo key={observation.id} observation={observation} full t={t} />}
    {multiple && navigation && <div className="identityActions" onFocus={() => { navigationFocused.current = true; }}
      onBlur={event => { if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) navigationFocused.current = false; }}>
      <button type="button" className="chipButton" aria-disabled={!previous} onClick={() => previous && navigation.select(previous.id)}>{t("previousPhoto")}</button>
      <button type="button" className="chipButton" aria-disabled={!next} onClick={() => next && navigation.select(next.id)}>{t("nextPhoto")}</button>
    </div>}
  </section>;
}
function ComparePhotos({ profile, label, observations, photoNumber, t, fallback, expanded = false }: {
  expanded?: boolean; profile?: Identity; label?: string; observations: Observation[]; photoNumber: (item: Observation) => number; t: Translate; fallback: React.RefObject<HTMLHeadingElement>;
}) {
  const portrait = profile?.representative_id;
  const photos = observations.filter(item => item.has_image === true && item.id !== portrait);
  const comparable = Boolean(portrait && photos.length);
  const multiple = photos.length > 1;
  const [open, setOpen] = useState(false);
  const [photoId, setPhotoId] = useState("");
  const focused = useRef(false);
  const container = useRef<HTMLDivElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const groupId = useId();
  React.useLayoutEffect(() => {
    setOpen(expanded);
    setPhotoId("");
    if (focused.current && (document.activeElement === document.body || container.current?.contains(document.activeElement))) {
      (button.current ?? fallback.current)?.focus();
    }
  }, [profile?.id, portrait, comparable, fallback, expanded]);
  React.useLayoutEffect(() => {
    if (!multiple && focused.current && document.activeElement === document.body) button.current?.focus();
  }, [multiple]);
  if (!comparable || !portrait) return null;
  const photo = photos.find(item => item.id === photoId) ?? photos[0];
  return <div ref={container} onFocus={() => { focused.current = true; }}
    onBlur={event => { if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) focused.current = false; }}>
    <button type="button" ref={button} className="chipButton" aria-expanded={open} aria-controls={groupId}
      onClick={() => setOpen(value => !value)}>{t("comparePhotos")}</button>
    <div id={groupId} hidden={!open}>{open && <>
      <div className="identityComparison">
        <figure><figcaption>{t("selectedPhoto")}</figcaption><Photo key={photo.id} observation={photo} full t={t} /></figure>
        <figure><figcaption>{t("profilePhotoOf", { name: label })}</figcaption><Photo key={portrait} observation={{ id: portrait }} full t={t} /></figure>
      </div>
      {multiple && <label className="identityField">{t("photoToCompare")}
        <select value={photo.id} onChange={event => setPhotoId(event.target.value)}>
          {photos.map(item => <option key={item.id} value={item.id}>{t("photoNumber", { index: photoNumber(item) })}</option>)}
        </select></label>}
    </>}</div>
  </div>;
}
function profileLabels(profiles: Identity[], t: Translate, namesakeKey = "namesake") {
  const groups = new Map<string, Identity[]>();
  for (const profile of profiles) {
    const group = groups.get(profile.name);
    if (group) group.push(profile); else groups.set(profile.name, [profile]);
  }
  const labels = new Map<string, string>();
  for (const [name, peers] of groups) peers.forEach((profile, index) => {
    labels.set(profile.id, peers.length === 1 ? name : t(namesakeKey, {
      name, index: index + 1, total: peers.length, references: t("references", { count: profile.references }),
    }));
  });
  return labels;
}
function normalizeSearchName(value: string) {
  return value.toLowerCase().normalize("NFD").replace(/\p{Mn}/gu, "");
}
type ReviewedSelection = { revision: number; observationIds: string[]; suggestedIdentity?: string };
function reviewedSelection(revision: number, observations: Observation[]): ReviewedSelection {
  return { revision, observationIds: observations.map(item => item.id).sort() };
}
type EditorResume = {
  mode: string; identity: string; query: string; name: string; referenceIds: string[]; revision: number;
  scope: string;
};
function Editor({ species, observations, identities, revision, t, onClose, initialIdentity = "", resume, reviewed, candidateLabels, selectPhotos = false, startEmpty = false }: { resume?: React.MutableRefObject<EditorResume | null>; selectPhotos?: boolean; startEmpty?: boolean; candidateLabels?: Map<string, string>; reviewed?: ReviewedSelection; species: Species; observations: Observation[]; identities: Identity[]; revision: number; t: Translate; onClose: (saved?: boolean, references?: number) => void; initialIdentity?: string }) {
  const available = identities.filter((item) => item.species === species);
  const labels = profileLabels(available, t);
  for (const [id, label] of candidateLabels ?? []) labels.set(id, label);
  // Only restore a local draft after the exact editable selection and identity choices were reauthorized.
  const scope = resume ? JSON.stringify([observations.map(item => [item.id, item.editable, item.eligible, item.has_image]), available.map(item => item.id)]) : "";
  const savedDraft = resume?.current?.revision === revision && resume.current.scope === scope ? resume.current : null;
  const [mode, setMode] = useState(savedDraft?.mode ?? (available.length ? "existing" : "new"));
  const [identity, setIdentity] = useState(savedDraft?.identity ?? initialIdentity);
  const [query, setQuery] = useState(savedDraft?.query ?? "");
  const modeName = useId();
  const choiceName = useId();
  const searchName = normalizeSearchName(query.trim());
  const matching = available.filter((item) => normalizeSearchName(item.name).includes(searchName));
  const [name, setName] = useState(savedDraft?.name ?? "");
  const [referenceIds, setReferenceIds] = useState<string[]>(savedDraft?.referenceIds ?? []);
  const [inspectedId, setInspectedId] = useState<string | null>(null);
  const inspectButton = useRef<HTMLButtonElement | null>(null);
  const [selectedIds, setSelectedIds] = useState(() => startEmpty ? [] : observations.map(item => item.id));
  const numbers = new Map<string, number>();
  let photos = 0, records = 0;
  for (const item of observations) numbers.set(item.id, item.has_image === false ? ++records : ++photos);
  const photoNumber = (item: Observation) => numbers.get(item.id)!;
  const selected = selectPhotos ? observations.filter(item => selectedIds.includes(item.id)) : observations;
  const eligible = selected.filter(item => item.eligible && item.has_image !== false);
  const inspected = eligible.find(item => item.id === inspectedId);
  const referenceSummary = useRef<HTMLElement>(null);
  const [referencesOpen, setReferencesOpen] = useState(Boolean(savedDraft?.referenceIds.length));
  const [availableReferences, setAvailableReferences] = useState<string[]>([]);
  const previewFocused = useRef(false);
  const { observationIds } = reviewedSelection(revision, observations);
  const [draft] = useState<ReviewedSelection>(() => reviewed ?? { revision, observationIds });
  React.useLayoutEffect(() => {
    if (resume) resume.current = { mode, identity, query, name, referenceIds, revision: draft.revision, scope };
  }, [resume, mode, identity, query, name, referenceIds, draft.revision, scope]);
  const trackReference = React.useCallback((id: string, available: boolean) => {
    setAvailableReferences(previous => previous.includes(id) === available ? previous
      : available ? [...previous, id] : previous.filter(item => item !== id));
  }, []);
  const confirmingSuggestion = mode === "existing" && identity === draft.suggestedIdentity;
  const suggestionWithdrawn = confirmingSuggestion && !candidateLabels?.has(identity);
  const stale = suggestionWithdrawn || referenceIds.some(id => !eligible.some(item => item.id === id))
    || revision !== draft.revision || observationIds.length !== draft.observationIds.length
    || observationIds.some((id, index) => id !== draft.observationIds[index]);
  const canSave = !stale && referenceIds.every(id => availableReferences.includes(id)) && selected.length > 0 && (mode === "new" ? Boolean(name.trim()) : matching.some((item) => item.id === identity));
  const { busy, error, run } = useMutation();
  const title = useRef<HTMLHeadingElement>(null);
  React.useLayoutEffect(() => { title.current?.focus(); }, []);
  React.useLayoutEffect(() => {
    if (!inspectedId || inspected) return;
    setInspectedId(null);
    if (previewFocused.current && document.activeElement === document.body) {
      (referenceSummary.current ?? title.current)?.focus();
    }
    previewFocused.current = false;
  }, [inspectedId, inspected]);
  return <form className="identityForm" onSubmit={(event) => {
    event.preventDefault();
    if (!canSave || busy || error === "checkSaved") return;
    void run("/curation", {
      action: "identify", expected_revision: draft.revision,
      values: {
        species, photos_only: true,
        observation_ids: selectPhotos ? selected.map(item => item.id).sort() : draft.observationIds,
        ...(confirmingSuggestion ? { require_current_suggestion: true } : {}),
        ...(mode === "new" ? { name: name.trim() } : { identity_id: identity }),
        reference_observation_ids: referenceIds,
      },
    }).then(saved => { if (saved) onClose(true, referenceIds.length); });
  }}>
    <h3 tabIndex={-1} ref={title}>{t("who")}</h3><p className="identityMuted">{t(selected.some(item => item.has_image === false) ? "selectedRecords" : "selection", { count: selected.length })}</p>
    <fieldset disabled={busy}>
      {selectPhotos && <details className="identityGroupDetails" open={startEmpty || undefined}>
        <summary>{t("chooseVisitPhotos")}</summary>
        <div className="identityGrid">{observations.map(item => {
          const index = photoNumber(item);
          const checked = selectedIds.includes(item.id);
          const label = t(item.has_image === false ? "selectRecord" : "selectPhoto", { index });
          const confirmed = item.confirmed ? available.find(profile => profile.id === item.identity_id) : undefined;
          return <label key={item.id} className={`identityTile ${checked ? "isSelected" : ""}`}>
            <Photo observation={item} portrait t={t} />
            <span><input type="checkbox" aria-label={label} checked={checked} onChange={event => {
              if (event.target.checked) setSelectedIds(ids => [...ids, item.id]);
              else {
                setSelectedIds(ids => ids.filter(id => id !== item.id));
                setReferenceIds(ids => ids.filter(id => id !== item.id));
              }
            }} />{t(item.has_image === false ? "recordNumber" : "photoNumber", { index })}</span>
            {confirmed && <span>{labels.get(confirmed.id)}</span>}
          </label>;
        })}</div>
      </details>}
      {available.length > 0 && <label><input type="radio" name={modeName} checked={mode === "existing"} onChange={() => { setMode("existing"); setReferenceIds([]); }} />{t("existing")}</label>}
      {mode === "existing" && <>
        <label className="identityField">{t("search")}<input type="search" value={query} onChange={(event) => setQuery(event.target.value)} autoComplete="off"
          onKeyDown={event => {
            if (event.key !== "Escape") return;
            event.stopPropagation();
            if (event.nativeEvent.isComposing) return;
            event.preventDefault();
            if (query) setQuery("");
            else onClose();
          }} /></label>
        <div className="identityChoices" role="group" aria-label={t("choose")}>
          {matching.map((item) => <label className={`identityChoice ${identity === item.id ? "isSelected" : ""}`} key={item.id}>
            <input type="radio" name={choiceName} value={item.id} aria-label={labels.get(item.id)} checked={identity === item.id} onChange={() => { setIdentity(item.id); setReferenceIds([]); }} />
            {item.representative_id && <Photo observation={{ id: item.representative_id }} portrait t={t} />}
            <span className="identityName">{labels.get(item.id)}</span>
          </label>)}
          {!matching.length && <p className="identityMuted">{t("noMatches")}</p>}
        </div>
      </>}
      <ComparePhotos expanded={Boolean(initialIdentity)} profile={mode === "existing" && !stale ? matching.find(item => item.id === identity) : undefined}
        label={labels.get(identity)} observations={selected} photoNumber={photoNumber} t={t} fallback={title} />
      <label><input type="radio" name={modeName} checked={mode === "new"} onChange={() => { setMode("new"); setReferenceIds([]); }} />{t("create")}</label>
      {mode === "new" && <label className="identityField">{t("name")}<input maxLength={120} required value={name} onChange={(event) => setName(event.target.value)} autoComplete="off" /></label>}
      {eligible.length > 0 && <details className="identityGroupDetails" key={mode} open={mode === "new" || referencesOpen} onToggle={event => setReferencesOpen(event.currentTarget.open)}>
        <summary ref={referenceSummary}>{t("reference")}{referenceIds.length > 0 && ` (${referenceIds.length})`}</summary>
        <p className="identityMuted">{t("referenceHelp")}</p>
        {inspected && <div onFocus={() => { previewFocused.current = true; }}
          onBlur={event => { if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) previewFocused.current = false; }}>
          <PhotoInspector key={inspected.id} observation={inspected} t={t} onClose={() => {
            setInspectedId(null);
            inspectButton.current?.focus();
          }} />
        </div>}
        <div className="identityGrid">{eligible.map(item => <ReferencePhoto key={item.id} observation={item} index={photoNumber(item)}
          onAvailability={trackReference} purpose={mode === "new" && eligible.length === 1 ? t(name.trim() ? "teachNamedPhoto" : "teachPhoto", { name: name.trim() }) : undefined}
          approved={mode === "existing" && item.reference && item.identity_id === identity} selected={referenceIds.includes(item.id)} t={t}
          onInspect={button => { inspectButton.current = button; setInspectedId(item.id); }}
          onSelect={(selected) => setReferenceIds(ids => selected ? [...ids, item.id] : ids.filter(id => id !== item.id))} />)}</div>
      </details>}
      {selected.some(item => !item.eligible || item.has_image === false) && <p className="identityMuted">{t("referenceUnavailable")}</p>}
      {stale ? <ErrorMessage t={t} message={suggestionWithdrawn ? "suggestionWithdrawn" : "conflict"} onRetry={() => { onClose(); changed(); }} /> : error && <ErrorMessage t={t} message={error} onRetry={() => { if (error === "checkSaved") onClose(); changed(); }} />}
      <div className="identityActions"><button className="chipButton" type="button" onClick={() => onClose()}>{t("cancel")}</button><button className="primaryButton" type="submit" disabled={!canSave || error === "checkSaved"}>{t(busy ? "saving" : "save")}</button></div>
    </fieldset>
  </form>;
}
export function occurrenceId(notification: Notification): string | null {
  const payload = notification.payload as { data?: { recognition?: { occurrence_id?: unknown } }; recognition?: { occurrence_id?: unknown } } | undefined;
  const value = payload?.data?.recognition?.occurrence_id ?? payload?.recognition?.occurrence_id;
  return typeof value === "string" && value.length > 0 ? value : null;
}
type GroupMember = { recognition_occurrence_id: string; category: Species };
function notificationSubject(notification: Notification) {
  const payload = notification.payload as { subject?: { type?: unknown; members?: unknown }; data?: { subject?: { type?: unknown; members?: unknown } } } | undefined;
  return payload?.data?.subject ?? payload?.subject;
}
function groupMembers(notification: Notification): GroupMember[] {
  const subject = notificationSubject(notification);
  if (subject?.type !== "group_event" || !Array.isArray(subject.members)) return [];
  const seen = new Set<string>();
  return subject.members.filter((member): member is GroupMember => {
    if (!member || typeof member !== "object" || typeof member.recognition_occurrence_id !== "string" || !member.recognition_occurrence_id || member.recognition_occurrence_id.length > 512 || !["person", "cat", "dog"].includes(member.category) || seen.has(member.recognition_occurrence_id)) return false;
    seen.add(member.recognition_occurrence_id); return true;
  });
}
export function supportsRecognition(notification: Notification): boolean {
  return occurrenceId(notification) !== null || groupMembers(notification).length > 0;
}
function visitPhoto(visit: Occurrence | null | undefined) {
  return visit?.observations.find(item => item.has_image !== false);
}
function matchesGroupMember(visit: Occurrence, member: GroupMember) {
  return visit.id === member.recognition_occurrence_id && visit.species === member.category;
}
function MemberChoice({ member, selected, choose, t, index, notification, ui }: { notification: Notification; ui?: HostUi; member: GroupMember; selected: boolean; choose: () => void; t: Translate; index: number }) {
  const access = useIdentityAccess();
  const visit = useLoad<Occurrence>(`/occurrences/${encodeURIComponent(member.recognition_occurrence_id)}`, notification.updatedAt ?? "", occurrenceDeadline(notification), access);
  const detail = visit.data && matchesGroupMember(visit.data, member) ? visit.data : undefined;
  const unavailable = visit.error || Boolean(visit.data && !detail);
  const name = detail?.identities.find(item => item.id === detail.decision.identity_id)?.name;
  const photo = visitPhoto(detail);
  return <><button type="button" className={`identityTile ${selected ? "isSelected" : ""}`} aria-pressed={selected} disabled={!detail || visit.checkingAccess} onClick={choose}>
    {!visit.checkingAccess && photo && <Photo observation={photo} t={t} />}
    <span className="identityName">{(!visit.checkingAccess && name) || `${t(member.category)} ${index + 1}`}</span>
    {visit.loading && !visit.data && <span>{t("loading")}</span>}
    {visit.waiting && <span>{t("pending")}</span>}
    {unavailable && <span>{t("memberUnavailable")}</span>}
  </button>
    {selected && detail && <div className="identityMemberDetail">
      <VisitDetails notification={notification} ui={ui} t={t} visit={visit} access={access} />
    </div>}
  </>;
}
function NotificationIdentitySummary({ notification, occurrence }: { notification: Notification; occurrence: string }) {
  const access = useIdentityAccess();
  const visit = useLoad<{ name: string | null; closed: boolean }>(
    `/occurrences/${encodeURIComponent(occurrence)}/summary`, notification.updatedAt ?? "", occurrenceDeadline(notification), access
  );
  return visit.data?.name && !visit.checkingAccess ? <span className="notificationCardDesc">{visit.data.name}</span> : null;
}
function GroupSummary({ notification, t }: { notification: Notification; t: Translate }) {
  const access = useIdentityAccess();
  const visit = useLoad<{ names: string[]; remaining: Partial<Record<Species, number>>; closed: boolean }>(
    `/notifications/${encodeURIComponent(notification.id)}/group-summary`, notification.updatedAt ?? "", occurrenceDeadline(notification), access
  );
  if (!visit.data || visit.checkingAccess || access === null) return null;
  const labels = [...visit.data.names];
  for (const species of ["person", "cat", "dog"] as const) {
    const count = visit.data.remaining[species];
    if (count) labels.push(t(`unidentified_${species}${count === 1 ? "One" : ""}`, { count }));
  }
  return <span className="notificationCardDesc">{labels.join(" · ")}</span>;
}
export function NotificationIdentity({ notification, i18n, ui, summary = false }: { notification: Notification; i18n: HostI18n; ui?: HostUi; summary?: boolean }) {
  const t = useText(i18n);
  const members = groupMembers(notification);
  const [selected, setSelected] = useState<string | null>(null);
  const [page, setPage] = useState(0);
  const groupHeading = useRef<HTMLHeadingElement>(null);
  const individual = notificationSubject(notification)?.type === "group_event" ? null : occurrenceId(notification);
  if (individual && summary) return <NotificationIdentitySummary key={individual} occurrence={individual} notification={notification} />;
  if (individual) return <IndividualIdentity key={individual} notification={notification} i18n={i18n} ui={ui} />;
  if (!members.length) return null;
  if (summary) return <GroupSummary key={JSON.stringify([notification.id, notification.updatedAt, members])} notification={notification} t={t} />;
  const currentPage = Math.min(page, Math.floor((members.length - 1) / 12));
  const start = currentPage * 12;
  const visible = members.slice(start, start + 12);
  const changePage = (next: number) => { setSelected(null); setPage(next); groupHeading.current?.focus(); };
  return <section className="identityGallery" aria-label={t("groupMembers")}><style>{styles}</style>
    <h3 ref={groupHeading} tabIndex={-1}>{t("groupMembers")}</h3><p className="identityMuted">{t("groupHelp")}</p>
    <div className="identityGrid">{visible.map((member, index) => <MemberChoice key={member.recognition_occurrence_id} member={member} notification={notification} ui={ui} selected={member.recognition_occurrence_id === selected} choose={() => setSelected(member.recognition_occurrence_id)} t={t} index={start + index} />)}</div>
    {members.length > 12 && <div className="identityActions"><button type="button" className="chipButton" disabled={start === 0} onClick={() => changePage(currentPage - 1)}>{t("previousMembers")}</button><button type="button" className="chipButton" disabled={start + 12 >= members.length} onClick={() => changePage(currentPage + 1)}>{t("nextMembers")}</button></div>}
  </section>;
}
function IndividualIdentity({ notification, i18n, ui }: { notification: Notification; i18n: HostI18n; ui?: HostUi }) {
  const t = useText(i18n);
  const key = occurrenceId(notification);
  const access = useIdentityAccess();
  const visit = useLoad<Occurrence>(key ? `/occurrences/${encodeURIComponent(key)}` : null, notification.updatedAt ?? "", occurrenceDeadline(notification), access);
  return <VisitDetails notification={notification} t={t} ui={ui} visit={visit} access={access} />;
}
// A new editing session must obtain its own authorized gallery before accepting input.
function VisitEditor({ access, ...props }: Omit<React.ComponentProps<typeof Editor>, "identities"> & { access: number | null }) {
  const gallery = useLoad<GalleryData>("", "", 0, access);
  if (gallery.error) return <ErrorMessage t={props.t} />;
  if (!gallery.data) return <p role="status">{props.t("loading")}</p>;
  return <div hidden={access === null || gallery.checkingAccess}><Editor {...props} identities={gallery.data.identities} /></div>;
}
function VisitDetails({ notification, t, ui, visit, access }: {
  notification: Notification; t: Translate; ui?: HostUi; visit: ReturnType<typeof useLoad<Occurrence>>; access: number | null;
}) {
  const [editing, setEditing] = useState<ReviewedSelection | null>(null);
  const chosenCandidate = useRef("");
  const choiceButton = useRef<HTMLButtonElement>(null);
  const [inspecting, setInspecting] = useState<string | null>(null);
  const photoButton = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!inspecting || visit.data?.observations.some(item => item.id === inspecting && item.has_image !== false)) return;
    setInspecting(null);
    if (document.activeElement === document.body || document.activeElement?.closest(".identityInspector")) {
      requestAnimationFrame(() => (photoButton.current ?? button.current)?.focus());
    }
  }, [inspecting, visit.data]);
  const button = useRef<HTMLButtonElement>(null);
  const retryButton = useRef<HTMLButtonElement>(null);
  const { busy, error, run, reload } = useMutation();
  const edit = (candidate = "") => {
    if (!visit.data) return;
    chosenCandidate.current = candidate;
    setEditing({ ...reviewedSelection(visit.data.revision, visit.data.observations), suggestedIdentity: candidate || undefined });
  };
  const [savedReferences, setSavedReferences] = useState<number>();
  const returnFocus = useRef<"action" | "choice">();
  React.useLayoutEffect(() => {
    if (editing || !returnFocus.current) return;
    const destination = returnFocus.current === "choice" ? choiceButton.current ?? button.current : button.current;
    if (destination) { destination.focus(); returnFocus.current = undefined; }
  });
  const close = (saved = false, references?: number) => {
    if (saved) setSavedReferences(references);
    returnFocus.current = saved ? "action" : "choice";
    setEditing(null);
  };
  const current = visit.data?.identities.find((item) => item.id === visit.data?.decision.identity_id);
  const [photosOpen, setPhotosOpen] = useState(false);
  const photos = usePhotos(photosOpen && current ? `/observations?identity_id=${encodeURIComponent(current.id)}` : null, access);
  if (visit.loading && !visit.data) return <p role="status">{t("loading")}</p>;
  if (visit.waiting) return <section className="identityGallery"><p role="status">{t("pending")}</p><button type="button" className="chipButton" onClick={changed}>{t("retry")}</button></section>;
  if (visit.error) return <section className="identityGallery"><ErrorMessage t={t} /></section>;
  if (!visit.data) return null;
  const detail = visit.data;
  const visitPhotos = detail.observations.filter(item => item.has_image === true);
  const photo = visitPhotos[0] ?? visitPhoto(detail);
  const inspectedPhoto = detail.observations.find(item => item.id === inspecting && item.has_image !== false);
  const checkingAccess = visit.checkingAccess || photos.checkingAccess;
  const writable = detail.editable;
  const candidates = detail.decision.candidate_ids.flatMap(id => detail.identities.filter(item => item.id === id));
  const labels = profileLabels(candidates, t, "namesakeSuggestion");
  let heading: string = detail.decision.status;
  if (heading === "suggested") heading = `suggested_${detail.species}`;
  if (heading === "unobservable" && detail.decision.reason === "sampling") heading = "lastFrameUnidentified";
  if (heading === "unobservable" && detail.closed && visitPhotos.some(item => item.eligible)) heading = "unidentifiedAtClose";
  if (detail.decision.reason === "multiple_identities") heading = "multiple_identities";
  if (detail.decision.reason === "partially_reviewed") {
    heading = detail.observations.some(item => !item.confirmed) ? "partially_reviewed" : "reviewedPhotosOnly";
  }
  return <section className="identityGallery" style={checkingAccess ? { display: "none" } : undefined} aria-label={t("title")}><style>{styles}</style>
    <div className="identityToolbar">{photo && <button type="button" className="identityPhotoButton identityVisitPhotos" aria-label={visitPhotos.length > 1
      ? t("viewVisitPhotos", { count: visitPhotos.length }) : t("viewPhoto")} ref={photoButton} onClick={() => setInspecting(photo.id)}>
      <Photo observation={photo} portrait t={t} />
      {visitPhotos.length > 1 && <span>{t("visitPhotoCount", { count: visitPhotos.length })}</span>}
    </button>}<div><h3>{current?.name || t(heading)}</h3>{current && <p className="identityMuted">{t(["confirmed", "confirmed_photos"].includes(detail.decision.reason) ? "identifiedBadge" : "automaticAssociation")}</p>}{detail.decision.reason === "calibration_required" && <p className="identityMuted">{t("calibration_required")}</p>}</div></div>
    {inspectedPhoto && <PhotoInspector observation={inspectedPhoto} navigation={{ photos: visitPhotos, select: setInspecting }} t={t} onClose={() => { setInspecting(null); requestAnimationFrame(() => photoButton.current?.focus()); }} />}
    {savedReferences !== undefined && !editing && <p role="status">{t(savedReferences ? "identifiedWithReference" : "identifiedOnly", { count: savedReferences })}</p>}
    {error && <ErrorMessage t={t} message={error} retryButton={retryButton} onRetry={() => {
      reload();
      requestAnimationFrame(() => button.current?.focus());
    }} />}
    {!writable && detail.observations.length > 0 && <p className="identityMuted">{t("readOnly")}</p>}
    {editing && writable ? <VisitEditor access={access}
      reviewed={editing} selectPhotos={editing.observationIds.length > 1}
      startEmpty={editing.observationIds.length > 1 && ["identity_conflict", "partially_reviewed", "multiple_identities"].includes(detail.decision.reason)}
      candidateLabels={labels} species={detail.species} observations={detail.observations}
      revision={detail.revision} t={t} onClose={close} initialIdentity={chosenCandidate.current || current?.id} /> : <>
      {candidates.length > 0 && <div className="identitySuggestions">
        <p className="identityMuted">{t("suggestions")}</p>
        {candidates.map(item => {
          const label = labels.get(item.id)!;
          const content = <>{item.representative_id && <Photo observation={{ id: item.representative_id }} portrait t={t} />}<span className="identityName">{label}</span></>;
          return <div className="identityToolbar" key={item.id}>
            {writable ? <>
              <button type="button" className="chipButton identityCandidate" ref={chosenCandidate.current === item.id ? choiceButton : undefined}
                aria-label={t("chooseCandidate", { name: label })} disabled={busy} onClick={() => edit(item.id)}>{content}</button>
              <button type="button" className="chipButton" aria-label={t("rejectCandidate", { name: label })} disabled={busy} onClick={event => {
                const trigger = event.currentTarget;
                void run("/curation", { action: "reject", expected_revision: detail.revision, values: { identity_id: item.id, require_current_suggestion: true,
                  observation_ids: detail.observations.map(sample => sample.id) } }).then(saved => requestAnimationFrame(() => {
                  if (document.activeElement === trigger || document.activeElement === document.body) (saved ? button.current : retryButton.current)?.focus();
                }));
              }}>{t("dismiss")}</button>
            </> : <div className="identityCandidate">{content}</div>}
          </div>;
        })}
      </div>}
      {detail.observations.length > 0 && <div className="identityActions"><button className="chipButton" type="button" ref={button} disabled={!writable || busy} onClick={() => edit()}>{t(current ? "correct" : candidates.length ? "chooseOther" : "identify")}</button></div>}
      {current && <>
        {ui?.openNotificationHistory && <button className="chipButton" type="button" onClick={() => ui.openNotificationHistory!({ id: "com.toposync.vision.identities", value: `recognized:${current.id}` }, notification.id)}>{t("viewEvents")}</button>}
        <details open={photosOpen} onToggle={event => setPhotosOpen(event.currentTarget.open)}><summary>{t("associatedPhotos")}</summary>
          {photosOpen && (photos.error ? <ErrorMessage t={t} /> : photos.loading && !photos.data ? <p role="status">{t("loading")}</p> : <>
            <div className="identityGrid">{photos.data?.observations.map(photo => <div className="identityTile" key={photo.id}><Photo observation={photo} t={t} /><span>{t(photo.reference ? "referenceBadge" : photo.confirmed ? "identifiedBadge" : "review")}</span></div>)}</div>
            {!photos.data?.observations.length && <p>{t("missing")}</p>}
            {photos.data?.next_cursor && <button className="chipButton" type="button" disabled={photos.loading} onClick={() => void photos.more()}>{t("morePhotos")}</button>}
          </>)}
        </details>
      </>}
      {!photo && <p className="identityMuted">{t(detail.decision.reason === "identity_deleted" ? "deletedPhotos" : "missing")}</p>}
    </>}
  </section>;
}
const albumPageSize = 18;
type ProfileEntry = { key: string; profile: string; top: number };
type AlbumReturn = { navigation?: ProfileEntry; profileLimit: number; profile: string; search: string; species: string; filtersOpen: boolean };

export function Gallery({ i18n, ui, session }: { i18n: HostI18n; ui?: HostUi; session?: Map<string, unknown> }) {
  const [returning] = useState(() => session?.get("return") as AlbumReturn | undefined);
  useEffect(() => { session?.delete("return"); }, [session]);
  const t = useText(i18n);
  const [search, setSearch] = useState(returning?.search ?? "");
  const [species, setSpecies] = useState(returning?.species ?? "");
  const [profile, setProfile] = useState<string | null>(returning?.profile ?? null);
  const [review, setReview] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);
  const [editing, setEditing] = useState(false);
  const editorResume = useRef<EditorResume | null>(null);
  const actionRevision = useRef<number>();
  const [action, setAction] = useState("");
  const [name, setName] = useState("");
  const [target, setTarget] = useState("");
  const [showHistory, setShowHistory] = useState(false);
  const [inspecting, setInspecting] = useState<{ id: string; opening: number } | null>(null);
  const photoButton = useRef<HTMLButtonElement | null>(null);
  useEffect(() => { setInspecting(null); }, [profile, review, species]);
  const galleryChanges = useRevision();
  useEffect(() => { setEditing(false); setAction(""); setInspecting(null); }, [galleryChanges]);
  const profileHeading = useRef<HTMLHeadingElement>(null);
  const pendingFocus = useRef(false);
  const actionHeading = useRef<HTMLHeadingElement>(null);
  const gallerySearch = useRef<HTMLInputElement>(null);
  const [profileLimit, setProfileLimit] = useState(returning?.profileLimit ?? albumPageSize);
  const loadMoreProfiles = React.useCallback((button: HTMLButtonElement | null) => {
    albumObserver.current?.disconnect();
    if (!button || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) {
        observer.disconnect();
        setProfileLimit(limit => limit + albumPageSize);
      }
    }, { rootMargin: "100px" });
    observer.observe(button);
    albumObserver.current = observer;
  }, []);
  const albumObserver = useRef<IntersectionObserver | null>(null);
  const [filtersOpen, setFiltersOpen] = useState(returning?.filtersOpen ?? false);
  const filterButton = useRef<HTMLButtonElement>(null);
  const albumGrid = useRef<HTMLDivElement>(null);
  const lastProfile = useRef<string | null>(returning?.profile ?? null);
  const [sessionFavorites, setSessionFavorites] = useState<Set<string>>(() => (session?.get("favorites") as Set<string> | undefined) ?? new Set());
  const [sessionOrder, setSessionOrder] = useState<AlbumOrder>(() => (session?.get("order") as AlbumOrder) ?? "name");
  const historyHeading = useRef<HTMLElement>(null);
  const access = useIdentityAccess();
  const moveButton = useRef<HTMLButtonElement>(null);
  const focusMove = useRef(false);
  const [retry, setRetry] = useState(0);
  const [notice, setNotice] = useState("");
  const viewer = useRef<string | null>();
  const restoring = useRef(false);
  const gallery = useLoad<GalleryData>("", String(retry), 0, access);
  const photoPath = profile ? `/observations?identity_id=${encodeURIComponent(profile)}` : review ? `/observations?unassigned=true${species ? `&species=${species}` : ""}` : null;
  const photos = usePhotos(photoPath, access, retry);
  const history = useLoad<{ operations: Operation[]; revision: number }>(showHistory && gallery.data?.permissions.history ? "/history" : null, "", 0, access);
  const { busy, error, run } = useMutation();
  const current = gallery.data?.identities.find((item) => item.id === profile);
  useEffect(() => {
    if (profile && !gallery.loading && gallery.data && !current) { pendingFocus.current = true; setProfile(null); }
  }, [profile, gallery.loading, gallery.data, current]);
  const writable = gallery.data?.permissions.curate === true;
  const observations = (photos.data?.observations || []).filter((item) => (!review || !item.identity_id) && (!species || item.species === species));
  const reviewGroups = new Map<string, Observation[]>();
  for (const item of observations) {
    const key = review ? item.cluster_id || item.occurrence_id || item.id : item.id;
    reviewGroups.set(key, [...(reviewGroups.get(key) || []), item]);
  }
  const tiles = Array.from(reviewGroups.values());
  const inspected = inspecting && observations.find(item => item.id === inspecting.id && item.has_image !== false);
  const observedProfilePhotos = current && inspected?.confirmed ? observations.filter(photo => photo.confirmed && photo.has_image) : [];
  const inspectedGroup = review && inspected ? reviewGroups.get(inspected.cluster_id || inspected.occurrence_id || inspected.id) : undefined;
  const groupPhotos = inspectedGroup?.filter(item => item.has_image !== false);
  const openPhoto = (button: HTMLButtonElement, id: string) => {
    photoButton.current = button;
    setInspecting(previous => ({ id, opening: (previous?.opening ?? 0) + 1 }));
  };
  const selectPhoto = (id: string, checked: boolean) => {
    setSelected(previous => checked ? Array.from(new Set([...previous, id])) : previous.filter(item => item !== id));
  };
  const chosen = observations.filter((item) => selected.includes(item.id));
  useEffect(() => {
    if (photos.loading || photos.error || photos.checkingAccess || access === null || !photos.data) return;
    const visible = new Set((photos.data?.observations || []).map((item) => item.id));
    setSelected((previous) => { const retained = previous.filter((id) => visible.has(id)); return retained.length === previous.length ? previous : retained; });
  }, [photos.data, photos.error, photos.loading, photos.checkingAccess, access]);
  const [loadedPhotos, setLoadedPhotos] = useState<Set<string>>(() => new Set());
  const trackPhoto = React.useCallback((id: string, loaded: boolean) => {
    setLoadedPhotos(previous => {
      if (previous.has(id) === loaded) return previous;
      const next = new Set(previous);
      if (loaded) next.add(id);
      else next.delete(id);
      return next;
    });
  }, []);
  const selectedSpecies = chosen[0]?.species;
  const mixedSpecies = chosen.some(item => item.species !== selectedSpecies);
  const identities = (gallery.data?.identities || []).filter((item) => (!species || item.species === species) && item.name.toLocaleLowerCase().includes(search.toLocaleLowerCase()));
  const labels = profileLabels(gallery.data?.identities ?? [], t, "albumNamesake");
  const album = gallery.data?.album;
  const order = album?.personal ? album.order : sessionOrder;
  const favorite = (item: Identity) => album?.personal ? Boolean(item.favorite) : sessionFavorites.has(item.id);
  if (order === "favorites_first") identities.sort((a, b) => Number(favorite(b)) - Number(favorite(a)));
  const favoriteFocus = useRef<{ button: HTMLButtonElement; pressed: boolean }>();
  React.useLayoutEffect(() => {
    const pending = favoriteFocus.current;
    if (!pending) return;
    if (error || (pending.button.isConnected && pending.button.getAttribute("aria-pressed") !== String(pending.pressed))) {
      if (document.activeElement === document.body && pending.button.isConnected) pending.button.focus();
      favoriteFocus.current = undefined;
    } else if (!pending.button.isConnected) {
      if (document.activeElement === document.body) filterButton.current?.focus();
      favoriteFocus.current = undefined;
    }
  });
  const toggleFavorite = (item: Identity, button: HTMLButtonElement) => {
    if (refreshPending) return;
    if (document.activeElement === button) favoriteFocus.current = { button, pressed: favorite(item) };
    if (album?.personal) {
      void run(`/${encodeURIComponent(item.id)}/favorite`, { favorite: !item.favorite }, "PUT");
    } else {
      setSessionFavorites(previous => {
        const next = new Set(previous);
        if (next.has(item.id)) next.delete(item.id); else next.add(item.id);
        session?.set("favorites", next);
        return next;
      });
    }
  };
  const reset = () => { editorResume.current = null; setSelected([]); setEditing(false); setAction(""); setTarget(""); };
  // The history entry contains only an opaque key. Private return data lives in this component.
  const navigation = useRef<ProfileEntry | undefined>(returning?.navigation);
  const navigateProfile = (id: string) => {
    const key = Array.from(crypto.getRandomValues(new Uint32Array(4))).join("-");
    navigation.current = { key, profile: id, top: albumGrid.current?.closest("main")?.scrollTop ?? 0 };
    window.history.pushState({ ...window.history.state, collectionEntry: key }, "");
    lastProfile.current = id;
    setProfile(id); setReview(false); reset(); setNotice(""); pendingFocus.current = true;
  };
  React.useLayoutEffect(() => {
    const key = navigation.current?.key;
    if (key && profile && window.history.state?.collectionEntry === key) session?.set("activeHistoryEntry", key);
    return () => { if (session?.get("activeHistoryEntry") === key) session?.delete("activeHistoryEntry"); };
  }, [profile, session]);
  const leaveProfile = () => {
    if (navigation.current && window.history.state?.collectionEntry === navigation.current.key) window.history.back();
    else { setProfile(null); reset(); pendingFocus.current = true; }
  };
  useEffect(() => {
    const pop = () => {
      if (!navigation.current) return;
      setProfile(window.history.state?.collectionEntry === navigation.current.key ? navigation.current.profile : null);
      reset(); setNotice(""); pendingFocus.current = true;
    };
    window.addEventListener("popstate", pop);
    return () => window.removeEventListener("popstate", pop);
  }, []);
  const resetAfterSave = () => { pendingFocus.current = true; reset(); };
  useEffect(() => {
    // Loading temporarily unmounts these controls; focus only their settled render.
    if (access === null || gallery.checkingAccess || photos.checkingAccess || !pendingFocus.current || gallery.loading || photos.loading || gallery.error || photos.error || (photoPath !== null && photos.path !== photoPath)) return;
    const returningCard = Array.from(albumGrid.current?.querySelectorAll<HTMLButtonElement>("[data-profile]") ?? [])
      .find(card => card.dataset.profile === lastProfile.current);
    const destination = profile ? profileHeading.current : returningCard ?? filterButton.current;
    if (destination) {
      const container = albumGrid.current?.closest("main");
      if (!profile && returningCard && navigation.current && container) {
        container.scrollTop = navigation.current.top;
        destination.focus({ preventScroll: true });
      } else if (action === "rename") {
        actionHeading.current?.closest("form")?.querySelector("input")?.focus();
      } else destination.focus();
      pendingFocus.current = false;
    }
  });
  useEffect(() => { if (action) actionHeading.current?.focus(); }, [action]);
  React.useLayoutEffect(() => {
    const data = gallery.checkingAccess ? undefined : gallery.data;
    const switched = data && viewer.current !== undefined && viewer.current !== (data.viewer_scope ?? null);
    const discard = switched || (gallery.error && (!gallery.temporary || !viewer.current))
      || (photos.error && (!photos.temporary || !viewer.current));
    if (discard || (data && !data.permissions.curate)) {
      reset(); setName(""); setInspecting(null); setSelected([]); setNotice("");
      if (switched || gallery.error || (photos.error && !photos.temporary)) {
        navigation.current = undefined; lastProfile.current = null; setProfile(null); setSearch("");
        session?.delete("return"); setLoadedPhotos(new Set());
      }
    }
    if (gallery.error || photos.error) restoring.current = !discard;
    if (data && !gallery.loading && !photos.loading && !gallery.error && !photos.error) restoring.current = false;
    if (data) viewer.current = data.viewer_scope ?? null;
    if (access === null && gallery.data) pendingFocus.current = true;
    if (action && data && actionRevision.current !== data.revision) {
      reset(); setName(""); setNotice(t("draftChanged"));
    }
  }, [access, gallery.error, gallery.temporary, photos.error, photos.temporary, gallery.data, gallery.loading, photos.loading, gallery.checkingAccess, action, session]);
  useEffect(() => {
    if (focusMove.current && moveButton.current) {
      focusMove.current = false; moveButton.current.focus();
    }
  });
  const mergeOptions = (gallery.data?.identities || []).filter(item => item.species === current?.species && item.id !== profile);
  const mergeLabels = profileLabels(mergeOptions, t);
  const destination = mergeOptions.find(item => item.id === target);
  const ambiguous = destination && mergeOptions.some(item => item.id !== target && item.name === destination.name);
  const mergeAllowed = Boolean(destination && (!ambiguous || (destination.representative_id && loadedPhotos.has(destination.representative_id))));
  const saveAction = async () => {
    const revision = gallery.data?.revision;
    if (action === "merge" && !mergeAllowed) return;
    const saved = action === "delete" ? await run(`/${encodeURIComponent(profile!)}`, { expected_revision: revision }, "DELETE") : await run("/curation", { action, expected_revision: revision, values: action === "merge" ? { source_id: profile, target_id: target } : { identity_id: profile, name } });
    if (saved) { resetAfterSave(); if (action !== "rename") setProfile(null); }
  };
  const refreshPending = gallery.loading || photos.loading || busy;
  if (access === null || (restoring.current && (gallery.loading || photos.loading) && !gallery.error && !photos.error) || gallery.checkingAccess || photos.checkingAccess || history.checkingAccess ||
      (photoPath !== null && photos.path !== photoPath)) return <p role="status">{t("loading")}</p>;
  return <section className="identityGallery identityAlbum" aria-label={t("title")}><style>{styles}</style>
    {error && <ErrorMessage t={t} message={error} />}
    {notice && !gallery.error && !photos.error && <p role="status">{notice}</p>}
    <div className="identityAlbumTools">
      {!profile && <button ref={filterButton} type="button" className="chipButton" aria-expanded={filtersOpen}
        onClick={() => { setFiltersOpen(!filtersOpen); if (!filtersOpen) requestAnimationFrame(() => gallerySearch.current?.focus()); }}>
        {t("albumFilter")}
      </button>}
      <button type="button" className="chipButton identityAlbumRefresh" title={t("retry")} aria-label={t("retry")}
        aria-disabled={refreshPending} onClick={() => { if (!refreshPending) setRetry(value => value + 1); }}>
        <span aria-hidden="true">↻</span>
      </button>
    </div>
    {gallery.error || photos.error ? <ErrorMessage t={t} onRetry={() => { pendingFocus.current = true; setRetry(value => value + 1); }} /> : (gallery.loading && !gallery.data) || (photos.loading && !photos.data) ? <p role="status">{t("loading")}</p> : <>
      {current ? <div className="identityToolbar identityProfileHeader"><button className="chipButton" type="button" onClick={leaveProfile}>{t("back")}</button>{current.representative_id && <Photo observation={{ id: current.representative_id }} portrait t={t} />}<h3 ref={profileHeading} tabIndex={-1} className="identityName">{current.name}</h3><span className="identityMuted">{t("references", { count: current.references })}</span></div> : <div className="identityToolbar identityAlbumFilters">{filtersOpen && <div className="identityAlbumSearch"><input ref={gallerySearch} aria-label={t("search")} placeholder={t("search")} value={search} onChange={(event) => { setSearch(event.target.value); setProfileLimit(albumPageSize); }} /><label><select aria-label={t("all")} value={species} onChange={(event) => { setSpecies(event.target.value); setProfileLimit(albumPageSize); reset(); }}><option value="">{t("all")}</option>{(["person", "cat", "dog"] as Species[]).map((item) => <option key={item} value={item}>{t(item)}</option>)}</select></label></div>}{album && !review && <label className="identityAlbumOrder"><select aria-label={t("albumSort")} value={order} disabled={refreshPending} onChange={event => {
        const next = event.target.value as AlbumOrder;
        if (album.personal) void run("/preferences/order", { order: next }, "PUT");
        else { session?.set("order", next); setSessionOrder(next); }
      }}><option value="name">{t("albumNameOrder")}</option><option value="favorites_first">{t("albumFavoritesFirst")}</option></select></label>}<label><input type="checkbox" checked={review} onChange={(event) => { setReview(event.target.checked); reset(); }} />{t("review")}</label></div>}
      {!profile && !review && <div ref={albumGrid} className="identityAlbumGrid">{identities.slice(0, profileLimit).map(item =>
        <div key={item.id} className="identityAlbumTile">
          <button type="button" className="identityAlbumCover" data-profile={item.id}
            aria-label={`${labels.get(item.id)} · ${t(item.species)}`}
            onClick={() => navigateProfile(item.id)}>
            {item.representative_id
              ? <Photo key={item.representative_id} observation={{ id: item.representative_id }} t={t} />
              : <span aria-hidden="true" className="identityInitial">{Array.from(item.name)[0]}</span>}
            <span className="identityAlbumName">{labels.get(item.id)}</span>
          </button>
          {album && <button type="button" className="identityAlbumFavorite" aria-label={t("albumFavorite", { name: labels.get(item.id) ?? item.name })}
            aria-pressed={favorite(item)} aria-disabled={refreshPending} onClick={event => toggleFavorite(item, event.currentTarget)}>
            <span aria-hidden="true">{favorite(item) ? "♥" : "♡"}</span>
          </button>}
        </div>)}</div>}
      {!profile && !review && identities.length > profileLimit && <button key={profileLimit} type="button" className="chipButton"
        ref={loadMoreProfiles} onClick={() => setProfileLimit(limit => limit + albumPageSize)}>{t("moreProfiles")}</button>}
      {!profile && !review && !identities.length && <p className="identityMuted">{t(gallery.data?.identities.length ? "noSearchResults" : "albumEmpty")}</p>}
      {!writable && <p className="identityMuted">{t("readOnly")}</p>}
      {current && ui?.openNotificationHistory && <button type="button" className="chipButton" onClick={() => {
        session?.set("return", { navigation: navigation.current, profileLimit, profile: current.id, search, species, filtersOpen } satisfies AlbumReturn);
        ui.openNotificationHistory!({ id: "com.toposync.vision.identities", value: `recognized:${current.id}` });
      }}>{t("viewEvents")}</button>}
      {current && writable && <details key={current.id} className="identityProfileActions"><summary>{t("albumEdit")}</summary><div className="identityActions">
        {observations.some(photo => photo.has_image && photo.confirmed) && <button className="chipButton" type="button"
          onClick={event => {
            const first = observations.find(photo => photo.has_image && photo.confirmed);
            if (first) openPhoto(event.currentTarget, first.id);
          }}>{t("chooseProfileCover")}</button>}
        {["rename", "merge", "delete"].map((item) => <button className="chipButton" type="button" key={item} onClick={() => { actionRevision.current = gallery.data?.revision; setTarget(""); setAction(item); setName(current.name); setEditing(false); }}>{t(item)}</button>)}</div></details>}
      {action && actionRevision.current === gallery.data?.revision && current && writable && <form className="identityForm" onSubmit={event => { event.preventDefault(); void saveAction(); }}>
        <h3 ref={actionHeading} tabIndex={-1}>{t(action)}</h3>
        <fieldset disabled={busy}>
          {action === "rename" ? <label className="identityField">{t("name")}
            <input required maxLength={120} value={name} onChange={event => setName(event.target.value)} />
          </label> : <>
            <p>{t(action === "delete" ? "deleteHelp" : gallery.data?.permissions.history ? "mergeHelp" : "mergeRestrictedHelp")}</p>
            <div className="identityToolbar">{[current, ...(action === "merge" && destination ? [destination] : [])].map(item =>
              <div className="identityTile" key={item.id}>
                {item.representative_id && <Photo observation={{ id: item.representative_id }} portrait t={t}
                  onAvailability={loaded => trackPhoto(item.representative_id!, loaded)} />}
                <span className="identityName">{mergeLabels.get(item.id) ?? item.name}</span>
                <span>{t("visits", { count: item.occurrences })} · {t("references", { count: item.references })}</span>
              </div>)}</div>
            {action === "merge" && <label className="identityField">{t("existing")}
              <select required value={target} onChange={event => setTarget(event.target.value)}>
                <option value="">{t("choose")}</option>
                {mergeOptions.map(item => <option key={item.id} value={item.id}>{mergeLabels.get(item.id)}</option>)}
              </select>
            </label>}
            {ambiguous && !mergeAllowed && <p>{t("mergeNeedsPortrait")}</p>}
          </>}
          <div className="identityActions">
            <button className="chipButton" type="button" onClick={resetAfterSave}>{t("cancel")}</button>
            <button className="chipButton" type="submit" disabled={action === "merge" && !mergeAllowed}>
              {t(busy ? "saving" : action === "delete" ? "confirmDelete" : action === "merge" ? "confirmMerge" : "save")}
            </button>
          </div>
        </fieldset>
      </form>}
      {inspecting && inspected && <PhotoInspector key={inspecting.opening} observation={inspected} t={t}
        navigation={(groupPhotos || (current && observedProfilePhotos.length > 1)) ? { photos: groupPhotos ?? observedProfilePhotos, select: id => setInspecting({ ...inspecting, id }) } : undefined} onClose={() => {
        setInspecting(null);
        requestAnimationFrame(() => {
          const button = photoButton.current;
          const collapsedGroup = button?.closest<HTMLDetailsElement>("details:not([open])");
          if (button?.isConnected && collapsedGroup) collapsedGroup.querySelector<HTMLElement>("summary")?.focus();
          else if (button?.isConnected) button.focus();
          else (profileHeading.current || gallerySearch.current)?.focus();
        });
      }}>
        {writable && inspectedGroup && inspectedGroup.length > 1
          ? <GroupReviewPhoto key={inspected.id} observation={inspected} checked={selected.includes(inspected.id)} t={t}
              onSelect={checked => selectPhoto(inspected.id, checked)} />
          : current ? <ProfilePhoto key={inspected.id} observation={inspected} profile={current} writable={writable} busy={busy} t={t}
              onChoose={id => {
                void run(`/${encodeURIComponent(current.id)}/portrait`, {
                  observation_id: id, previous_observation_id: current.portrait_selected ? current.representative_id : null,
                  expected_revision: gallery.data!.revision,
                }, "PUT", portraitChanged);
              }} /> : undefined}
      </PhotoInspector>}
      {(profile || review) && <><p className="identityMuted">{t(chosen.some(item => item.has_image === false) ? "selectedRecords" : "selection", { count: chosen.length })}</p><div className="identityGrid">{tiles.map((group, index) => { const item=group.find(sample => sample.has_image !== false) ?? group[0]; const identifiers=group.map((sample)=>sample.id); return <div key={group[0].id} className={`identityTile ${identifiers.every((id)=>selected.includes(id)) ? "isSelected" : ""}`}>
        <GalleryPhotoButton key={`${profile ?? ""}:${item.id}`} observation={item} index={index + 1} t={t} onAvailability={profile ? trackPhoto : undefined}
          onInspect={button => openPhoto(button, item.id)} />
        {current?.representative_id === item.id && <span>{t("profilePhoto")}</span>}
        <label><input type="checkbox" disabled={!writable || group.some((sample) => !sample.editable)} aria-label={review && group.length > 1 ? t("selectDisplayedGroup", { count: group.length, index: index + 1 }) : t(item.has_image === false ? "selectRecord" : "selectPhoto", { index: index + 1 })} ref={(element) => { if (element) element.indeterminate = identifiers.some((id) => selected.includes(id)) && !identifiers.every((id) => selected.includes(id)); }} checked={identifiers.every((id)=>selected.includes(id))} onChange={(event) => { const checked = event.target.checked; setSelected((previous) => checked ? Array.from(new Set([...previous,...identifiers])) : previous.filter((id) => !identifiers.includes(id))); }} /> {review ? t("visits",{count:new Set(group.map((sample)=>sample.occurrence_id)).size}) : item.reference ? t("referenceBadge") : item.confirmed ? t("identifiedBadge") : t("review")}</label>
        {review && group.length > 1 && <details className="identityGroupDetails">
          <summary>{t("reviewGroupPhotos", { count: group.length })}</summary>
          <p className="identityMuted">{t("groupSelectionHelp")}</p>
          <div className="identityGrid">{group.map((sample, photoIndex) => <div key={sample.id} className={`identityTile ${selected.includes(sample.id) ? "isSelected" : ""}`}>
            <button type="button" className="identityPhotoButton" disabled={sample.has_image === false} aria-label={t("viewGroupPhoto", { index: photoIndex + 1, group: index + 1 })} onClick={event => openPhoto(event.currentTarget, sample.id)}><Photo observation={sample} t={t} /></button>
            <label><input type="checkbox" disabled={!writable || !sample.editable} aria-label={t("selectGroupPhoto", { index: photoIndex + 1, group: index + 1 })} checked={selected.includes(sample.id)} onChange={event => selectPhoto(sample.id, event.target.checked)} />{t("photoNumber", { index: photoIndex + 1 })}</label>
          </div>)}</div>
        </details>}
      </div>; })}</div>{!observations.length && <p>{t("emptyPhotos")}</p>}
      {photos.data?.next_cursor && <button type="button" className="chipButton" disabled={photos.loading} onClick={() => { void photos.more(); }}>{t(photos.loading ? "loading" : "morePhotos")}</button>}
      {current && writable && chosen.length > 0 && !editing && <div className="identityActions">
        <button type="button" className="chipButton" disabled={busy || chosen.some((item) => !item.editable || !item.eligible || !item.confirmed || (!item.reference && (item.has_image === false || !loadedPhotos.has(item.id)))) || chosen.every((item) => item.reference)} onClick={() => { void run("/curation", { action: "reference", expected_revision: gallery.data!.revision, values: { observation_ids: chosen.map((item) => item.id), enabled: true } }).then((saved) => { if (saved) resetAfterSave(); }); }}>{t("addReferences")}</button>
        <button type="button" className="chipButton" disabled={busy || !chosen.some((item) => item.reference) || chosen.some((item) => item.reference && !item.editable)} onClick={() => { void run("/curation", { action: "reference", expected_revision: gallery.data!.revision, values: { observation_ids: chosen.filter((item) => item.reference).map((item) => item.id), enabled: false } }).then((saved) => { if (saved) resetAfterSave(); }); }}>{t("removeReferences")}</button>
      </div>}
      {writable && chosen.length > 0 && chosen.every(item => item.editable) && !editing && <div className="identityActions">
        <button type="button" className="chipButton" ref={moveButton} disabled={busy || mixedSpecies} onClick={() => {
          editorResume.current = null; setEditing(true); setAction("");
        }}>{t(review ? "identifySelection" : "move")}</button>
        {mixedSpecies && <p className="identityMuted">{t("chooseOneSpecies")}</p>}
        {current && chosen.every(item => item.identity_id === current.id) && <button type="button" className="chipButton" disabled={busy}
          onClick={async () => {
            const saved = await run("/curation", { action: "unassign", expected_revision: gallery.data!.revision,
              values: { observation_ids: chosen.map(item => item.id) } });
            if (saved) resetAfterSave();
          }}>{t("removeAssociation")}</button>}
      </div>}
      {editing && writable && chosen.every((item) => item.editable) && selectedSpecies && <Editor resume={editorResume} species={selectedSpecies} observations={chosen} identities={gallery.data!.identities} revision={gallery.data!.revision} t={t} onClose={(saved, count) => { if (saved) { setNotice(t(count ? "identifiedWithReference" : "identifiedOnly", { count })); resetAfterSave(); } else { focusMove.current = true; setEditing(false); } }} />}</>}
    </>}
    {gallery.data?.permissions.history && <Retention t={t} />}
    {gallery.data?.permissions.history && <details open={showHistory} onToggle={(event) => setShowHistory(event.currentTarget.open)}><summary ref={historyHeading}>{t("history")}</summary>{showHistory && (history.error ? <ErrorMessage t={t} /> : history.loading ? <p>{t("loading")}</p> : history.data?.operations.length ? history.data.operations.map((item) => <div className="identityHistory" key={item.id}><span>{t(({ assign: "identify", unassign: "removeAssociation", reference: "referenceBadge", reject: "reject" } as Record<string, string>)[item.action] || item.action)} · {new Date(item.created_at * 1000).toLocaleString(i18n.getLocale())}</span><button className="chipButton" type="button" disabled={busy || Boolean(item.undone) || item.id !== history.data?.operations.find((operation) => !operation.undone)?.id} onClick={() => { void run(`/history/${item.id}/undo`, { expected_revision: history.data!.revision }).then((saved) => { if (saved) historyHeading.current?.focus(); }); }}>{t(item.undone ? "undone" : "undo")}</button></div>) : <p>{t("noHistory")}</p>)}</details>}
  </section>;
}
