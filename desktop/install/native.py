"""Assemble checked media binaries and Preview's locked native dependencies."""

import hashlib
import json
import os
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

HERE = Path(__file__).parent


def digest(file):
    with file.open("rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()


def media(platform, dest):
    target = {"mac": "darwin_arm64", "linux": "linux_amd64", "windows": "windows_amd64"}[platform]
    checksum, name = next(
        line.split(" *")
        for line in (HERE / "mediamtx.sha256").read_text().splitlines()
        if target in line
    )
    archive = dest.parent / name
    subprocess.run(
        [
            "curl",
            "-fsSL",
            "--retry",
            "3",
            "-o",
            str(archive),
            "https://github.com/bluenviron/mediamtx/releases/download/v1.16.2/" + name,
        ],
        check=True,
    )
    if digest(archive) != checksum:
        raise ValueError("Invalid MediaMTX archive")
    binary = "mediamtx.exe" if platform == "windows" else "mediamtx"
    folder = dest / "media"
    folder.mkdir()
    for item in (binary, "LICENSE"):
        if platform == "windows":
            with zipfile.ZipFile(archive) as package:
                content = package.read(item)
        else:
            with tarfile.open(archive) as package:
                content = package.extractfile(item).read()
        (folder / item).write_bytes(content)
    (folder / binary).chmod(0o755)
    return digest(folder / binary)


def media_checksums(platform, dest, site):
    (ffmpeg,) = (site / "imageio_ffmpeg/binaries").glob("ffmpeg-*")
    return {"mediamtx": media(platform, dest), "ffmpeg": digest(ffmpeg)}


def install(common, platform, target, dest, site):
    manifest = json.loads((common / "manifest.json").read_text())
    files = []
    for wheel in manifest["wheels"].values():
        file = common / wheel["file"]
        if file.parent != common or digest(file) != wheel["sha256"]:
            raise ValueError("Invalid distribution")
        files.append(str(file))
    env = dict(os.environ, MACOSX_DEPLOYMENT_TARGET="14.0")
    requirements = dest / "third-party.txt"
    options = ["--python-platform", target] if platform != "mac" else []
    subprocess.run(
        [
            "uv",
            "pip",
            "compile",
            "--no-header",
            "--no-annotate",
            "--generate-hashes",
            "--python-version",
            "3.12",
            *options,
            "-o",
            str(requirements),
            str(common / "external.in"),
        ],
        check=True,
        env=env,
        stdout=subprocess.DEVNULL,
    )
    if any(line.lower().startswith("toposync") for line in requirements.read_text().splitlines()):
        raise ValueError("Unexpected public Toposync dependency")
    command = [
        "uv",
        "pip",
        "install",
        "--python",
        sys.executable,
        "--python-platform",
        target,
        "--link-mode",
        "copy",
        "--target",
        str(site),
    ]
    subprocess.run([*command, "--require-hashes", "-r", str(requirements)], check=True, env=env)
    subprocess.run([*command, "--no-index", "--offline", "--no-deps", *files], check=True, env=env)
    manifest.update(
        platform=platform,
        target=target,
        channel="preview",
        desktop="0.2.0",
        python=json.loads((HERE / "python.json").read_text())[platform],
        third_party=digest(requirements),
        **media_checksums(platform, dest, site),
    )
    (site / "toposync_desktop/manifest.json").write_text(json.dumps(manifest, indent=2))
