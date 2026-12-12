"""Preflight native libraries and bundled UI before switching shortcuts."""

import importlib
from pathlib import Path
import toposync

for name in ("toposync_desktop.app", "toposync.app", "onnxruntime", "cv2", "scipy.linalg"):
    importlib.import_module(name)
if not any(Path(toposync.__file__).parent.rglob("index.html")):
    raise RuntimeError("Missing bundled frontend")

from importlib.metadata import version, entry_points
from .identity import BUILD, PREVIEW, CORE, SITE, verify, binaries

if PREVIEW:
    if len(BUILD["wheels"]) != 13 or len(entry_points(group="toposync.extensions")) != 11:
        raise ValueError("Incomplete preview")
    for project in BUILD["wheels"]:
        if version(project) != CORE:
            raise ValueError(project)
    for name, expected in BUILD["assets"].items():
        verify(SITE / name, expected)
    binaries()
