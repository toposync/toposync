"""Canonical persisted-map revision shared by inference and observation clients."""

import hashlib
import json
from dataclasses import asdict

from toposync.runtime.config_store import composition_revision as composition_revision
from .mapping import ControlPointSet


def calibration_revision(view: ControlPointSet) -> str:
    """Physical scope of historical comparisons, independent of display and unrelated map edits."""
    evidence = asdict(view)
    evidence.pop("label")
    return hashlib.sha256(json.dumps(evidence, sort_keys=True, allow_nan=False).encode()).hexdigest()
