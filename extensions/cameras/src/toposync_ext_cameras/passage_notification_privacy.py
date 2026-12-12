"""Withdraw learned context while retaining the observation that justified a local notice."""

import hashlib
import json

from .line_crossing import _notice


_PROVIDER = "cameras.passage_profile"
_FACTS = (
    "version", "occurrence_id", "composition_id", "barrier_id", "barrier_name", "geometry_revision",
    "mapping_revision", "view_id", "camera_id", "source_id", "category", "media_ts", "occurred_at",
    "intersection", "direction", "segment_index", "distance_along_segment_m", "uncertainty_m",
    "policy", "opening_id", "opening_name", "near_opening_id", "access_id", "location_bin", "evidence",
)


def _scope(camera, composition):
    if not all(isinstance(value, str) and value for value in (camera, composition)):
        return None
    return hashlib.sha256(json.dumps([camera, composition], separators=(",", ":")).encode()).hexdigest()


def passage_derivative_tag(event, evaluated_at):
    # Even a custom title template can contain a learned reason without projecting the input payload.
    return {
        "provider": _PROVIDER, "evaluated_at": evaluated_at,
        "observation": {key: event[key] for key in (
            "composition_id", "camera_id", "barrier_id", "barrier_name", "opening_name", "category", "policy"
        ) if key in event},
    }


def _observation(payload):
    if payload.get("profile_context_erased"):
        return None, None
    tag = payload.get("derivative_source") or {}
    tag = tag if isinstance(tag, dict) and tag.get("provider") == _PROVIDER else {}
    data = payload.get("data")
    data = data if isinstance(data, dict) else {}
    history = data.get("historical_evidence")
    history = history if isinstance(history, dict) else {}
    event = data.get("line_crossing") or history.get("line_crossing")
    if not tag and "unusual_passage" not in data and "unusual_passage" not in history:
        # A legacy custom projection may have retained just the contextualized crossing.
        if not isinstance(event, dict) or not all(event.get(key) for key in ("category", "barrier_id", "policy")):
            return None, None
        base = _notice(str(event["category"]), str(event.get("barrier_name") or event["barrier_id"]), event["policy"])
        if all(event.get(field, base["pt-BR"][key]) == base["pt-BR"][key]
               for field, key in (("notice_title", "title"), ("notice_description", "description"))):
            return None, None
    observed = dict(event) if isinstance(event, dict) else {}
    marker = tag.get("observation")
    if isinstance(marker, dict):
        observed.update(marker)
    return observed, tag.get("evaluated_at")


def _identify(payload):
    event, at = _observation(payload)
    if not event:
        return None
    scope = _scope(event.get("camera_id"), event.get("composition_id"))
    if scope is None:
        return None
    return scope, at


def _withdraw(payload):
    event, _ = _observation(payload)
    facts = {key: event[key] for key in _FACTS if key in event}
    restricted = facts.get("policy") == "restricted"
    label = str(facts.get("barrier_name") or facts.get("barrier_id") or "—")
    translations = _notice(str(facts.get("category") or "Object"), label, "restricted") if restricted else {
        "pt-BR": {"title": f"Passagem registrada em {label}", "description": "O contexto comportamental desta passagem foi apagado."},
        "en": {"title": f"Passage recorded at {label}", "description": "The learned context for this passage was erased."},
    }
    title, description = translations["pt-BR"]["title"], translations["pt-BR"]["description"]
    facts.update(notice_title=title, notice_description=description, notice_translations=translations)
    data = payload.get("data")
    data = data if isinstance(data, dict) else {}
    # Keep the camera facts. Manually projected paths and custom text may also contain derived counts.
    observed_data = {key: data[key] for key in (
        "camera_id", "camera_name", "source", "frame_ts", "world", "mapping", "correlation_id", "event_id"
    ) if key in data}
    observed_data["line_crossing"] = facts
    clean = {key: payload[key] for key in (
        "source", "access_scope", "automatic_rule_id", "notification_occurrence_id", "pipeline_name", "node_id", "stream_id",
        "packet_id", "parent_packet_id", "event", "event_id", "subject_id", "subject_type",
        "trail", "spatial_history", "spatial_status", "stored_images", "artifacts", "priority",
    ) if key in payload}
    subject = payload.get("subject")
    if isinstance(subject, dict):
        clean["subject"] = {key: subject[key] for key in (
            "id", "type", "category", "world_anchor", "started_ts"
        ) if key in subject}
    clean.update(status="closed", lifecycle="close", realtime=False, localized_text=translations,
                 data=observed_data, profile_context_erased=True)
    if not restricted:
        clean["priority"] = "low"
    return title, description, clean


def register_passage_notice_privacy(notifications):
    notifications.store.register_derivative_policy(_PROVIDER, _identify, _withdraw)


async def erase_passage_notices(notifications, camera_id, composition_id, through):
    return await notifications.erase_derivatives(_PROVIDER, _scope(camera_id, composition_id), through)
