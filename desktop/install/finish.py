"""Limit staged desktop files and discard host-specific entry points."""

import sys
import shutil
from pathlib import Path
from PIL import Image

here = Path(__file__).resolve().parent
root = Path(sys.argv[1])
site = (
    root
    / "python"
    / (
        "Lib/site-packages"
        if (root / "python/python.exe").exists()
        else "lib/python3.12/site-packages"
    )
)
if (root / "python/python.exe").exists():
    # ONNX runs in a separate process without Qt's DLL search path.
    for dll in (site / "PySide6").glob("msvcp140*.dll"):
        shutil.copy(dll, root / "python")
for name in ["bin", "Scripts"]:
    if (site / name).is_dir():
        shutil.rmtree(site / name)
for path in root.rglob("*.pdb"):
    path.unlink()
for path in (here.parent / "src/toposync_desktop").iterdir():
    if path.suffix in (".py", ".png"):
        shutil.copy(path, site / "toposync_desktop")
for path in root.rglob("*"):
    if path.name in {
        ".env",
        ".git",
        ".toposync-data",
        "id_rsa",
        "processing-server-registration.json",
    }:
        raise ValueError("Unexpected payload file")
image = Image.open(site / "toposync_desktop/icon.png")
image.save(root / "icon.ico")
image.save(root / "icon.icns")
