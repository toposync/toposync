"""Shared extension hook. Each source distribution carries an identical standalone copy."""

from __future__ import annotations

import json
import shutil
import subprocess
import tomllib
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CustomBuildHook(BuildHookInterface):
    def initialize(self, version: str, build_data: dict[str, object]) -> None:
        root = Path(self.root)
        project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        package = project["name"].replace("-", "_")
        extension = package.removeprefix("toposync_ext_")
        source = root / "src" / package
        manifest = json.loads((source / "extension.json").read_text(encoding="utf-8"))
        frontend = manifest.get("frontend")
        if frontend is not None:
            npm = shutil.which("npm")
            repo = root.parent.parent
            if npm and (root / "ui/package.json").is_file() and (repo / "package.json").is_file():
                subprocess.run(
                    [npm, "run", "build:extension-ui", "--", extension], cwd=repo, check=True
                )
            entry = frontend["remote_entry"]
            if not (source / "static" / entry).is_file():
                raise RuntimeError(
                    f"Missing {package}/static/{entry}. Run npm run build:extension-ui -- {extension}"
                )

        if self.config.get("include-manifests"):
            manifests = root / "manifests"
            if not manifests.is_dir():
                manifests = root / package / "manifests"
            if not manifests.is_dir():
                raise RuntimeError(f"Missing built-in manifest directory for {package}")
            build_data.setdefault("force_include", {})[str(manifests)] = f"{package}/manifests"
