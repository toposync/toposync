"""Source declarations and build checks shared by the product channels."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tomllib
import zipfile
from importlib.metadata import PathDistribution
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
CHANNELS = {
    "default": (("toposync",), ()),
    "streaming": (("toposync-streaming",), ()),
    "streaming-ai": (("toposync-streaming",), ("ai",)),
    "cuda": (("toposync-vision-cuda",), ()),
    "directml": (("toposync-vision-directml",), ()),
    "docker-cpu": (("toposync", "toposync-streaming"), ()),
    "docker-cuda": (("toposync-vision-cuda",), ("streaming",)),
    "preview": (("toposync",), ("ai", "cinematic")),
}
GROUP = "toposync.extensions"


def project(folder: Path) -> dict:
    with (folder / "pyproject.toml").open("rb") as handle:
        return tomllib.load(handle)["project"]


def extension_names(channel: str) -> tuple[str, ...]:
    bundles, additions = CHANNELS[channel]
    names = []
    for bundle in bundles:
        for requirement in project(ROOT / "packages" / bundle)["dependencies"]:
            match = re.match(r"\s*toposync-ext-([\w.-]+)", requirement, re.IGNORECASE)
            if match:
                names.append(match[1].lower().replace("-", "_"))
    return tuple(dict.fromkeys([*names, *additions]))


def projects(channel: str) -> list[Path]:
    bundles, _ = CHANNELS[channel]
    return [
        ROOT,
        *(ROOT / "packages" / bundle for bundle in bundles),
        *(ROOT / "extensions" / name for name in extension_names(channel)),
    ]


def manifest(name: str) -> dict:
    file = ROOT / "extensions" / name / "src" / f"toposync_ext_{name}" / "extension.json"
    return json.loads(file.read_text(encoding="utf-8"))


def build_frontends() -> None:
    for target in ("build:frontend", "build:extensions"):
        subprocess.run(["npm", "run", target], cwd=ROOT, check=True)


def check_hook(folder: Path) -> None:
    hook = folder / "hatch_build.py"
    if (
        not hook.is_file()
        or hook.read_bytes() != (ROOT / "hatch_build_extension_ui.py").read_bytes()
    ):
        raise ValueError(f"{folder.name}: refresh hatch_build.py from hatch_build_extension_ui.py")


def build_wheelhouse(output: Path, folders: list[Path]) -> None:
    for folder in dict.fromkeys(folders):
        if folder.parent == ROOT / "extensions":
            check_hook(folder)
        subprocess.run(
            ["uv", "build", "--wheel", "--out-dir", str(output), str(folder)], cwd=ROOT, check=True
        )


def _assets(folder: Path, name: str, label: str) -> dict[str, str]:
    if name == "toposync-core":
        source = folder / "frontend/dist"
        prefix = "toposync/_frontend/dist"
        entry = "index.html"
    else:
        frontend = manifest(folder.name).get("frontend")
        if frontend is None:
            return {}
        entry = frontend.get("remote_entry") if isinstance(frontend, dict) else None
        if (
            not isinstance(entry, str)
            or not entry.strip()
            or "\\" in entry
            or ".." in entry.split("/")
            or PurePosixPath(entry).is_absolute()
        ):
            raise ValueError(f"{label}: invalid frontend.remote_entry")
        prefix = f"toposync_ext_{folder.name}/static"
        source = folder / "src" / prefix
    if not (source / entry).is_file():
        raise ValueError(f"{label}: missing {prefix}/{entry}")
    return {
        f"{prefix}/{file.relative_to(source).as_posix()}": hashlib.sha256(
            file.read_bytes()
        ).hexdigest()
        for file in sorted(source.rglob("*"))
        if file.is_file() and not file.name.startswith(".")
    }


def contract(channel: str, folders: list[Path] | None = None) -> dict:
    """Capture expected identities and built UI bytes independently of the archives."""
    packages = {}
    ids = set()
    entries = set()
    for folder in projects(channel) if folders is None else folders:
        declaration = project(folder)
        name = declaration["name"]
        label = f"{channel}/{name}"
        points = declaration.get("entry-points", {}).get(GROUP, {})
        if folder == ROOT and name != "toposync-core":
            raise ValueError(f"{label}: expected toposync-core")
        if folder.parent == ROOT / "packages" and name != folder.name:
            raise ValueError(f"{label}: expected {folder.name}")
        if name in packages or entries.intersection(points):
            raise ValueError(f"{label}: duplicate package or extension entry point")
        entries.update(points)
        files = {}
        package = {"version": declaration["version"], "entries": points, "files": files}
        if folder.parent == ROOT / "extensions":
            if name != "toposync-ext-" + folder.name.replace("_", "-") or not points:
                raise ValueError(f"{label}: expected extension project and {GROUP} entry point")
            details = manifest(folder.name)
            if details.get("version") != declaration["version"]:
                raise ValueError(f"{label}: manifest version differs from the project")
            identifier = details.get("id")
            if not identifier or identifier in ids:
                raise ValueError(f"{label}: missing or duplicate extension id {identifier}")
            ids.add(identifier)
            package["id"] = identifier
            path = f"toposync_ext_{folder.name}/extension.json"
            files[path] = hashlib.sha256((folder / "src" / path).read_bytes()).hexdigest()
        if folder == ROOT or "id" in package:
            files.update(_assets(folder, name, label))
        packages[name] = package
    return {"channel": channel, "packages": packages}


def verify_wheel(file: Path, label: str, name: str, package: dict) -> None:
    with zipfile.ZipFile(file) as wheel:
        paths = wheel.namelist()
        names = set(paths)
        if len(names) != len(paths):
            raise ValueError(f"{label}: duplicate archive path")
        if any(Path(path).match("toposync-agent*.json") for path in names):
            raise ValueError(f"{label}: contains an agent kit")
        metadata = [path for path in names if path.endswith(".dist-info/METADATA")]
        if len(metadata) != 1:
            raise ValueError(f"{label}: expected one METADATA")
        dist = PathDistribution(zipfile.Path(wheel, metadata[0].removesuffix("METADATA")))
        if dist.name != name or dist.version != package["version"]:
            raise ValueError(f"{label}: unexpected package {dist.name} {dist.version}")
        points = sorted((ep.name, ep.value) for ep in dist.entry_points if ep.group == GROUP)
        if points != sorted(package["entries"].items()):
            raise ValueError(f"{label}: unexpected {GROUP} entry points {points}")
        for path, digest in package["files"].items():
            if path not in names or hashlib.sha256(wheel.read(path)).hexdigest() != digest:
                raise ValueError(f"{label}: missing or altered {path}")
        for prefix in ("toposync/_frontend/dist/", name.replace("-", "_") + "/static/"):
            extra = {p for p in names if p.startswith(prefix) and not p.endswith("/")} - package[
                "files"
            ].keys()
            if extra:
                raise ValueError(f"{label}: unexpected frontend assets {sorted(extra)}")
        if name == "toposync-ext-streaming":
            for tool in ("ffmpeg", "mediamtx"):
                path = f"toposync_ext_streaming/bin/{tool}/LICENSE"
                if path not in names:
                    raise ValueError(f"{label}: missing {path}")
        if name == "toposync-ext-vision":
            if file.stat().st_size >= 100 * 1024 * 1024:
                raise ValueError(f"{label}: wheel exceeds publication size limit")
            if not any(p.startswith("toposync_ext_vision/manifests/") for p in names):
                raise ValueError(f"{label}: missing manifests")
            if any(p.startswith("toposync_ext_vision/models/") for p in names):
                raise ValueError(f"{label}: unexpected models")


def verify_wheelhouse(output: Path, expected: dict) -> list[Path]:
    files = []
    for name, package in expected["packages"].items():
        label = f"{expected['channel']}/{name}"
        wheels = list(output.glob(name.replace("-", "_") + "-*.whl"))
        if len(wheels) != 1:
            raise ValueError(f"{label}: expected one wheel, found {len(wheels)}")
        verify_wheel(wheels[0], label, name, package)
        files.append(wheels[0])
    return files
