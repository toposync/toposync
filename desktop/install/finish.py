"""Limit staged desktop files and discard host-specific entry points."""

import sys
import shutil
import tomllib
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
desktop = site / "toposync_desktop"
assets = (".py", ".png", ".ico", ".svg")
for path in (here.parent / "src/toposync_desktop").iterdir():
    if path.suffix in assets:
        shutil.copy(path, desktop)
for path in root.rglob("*"):
    if path.name in {
        ".env",
        ".git",
        ".toposync-data",
        "id_rsa",
        "processing-server-registration.json",
    }:
        raise ValueError("Unexpected payload file")
manifest = desktop / "manifest.json"
if manifest.exists():
    shutil.copy(here / "icon-preview.png", desktop / "icon.png")
with Image.open(desktop / "icon.png") as image:
    image.save(root / "icon.icns")
    if manifest.exists():
        sizes = [(size, size) for size in (16, 20, 24, 32, 40, 48, 64, 128, 256)]
        image.save(desktop / "icon.ico", sizes=sizes)
shutil.copy(desktop / "icon.ico", root / "icon.ico")

(ffmpeg,) = (site / "imageio_ffmpeg/binaries").glob("ffmpeg-*")
target = root / "media" / ("ffmpeg.exe" if (root / "python/python.exe").exists() else "ffmpeg")
shutil.copy(ffmpeg, target)
target.chmod(0o755)

if manifest.exists():
    import json
    import hashlib
    import zipfile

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
    for file in desktop.iterdir():
        if file.suffix in assets:
            build["assets"]["toposync_desktop/" + file.name] = hashlib.sha256(
                file.read_bytes()
            ).hexdigest()
    manifest.write_text(json.dumps(build, sort_keys=True))
    (root / "preview.nsh").write_text(
        '!define CHANNEL "Preview"\n!define VERSION "' + build["version"] + '"\n'
    )

    shutil.copy(root / "preview.nsh", root / "channel.nsh")
else:
    version = tomllib.loads((here.parent / "pyproject.toml").read_text())["project"]["version"]
    (root / "channel.nsh").write_text(f'!define CHANNEL "Desktop"\n!define VERSION "{version}"\n')
