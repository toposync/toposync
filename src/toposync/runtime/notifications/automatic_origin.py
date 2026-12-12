"""Stable origin of notifications produced by an Automatic result consumer."""

import hashlib
import json


def occurrence_digest(parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def automatic_rule_for_consumer(consumer):
    if not isinstance(consumer, list) or len(consumer) != 3:
        return None
    _, consumer_id, result_key = consumer
    if not isinstance(consumer_id, str) or not consumer_id.startswith("automatic:"):
        return None
    rule = consumer_id.removeprefix("automatic:")
    return rule if rule and result_key == "automatic." + rule else None


def matches_automatic_notice(payload, rule, owner):
    if "automatic_rule_id" in payload:
        return payload["automatic_rule_id"] == rule
    # Earlier managed notices persisted the consumer in the occurrence digest only.
    # Their dedupe key was the subject id. A matching camera alone also matches manual flows.
    data = payload.get("data")
    if not owner or not isinstance(data, dict):
        return False
    source, subject = data.get("source"), payload.get("subject")
    if not isinstance(source, dict) or not isinstance(subject, dict):
        return False
    fields = [source.get("source_id"), data.get("camera_id"), subject.get("type"),
              subject.get("id"), data.get("correlation_id"), subject.get("id")]
    if not all(isinstance(value, str) and value for value in fields):
        return False
    scope = ["automatic_result", owner, "automatic:" + rule, "automatic." + rule]
    return payload.get("notification_occurrence_id") == occurrence_digest(scope + fields)
