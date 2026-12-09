"""Storage for downloaded executables, separate from shared application data."""
from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path


def runtime_cache_root(override_name: str, relative_binary: Path, *, install: bool = False) -> Path:
    override = os.getenv(override_name, "").strip()
    if override:
        return Path(override).expanduser().resolve()

    try:
        legacy = Path.home() / ".toposync" / "runtime"
        if (legacy / relative_binary).is_file():
            return legacy
        parent = next(path for path in (legacy, *legacy.parents) if path.exists())
        if parent.is_dir() and os.access(parent, os.W_OK | os.X_OK):
            return legacy
    except (OSError, RuntimeError):
        pass  # Service users may have no accessible home.

    if os.name == "nt":
        base = os.getenv("LOCALAPPDATA") or tempfile.gettempdir()
        return Path(base) / "Toposync" / "runtime"

    # Do not install executables into application data, which may be shared.
    private = Path(tempfile.gettempdir()) / f"toposync-runtime-{os.getuid()}"
    if install:
        private.mkdir(mode=0o700, exist_ok=True)
    try:
        info = private.lstat()
    except FileNotFoundError:
        return private
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(f"Set {override_name} to a private, writable cache directory")
    return private
