"""Check the actual artwork staged by the desktop installer for each channel."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys

from PIL import Image
import pytest


DESKTOP = Path(__file__).resolve().parents[1] / "desktop"


@pytest.mark.parametrize("preview", [False, True])
@pytest.mark.parametrize("platform", ["mac", "windows", "linux"])
def test_desktop_installer_icons(tmp_path, platform, preview):
    root = tmp_path / "payload"
    library = "Lib" if platform == "windows" else "lib/python3.12"
    site = root / "python" / library / "site-packages"
    package = site / "toposync_desktop"
    package.mkdir(parents=True)
    if platform == "windows":
        (root / "python/python.exe").touch()
    manifest = package / "manifest.json"
    (root / "media").mkdir()
    (site / "imageio_ffmpeg/binaries").mkdir(parents=True)
    (site / "imageio_ffmpeg/binaries/ffmpeg-test").write_bytes(b"verified media tool")
    if preview:
        manifest.write_text(json.dumps({"platform": platform, "version": "test", "wheels": {}}))
    subprocess.run([sys.executable, DESKTOP / "install/finish.py", root, tmp_path], check=True)
    ffmpeg = root / "media" / ("ffmpeg.exe" if platform == "windows" else "ffmpeg")
    assert ffmpeg.read_bytes() == b"verified media tool"

    for name in ("tray-black.svg", "tray-white.svg"):
        assert (package / name).read_bytes() == (
            DESKTOP / "src/toposync_desktop" / name
        ).read_bytes()
    assert (package / "icon.ico").read_bytes() == (root / "icon.ico").read_bytes()
    with Image.open(root / "icon.ico") as windows:
        assert windows.ico.sizes() == {
            (size, size) for size in (16, 20, 24, 32, 40, 48, 64, 128, 256)
        }
        assert (windows.getpixel((211, 211))[:3] == (224, 121, 25)) == preview
    with Image.open(root / "icon.icns") as mac, Image.open(package / "icon.png") as window:
        assert mac.size == window.size == (1024, 1024)
        assert mac.convert("RGBA").tobytes() == window.tobytes()
        assert (window.getpixel((844, 844))[:3] == (224, 121, 25)) == preview
    if preview:
        assets = json.loads(manifest.read_text())["assets"]
        for name in ("icon.png", "icon.ico", "tray-black.svg", "tray-white.svg"):
            assert (
                assets["toposync_desktop/" + name]
                == hashlib.sha256((package / name).read_bytes()).hexdigest()
            )
