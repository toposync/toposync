from __future__ import annotations

from pathlib import Path
import fnmatch
import re
import shlex
import tomllib

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


ROOT = Path(__file__).resolve().parents[1]


def test_runtime_images_bundle_ptz_attention_extension() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert dockerfile.count("uv build --wheel --out-dir /wheelhouse extensions/ptz_attention") == 1
    assert dockerfile.count("/wheelhouse/toposync_ext_ptz_attention-*.whl") == 2


def test_runtime_images_bundle_go2rtc_for_mse() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert "FROM python:3.12-slim-bookworm AS go2rtc-build" in dockerfile
    assert "ARG GO2RTC_VERSION=" in dockerfile
    assert "toposync_ext_streaming-*.whl" in dockerfile
    assert "go2rtc_linux_{arch}" in dockerfile
    assert "ENV TOPOSYNC_STREAMING_GO2RTC_PATH=/usr/local/bin/go2rtc" in dockerfile
    assert dockerfile.count("COPY --from=go2rtc-build /go2rtc/go2rtc /usr/local/bin/go2rtc") == 2
    assert 'amd64|x86_64) go2rtc_arch="amd64"' in dockerfile
    assert 'aarch64|arm64) go2rtc_arch="arm64"' in dockerfile


@pytest.mark.parametrize("filename", ["Dockerfile", "Dockerfile.registry"])
def test_runtime_images_prepare_verified_mediamtx_for_both_targets(filename: str) -> None:
    dockerfile = (ROOT / filename).read_text(encoding="utf-8")
    installer = dockerfile.split("python - <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    compile(installer, filename, "exec")
    assert "from toposync_ext_streaming.streaming.mediamtx_binary import extract_mediamtx_binary" in installer
    assert 'shutil.copy(verified, "/go2rtc/mediamtx")' in installer
    assert dockerfile.count("COPY --from=go2rtc-build /go2rtc/mediamtx /usr/local/bin/mediamtx") == 2
    assert dockerfile.count("ENV TOPOSYNC_STREAMING_ENGINE_PATH=/usr/local/bin/mediamtx") == 2


def test_runtime_cpu_bundles_rfdetr_local_build_toolchain() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    runtime_cpu = dockerfile.split("AS runtime-cpu", 1)[1].split(
        "AS runtime-cuda",
        1,
    )[0]

    for package_name in (
        "build-essential",
        "cmake",
        "ninja-build",
        "git",
        "pkg-config",
        "curl",
    ):
        assert package_name in runtime_cpu
    assert "python3-dev" not in runtime_cpu


@pytest.mark.parametrize("variant", ["cpu", "cuda"])
def test_source_runtime_explicitly_installs_all_built_first_party_dependencies(variant: str) -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    build_paths = re.findall(r"uv build --wheel --out-dir /wheelhouse ([^\s\\]+)", dockerfile)
    projects = {}
    for directory in build_paths:
        project = tomllib.loads((ROOT / directory / "pyproject.toml").read_text())["project"]
        projects[canonicalize_name(project["name"])] = project
    stage = dockerfile.split(f"AS runtime-{variant}", 1)[1].split("\nFROM ", 1)[0]
    defaults = {}
    for key in ("TOPOSYNC_INSTALL_WHEEL", "TOPOSYNC_BUNDLE_WHEELS"):
        value = re.search(rf"^ARG {key}=(.+)$", stage, re.MULTILINE)
        assert value is not None
        defaults[key] = shlex.split(shlex.split(value.group(1))[0])
    selected = {}
    for key, patterns in defaults.items():
        selected[key] = {
            name for name, project in projects.items()
            if any(fnmatch.fnmatchcase(
                f"/wheelhouse/{name.replace('-', '_')}-{project['version']}-py3-none-any.whl", pattern
            ) for pattern in patterns)
        }
    expected_selector = "toposync" if variant == "cpu" else "toposync-vision-cuda"
    assert selected["TOPOSYNC_INSTALL_WHEEL"] == {expected_selector}
    explicit = set.union(*selected.values())
    # --find-links não dá preferência ao fonte quando o índice tem a mesma versão.
    # A receita deve fornecer caminhos explícitos para toda a árvore first-party construída.
    required = {expected_selector, "toposync-streaming"}
    pending = list(required)
    while pending:
        project = projects[pending.pop()]
        for raw in project.get("dependencies", []):
            dependency = canonicalize_name(Requirement(raw).name)
            if dependency in projects and dependency not in required:
                required.add(dependency)
                pending.append(dependency)
    assert required <= explicit, f"Source dependencies can resolve from the index: {sorted(required - explicit)}"
    unselected_selectors = {"toposync", "toposync-vision-cuda", "toposync-vision-directml"} - {expected_selector}
    assert not explicit.intersection(unselected_selectors)
