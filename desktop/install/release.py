"""Refresh Desktop locks after PyPI publication, or check them before packaging."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import tomllib

ROOT = Path(__file__).resolve().parents[2]
TARGETS = {
    "windows": "x86_64-pc-windows-msvc",
    "mac": "aarch64-apple-darwin",
    "linux": "x86_64-manylinux_2_39",
}


def check(tag):
    bundle = tomllib.loads((ROOT / "packages/toposync/pyproject.toml").read_text())["project"]
    version = bundle["version"]
    desktop_tag = re.fullmatch(rf"desktop-v{re.escape(version)}(?:-build\.[1-9][0-9]*)?", tag)
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) or (
        tag != f"toposync-v{version}" and not desktop_tag
    ):
        raise ValueError(f"Unexpected release tag: {tag}")
    desktop = tomllib.loads((ROOT / "desktop/pyproject.toml").read_text())["project"]
    pin = f"toposync=={version}"
    if desktop["version"] != version or pin not in desktop["dependencies"]:
        raise ValueError("Desktop version does not match the application")
    required = {pin, *(d for d in bundle["dependencies"] if d.startswith("toposync-"))}
    for platform in TARGETS:
        lock = ROOT / f"desktop/install/{platform}.txt"
        pins = {line.split()[0] for line in lock.read_text().splitlines() if line.startswith("toposync")}
        if pins != required or not all(p.endswith("==" + version) for p in pins):
            raise ValueError(f"{platform}: check Toposync pins: {pins ^ required}")
    return version


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    if args.refresh:
        for platform, target in TARGETS.items():
            subprocess.run(
                ["uv", "pip", "compile", "desktop/pyproject.toml", "--no-sources",
                 "--python-version", "3.12", "--python-platform", target, "--generate-hashes",
                 "--no-header", "-q", "-o", f"desktop/install/{platform}.txt"],
                check=True, cwd=ROOT, env=dict(os.environ, MACOSX_DEPLOYMENT_TARGET="14.0"),
            )
    print(check(args.tag))
