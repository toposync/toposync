"""Produce one portable wheel set from an immutable, tracked source tree."""

import hashlib
import json
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path
from email.parser import BytesParser

import tomlkit
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[2]
EXTENSIONS = "structural models home_assistant images cameras ptz_attention vision spatial_video ai cinematic streaming".split()


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def build(output):
    revision = git("rev-parse", "HEAD")
    base = tomlkit.loads(git("show", revision + ":packages/toposync/pyproject.toml"))["project"]["version"]
    version = base + ".dev" + git("show", "-s", "--format=%ct", revision) + "+g" + revision[:12]
    output.mkdir()
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        tree = Path(temp) / "source"
        archive = Path(temp) / "source.tar"
        git("archive", "-o", str(archive), revision)
        with tarfile.open(archive) as files:
            files.extractall(tree, filter="data")
        projects = [
            tree,
            tree / "packages/toposync",
            *(tree / "extensions" / x for x in EXTENSIONS),
        ]
        names = set()
        for folder in projects:
            file = folder / "pyproject.toml"
            config = tomlkit.loads(file.read_text())
            project = config["project"]
            names.add(project["name"])
            project["version"] = version
            for dependencies in [
                project["dependencies"],
                *project.get("optional-dependencies", {}).values(),
            ]:
                for i, value in enumerate(dependencies):
                    dep = Requirement(value)
                    if dep.name.startswith("toposync"):
                        extras = "[" + ",".join(sorted(dep.extras)) + "]" if dep.extras else ""
                        marker = "; " + str(dep.marker) if dep.marker else ""
                        dependencies[i] = dep.name + extras + "==" + version + marker
            file.write_text(tomlkit.dumps(config))
        subprocess.run(["npm", "ci"], cwd=tree, check=True)
        sys.path.insert(0, str(tree / "scripts"))
        import test_distribution_install as distribution

        distribution._build_frontends()
        distribution._build_wheelhouse(output)
        for extension in sorted(set(EXTENSIONS) - set(distribution.DEFAULT_EXTENSION_NAMES)):
            subprocess.run(
                [
                    "uv",
                    "build",
                    "--wheel",
                    "--out-dir",
                    str(output),
                    str(tree / "extensions" / extension),
                ],
                check=True,
            )
    wheels = {}
    external = {"PySide6-Essentials==6.8.3", "imageio-ffmpeg==0.6.0"}
    for file in sorted(output.glob("*.whl")):
        with zipfile.ZipFile(file) as wheel:
            meta = BytesParser().parsebytes(
                wheel.read(next(n for n in wheel.namelist() if n.endswith(".dist-info/METADATA")))
            )
            name = meta["Name"]
            if (
                meta["Version"] != version
                or name not in names
                or name in wheels
                or not file.name.endswith("-none-any.whl")
            ):
                raise ValueError(file)
            for value in meta.get_all("Requires-Dist", []):
                dep = Requirement(value)
                if dep.marker and "extra" in str(dep.marker):
                    continue
                if dep.name.startswith("toposync"):
                    if dep.name not in names or str(dep.specifier) != "==" + version:
                        raise ValueError(value)
                else:
                    external.add(value)
            wheels[name] = dict(
                file=file.name, sha256=hashlib.sha256(file.read_bytes()).hexdigest()
            )
    if set(wheels) != names:
        raise ValueError("Incomplete distribution")
    (output / "external.in").write_text("\n".join(sorted(external)) + "\n")
    (output / "manifest.json").write_text(
        json.dumps(dict(revision=revision, version=version, wheels=wheels), indent=2)
    )


if __name__ == "__main__":
    build(Path(sys.argv[1]).resolve())
