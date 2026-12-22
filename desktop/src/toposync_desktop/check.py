"""Preflight native libraries and bundled UI before switching shortcuts."""

import importlib
from pathlib import Path
import toposync

from .channel import verify_preview
from .identity import BUILD, PREVIEW, SITE, binaries

for name in ("toposync_desktop.app", "toposync.app", "onnxruntime", "cv2", "scipy.linalg"):
    importlib.import_module(name)
if not any(Path(toposync.__file__).parent.rglob("index.html")):
    raise RuntimeError("Missing bundled frontend")

if PREVIEW:
    verify_preview(SITE, BUILD)
    binaries()
