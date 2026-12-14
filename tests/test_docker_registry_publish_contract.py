from __future__ import annotations

import importlib.util
import re
import tomllib
from pathlib import Path
from types import ModuleType


ROOT = Path(__file__).resolve().parents[1]


def _read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def _project_version(path: str) -> str:
    with (ROOT / path).open("rb") as handle:
        return str(tomllib.load(handle)["project"]["version"])


def test_application_bundles_include_ptz_attention() -> None:
    app_version = _project_version("extensions/ptz_attention/pyproject.toml")
    dependency = f'"toposync-ext-ptz-attention=={app_version}"'
    source = 'toposync-ext-ptz-attention = { path = "../../extensions/ptz_attention" }'

    for path in (
        "packages/toposync/pyproject.toml",
        "packages/toposync-vision-cuda/pyproject.toml",
        "packages/toposync-vision-directml/pyproject.toml",
    ):
        project = _read(path)
        assert dependency in project
        assert source in project


def _load_registry_smoke_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "check_docker_registry_image",
        ROOT / "scripts/check_docker_registry_image.py",
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _section(text: str, start: str, end: str | None = None) -> str:
    section = text.split(start, 1)[1]
    if end is not None:
        section = section.split(end, 1)[0]
    return section


def test_registry_dockerfile_installs_public_cpu_streaming_runtime() -> None:
    dockerfile = _read("Dockerfile.registry")
    runtime_cpu = _section(
        dockerfile,
        "AS runtime-cpu",
        "AS runtime-cuda",
    )

    assert 'org.opencontainers.image.source="${TOPOSYNC_IMAGE_SOURCE}"' in runtime_cpu
    assert '"toposync-streaming==${TOPOSYNC_VERSION}"' in runtime_cpu
    assert "toposync-vision-cuda" not in runtime_cpu
    for package_name in (
        "ffmpeg",
        "tini",
        "build-essential",
        "cmake",
        "ninja-build",
        "git",
        "pkg-config",
        "curl",
    ):
        assert package_name in runtime_cpu
    assert "python3-dev" not in runtime_cpu
    assert "COPY --from=go2rtc-build /go2rtc/go2rtc /usr/local/bin/go2rtc" in runtime_cpu


def test_registry_dockerfile_installs_cuda_streaming_without_cpu_bundle() -> None:
    dockerfile = _read("Dockerfile.registry")
    runtime_cuda = _section(
        dockerfile,
        "AS runtime-cuda",
    )

    assert 'org.opencontainers.image.source="${TOPOSYNC_IMAGE_SOURCE}"' in runtime_cuda
    assert '"toposync-vision-cuda==${TOPOSYNC_VERSION}"' in runtime_cuda
    assert '"toposync-ext-streaming==${TOPOSYNC_EXT_STREAMING_VERSION}"' in runtime_cuda
    assert "toposync-streaming==" not in runtime_cuda
    for package_name in ("ffmpeg", "go2rtc", "cmake", "ninja-build", "git", "pkg-config", "curl"):
        assert package_name in runtime_cuda


def test_registry_dockerfile_resolves_go2rtc_from_streaming_extension_wheel() -> None:
    dockerfile = _read("Dockerfile.registry")
    go2rtc_stage = _section(
        dockerfile,
        "FROM python:3.12-slim-bookworm AS go2rtc-build",
        "AS runtime-cpu",
    )

    assert "ARG GO2RTC_VERSION" in go2rtc_stage
    assert (
        "python -m pip download --no-deps --dest /tmp/streaming-wheel "
        '"toposync-ext-streaming==${TOPOSYNC_EXT_STREAMING_VERSION}"'
    ) in go2rtc_stage
    assert "GO2RTC_VERSION" in go2rtc_stage
    assert "toposync_ext_streaming/streaming/__init__.py" in go2rtc_stage
    assert "go2rtc_linux_{arch}" in go2rtc_stage
    assert 'amd64|x86_64) go2rtc_arch="amd64"' in go2rtc_stage
    assert 'aarch64|arm64) go2rtc_arch="arm64"' in go2rtc_stage


