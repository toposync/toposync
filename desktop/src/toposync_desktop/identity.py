"""Channel identity comes from the installed product, never from environment flags."""

import hashlib
import json
import os
from importlib.metadata import version
from pathlib import Path
import sys

SITE = Path(__file__).resolve().parent.parent
CORE = version("toposync-core")
manifest = Path(__file__).with_name("manifest.json")
PREVIEW = manifest.exists()
BUILD = json.loads(manifest.read_text()) if PREVIEW else {}
if CORE != version("toposync") or (PREVIEW and (CORE != BUILD["version"] or BUILD["channel"] != "preview")):
    raise RuntimeError("Desktop channel mismatch")
VERSION = BUILD.get("desktop", CORE)
CHANNEL = "Preview" if PREVIEW else "Desktop"
TITLE = "Toposync " + CHANNEL
HOST = "localhost" if PREVIEW else "127.0.0.1"
PORT = 8010 if PREVIEW else 8000
SUMMARY = f"{TITLE} {VERSION}\nToposync {CORE}"
if PREVIEW:
    SUMMARY += "\n" + BUILD["revision"][:12] + " · " + BUILD["target"]


def verify(file, expected):
    with file.open("rb") as data:
        if hashlib.file_digest(data, "sha256").hexdigest() != expected:
            raise ValueError("Payload mismatch")


def binaries():
    checksums = BUILD if PREVIEW else json.loads(Path(__file__).with_name("media.json").read_text())
    engine = (
        Path(sys.prefix).parent
        / "media"
        / ("mediamtx.exe" if sys.platform == "win32" else "mediamtx")
    )
    ffmpeg = engine.with_name("ffmpeg" + engine.suffix)
    verify(ffmpeg, checksums["ffmpeg"])
    verify(engine, checksums["mediamtx"])
    return ffmpeg, engine


def configure_media():
    try:
        ffmpeg, engine = binaries()
    except (OSError, ValueError, KeyError, TypeError):
        # Keep the application usable, without falling back to an unverified
        # executable or downloading a replacement on startup.
        unavailable = str(Path(__file__) / "unavailable")
        os.environ.update(
            TOPOSYNC_STREAMING_FFMPEG_PATH=unavailable,
            TOPOSYNC_STREAMING_ENGINE_PATH=unavailable,
        )
        print("Media verification failed. Reinstall Toposync Desktop to restore video.", file=sys.stderr)
        return False
    os.environ.update(
        TOPOSYNC_STREAMING_FFMPEG_PATH=str(ffmpeg),
        TOPOSYNC_STREAMING_ENGINE_PATH=str(engine),
        PATH=str(engine.parent) + os.pathsep + os.environ.get("PATH", ""),
    )
    return True
