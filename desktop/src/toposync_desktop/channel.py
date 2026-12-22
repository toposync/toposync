"""Verify a first-party channel in its target interpreter, without importing plugins."""

from __future__ import annotations

import hashlib
import json
import re
import sys
import sysconfig
from importlib.metadata import distributions
from pathlib import Path

GROUP = "toposync.extensions"


def verify_files(site: Path, files: dict[str, str], label: str) -> None:
    for name, expected in files.items():
        file = site / name
        if not file.resolve().is_relative_to(site.resolve()) or not file.is_file():
            raise ValueError(f"{label}: missing or invalid file {name}")
        with file.open("rb") as reader:
            if hashlib.file_digest(reader, "sha256").hexdigest() != expected:
                raise ValueError(f"{label}: altered file {name}")


def verify_installation(site: Path, contract: dict) -> None:
    channel = contract["channel"]
    expected = contract["packages"]
    installed = {}
    for dist in distributions(path=[str(site)]):
        name = re.sub("[-_.]+", "-", dist.name.lower())
        points = [(ep.name, ep.value) for ep in dist.entry_points if ep.group == GROUP]
        if not (name == "toposync" or name.startswith("toposync-") or points):
            continue
        if name in installed:
            raise ValueError(f"{channel}/{name}: duplicate distribution")
        installed[name] = (dist.version, sorted(points))
    if installed.keys() != expected.keys():
        raise ValueError(
            f"{channel}: missing packages {sorted(expected.keys() - installed.keys())}, "
            f"unexpected packages {sorted(installed.keys() - expected.keys())}"
        )
    for name, package in expected.items():
        label = f"{channel}/{name}"
        version, points = installed[name]
        if version != package["version"]:
            raise ValueError(f"{label}: expected version {package['version']}, got {version}")
        if points != sorted(package["entries"].items()):
            raise ValueError(f"{label}: unexpected {GROUP} entry points {points}")
        verify_files(site, package["files"], label)


def verify_preview(site: Path, build: dict) -> None:
    expected = build["contract"]
    if expected["channel"] != "preview":
        raise ValueError("preview: invalid channel contract")
    difference = expected["packages"].keys() ^ build["wheels"].keys()
    if difference:
        raise ValueError(
            f"preview: wheel names differ from the source channel {sorted(difference)}"
        )
    verify_installation(site, expected)
    remaining = build["assets"].copy()
    for name, package in expected["packages"].items():
        for path, digest in package["files"].items():
            if remaining.pop(path, None) != digest:
                raise ValueError(f"preview/{name}: inconsistent asset hash for {path}")
    verify_files(site, remaining, "preview")


if __name__ == "__main__":
    verify_installation(Path(sysconfig.get_path("purelib")), json.load(sys.stdin))