def test_compose_defaults_pull_public_ghcr_images() -> None:
    compose = _read("docker-compose.yml")
    compose_cuda = _read("docker-compose.cuda.yml")
    cdi = _read("docker-compose.cuda-cdi.yml")
    local_build = _read("docker-compose.local-build.yml")
    public_version = _published_image_version()

    assert f"image: ${{TOPOSYNC_IMAGE:-ghcr.io/toposync/toposync:{public_version}}}" in compose
    assert (
        f"image: ${{TOPOSYNC_CUDA_IMAGE:-ghcr.io/toposync/toposync:{public_version}-cuda}}"
        in compose_cuda
    )
    assert f"image: ${{TOPOSYNC_CUDA_IMAGE:-ghcr.io/toposync/toposync:{public_version}-cuda}}" in cdi
    assert "nvidia.com/gpu=all" in cdi and "deploy:" not in cdi and "build:" not in cdi
    assert "NVIDIA_DRIVER_CAPABILITIES: compute,utility,video" in cdi
    assert "image: ${TOPOSYNC_LOCAL_IMAGE:-toposync:local}" in local_build
    assert "target: ${TOPOSYNC_DOCKER_TARGET:-runtime-cpu}" in local_build
    assert re.search(r"(?m)^\s+build:", compose) is None
    assert re.search(r"(?m)^\s+build:", compose_cuda) is None
    assert re.search(r"(?m)^\s+build:", local_build) is not None


def test_docker_publish_workflow_uses_ghcr_tags_and_attestations() -> None:
    workflow = _read(".github/workflows/docker-publish.yml")

    assert 'tags:\n      - "toposync-v*"' in workflow
    assert "workflow_dispatch:" in workflow
    assert "packages: write" in workflow
    assert "attestations: write" in workflow
    assert "id-token: write" in workflow
    assert "docker/login-action@v3" in workflow
    assert "docker/build-push-action@v6" in workflow
    assert "actions/attest-build-provenance@v2" in workflow
    assert "REGISTRY: ghcr.io" in workflow
    assert "IMAGE_NAME: toposync/toposync" in workflow
    assert "platforms: linux/amd64,linux/arm64" in workflow
    assert "platforms: linux/amd64" in workflow
    assert "toposync-streaming" in workflow
    assert "toposync-vision-cuda" in workflow
    assert "toposync-ext-ptz-attention" in workflow
    assert "scripts/promote_docker_images.py --promote" in workflow
    assert "Verify anonymous GHCR pull" in workflow
    assert 'docker logout "${{ env.REGISTRY }}" || true' in workflow
    assert "GHCR package is not public" in workflow
    assert "docker.io" not in workflow
    assert "gcloud" not in workflow.lower()


def _published_image_version() -> str:
    match = re.search(
        r'^DEFAULT_IMAGE = "ghcr\.io/toposync/toposync:(\d+\.\d+\.\d+)"$',
        _read("scripts/check_docker_registry_image.py"),
        re.M,
    )
    assert match is not None
    return match.group(1)


def test_registry_candidate_version_matches_release_inputs() -> None:
    app_version = re.search(r"ARG TOPOSYNC_VERSION=([^\n]+)", _read("Dockerfile.registry")).group(1)
    assert re.fullmatch(r"\d+\.\d+\.\d+", app_version)
    app_project_version = _project_version("packages/toposync/pyproject.toml")
    if ".dev" not in app_project_version:
        assert app_project_version == app_version
    assert _project_version("extensions/streaming/pyproject.toml") == app_project_version
    assert f"ARG TOPOSYNC_EXT_STREAMING_VERSION={app_version}" in _read("Dockerfile.registry")
    assert f'default: "{app_version}"' in _read(".github/workflows/docker-publish.yml")


