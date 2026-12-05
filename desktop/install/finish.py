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

manifest = site / "toposync_desktop/manifest.json"
if manifest.exists():
    import json
    import hashlib
    import zipfile
    from PIL import ImageDraw

    common = Path(sys.argv[2])
    build = json.loads(manifest.read_text())
    build["assets"] = {}
    for package in build["wheels"].values():
        wheel = common / package["file"]
        if hashlib.sha256(wheel.read_bytes()).hexdigest() != package["sha256"]:
            raise ValueError("Wheel changed")
        with zipfile.ZipFile(wheel) as payload:
            for name in payload.namelist():
                if (
                    name.startswith("toposync")
                    and ".dist-info/" not in name
                    and not name.endswith("/")
                ):
                    expected = hashlib.sha256(payload.read(name)).hexdigest()
                    if hashlib.sha256((site / name).read_bytes()).hexdigest() != expected:
                        raise ValueError(name)
                    build["assets"][name] = expected
    for file in site.glob("toposync*.dist-info/direct_url.json"):
        file.unlink()
    (ffmpeg,) = list((site / "imageio_ffmpeg/binaries").glob("ffmpeg-*"))
    shutil.copy(
        ffmpeg, root / "media" / ("ffmpeg.exe" if build["platform"] == "windows" else "ffmpeg")
    )
    image = image.convert("RGBA")
    ImageDraw.Draw(image).ellipse((154, 154, 250, 250), fill="#e07919", outline="white", width=9)
    image.save(site / "toposync_desktop/icon.png")
    image.save(root / "icon.ico")
    image.save(root / "icon.icns")
    for file in (site / "toposync_desktop").glob("*.py"):
        build["assets"]["toposync_desktop/" + file.name] = hashlib.sha256(
            file.read_bytes()
        ).hexdigest()
    manifest.write_text(json.dumps(build, sort_keys=True))
    (root / "preview.nsh").write_text(
        '!define CHANNEL "Preview"\n!define VERSION "' + build["version"] + '"\n'
    )

if manifest.exists():
    shutil.copy(root / 'preview.nsh',root / 'channel.nsh')
else:
    (root/'channel.nsh').write_text('!define CHANNEL "Desktop"\n!define VERSION "0.1.0"\n')
