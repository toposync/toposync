"""Build in a fresh directory outside the checkout with Python 3.12 and uv."""

import hashlib
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

from native import install, media_checksums

here = Path(__file__).resolve().parent
platform, destination, *common = sys.argv[1:]
dest = Path(destination).resolve()
dest.mkdir()
url, digest = json.loads((here / "python.json").read_text())[platform]
archive = dest.parent / (platform + ".tgz")
subprocess.run(["curl", "-fsSL", "--retry", "3", url, "-o", str(archive)], check=True)
if hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
    raise ValueError("Python archive digest mismatch")
with tarfile.open(archive) as bundle:
    bundle.extractall(
        dest, members=(m for m in bundle if "terminfo" not in m.name.split("/")), filter="data"
    )
site = (
    dest
    / "python"
    / ("Lib/site-packages" if platform == "windows" else "lib/python3.12/site-packages")
)
target = dict(
    windows="x86_64-pc-windows-msvc", linux="x86_64-manylinux_2_39", mac="aarch64-apple-darwin"
)[platform]
if common:
    (site / "toposync_desktop").mkdir(parents=True)
    install(Path(common[0]).resolve(), platform, target, dest, site)
    sys.exit()
subprocess.run(
    [
        "uv",
        "pip",
        "install",
        "--python",
        sys.executable,
        "--python-platform",
        target,
        "--require-hashes",
        "--link-mode",
        "copy",
        "--target",
        str(site),
        "-r",
        str(here / (platform + ".txt")),
    ],
    env=dict(os.environ, MACOSX_DEPLOYMENT_TARGET="14.0"),
    check=True,
)
(site / "toposync_desktop").mkdir()
(site / "toposync_desktop/media.json").write_text(json.dumps(media_checksums(platform, dest, site)))