def test_registry_public_version_defaults_remain_consistent() -> None:
    # Adopt promoted tags only after the registry confirms them.
    app_version = _published_image_version()
    candidate = re.search(r"ARG TOPOSYNC_VERSION=([^\n]+)", _read("Dockerfile.registry")).group(1)
    assert tuple(map(int, app_version.split("."))) <= tuple(map(int, candidate.split(".")))
    expectations = {
        "docs-site/docs/installation/docker-cpu.mdx": [f"ghcr.io/toposync/toposync:{app_version}"],
        "docs-site/docs/installation/docker-cuda.mdx": [
            f"ghcr.io/toposync/toposync:{app_version}-cuda"
        ],
        "docs-site/docs/installation/processing-server-docker.mdx": [
            f"ghcr.io/toposync/toposync:{app_version}",
            f"ghcr.io/toposync/toposync:{app_version}-cuda",
        ],
        "docs-site/i18n/pt-BR/docusaurus-plugin-content-docs/current/installation/docker-cpu.mdx": [
            f"ghcr.io/toposync/toposync:{app_version}"
        ],
        "docs-site/i18n/pt-BR/docusaurus-plugin-content-docs/current/installation/docker-cuda.mdx": [
            f"ghcr.io/toposync/toposync:{app_version}-cuda"
        ],
        "docs-site/i18n/pt-BR/docusaurus-plugin-content-docs/current/installation/processing-server-docker.mdx": [
            f"ghcr.io/toposync/toposync:{app_version}",
            f"ghcr.io/toposync/toposync:{app_version}-cuda",
        ],
    }
    for path, required_snippets in expectations.items():
        text = _read(path)
        for snippet in required_snippets:
            assert snippet in text, f"{path} is missing {snippet!r}"
        examples = re.findall(r"ghcr\.io/toposync/toposync:([0-9]+\.[0-9]+\.[0-9]+(?:-cuda)?)", text)
        assert set(examples) == {item.split(":")[-1] for item in required_snippets}
        assert "0.7.6" not in text
        assert "0.4.6" not in text


def test_registry_smoke_treats_connection_reset_as_startup_transient(monkeypatch) -> None:
    smoke = _load_registry_smoke_script()
    health_attempts = iter([ConnectionResetError("connection reset by peer"), {"status": "ok"}])

    def read_json(_url: str, *, timeout: float = 5.0) -> object:
        result = next(health_attempts)
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(smoke, "_read_json", read_json)
    monkeypatch.setattr(smoke.time, "sleep", lambda _seconds: None)

    smoke._wait_for_health("http://127.0.0.1:1", timeout_s=5.0)


def test_registry_smoke_uses_disposable_docker_volume_for_data() -> None:
    smoke_script = _read("scripts/check_docker_registry_image.py")

    assert "TemporaryDirectory" not in smoke_script
    assert '"docker", "volume", "create", volume_name' in smoke_script
    assert '"docker", "volume", "rm", "-f", volume_name' in smoke_script
    assert 'f"{volume_name}:/data"' in smoke_script


def test_distribution_smokes_require_ptz_attention() -> None:
    registry_smoke = _read("scripts/check_docker_registry_image.py")
    arm64_smoke = _read("scripts/check_arm64_distribution.py")

    assert '"com.toposync.ptz_attention"' in registry_smoke
    assert (
        '_assert_python_distribution(container_id, "toposync-ext-ptz-attention")' in registry_smoke
    )
    assert '"toposync_ext_ptz_attention.plugin"' in registry_smoke
    assert '"com.toposync.ptz_attention"' in arm64_smoke


def test_both_dockerfiles_consume_hashed_variant_recipes():
    for path in ("Dockerfile", "Dockerfile.registry"):
        text = _read(path)
        for variant in ("cpu", "cuda"):
            section = _section(text, f"AS runtime-{variant}")
            if variant == "cpu":
                section = section.split("\nFROM ", 1)[0]
            assert f"COPY requirements/runtime-{variant}.txt /opt/toposync/requirements.txt" in section
            assert f"COPY requirements/runtime-{variant}.constraints.txt /opt/toposync/constraints.txt" in section
            assert "--require-hashes -r /opt/toposync/requirements.txt" in section
            assert "ENV PIP_CONSTRAINT=/opt/toposync/constraints.txt" in section
            assert "pip check" in section
            assert "pip inspect" in section
        assert "nvidia/cuda:13.0.2-cudnn-runtime-ubuntu24.04@sha256:" in text
        assert "python:3.12-slim-bookworm@sha256:" in text
