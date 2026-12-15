# syntax=docker/dockerfile:1.7

FROM node:20-bookworm-slim AS frontend-build

WORKDIR /src
COPY . .

RUN npm ci
RUN npm run build:extensions
RUN npm run build:frontend
RUN rm -rf node_modules frontend/node_modules extensions/*/ui/node_modules


FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS wheel-build

WORKDIR /src
COPY --from=frontend-build /src /src

RUN mkdir -p /wheelhouse \
 && uv build --wheel --out-dir /wheelhouse . \
 && uv build --wheel --out-dir /wheelhouse packages/toposync \
 && uv build --wheel --out-dir /wheelhouse packages/toposync-streaming \
 && uv build --wheel --out-dir /wheelhouse packages/toposync-vision-cuda \
 && uv build --wheel --out-dir /wheelhouse extensions/structural \
 && uv build --wheel --out-dir /wheelhouse extensions/models \
 && uv build --wheel --out-dir /wheelhouse extensions/images \
 && uv build --wheel --out-dir /wheelhouse extensions/home_assistant \
 && uv build --wheel --out-dir /wheelhouse extensions/cameras \
 && uv build --wheel --out-dir /wheelhouse extensions/cinematic \
 && uv build --wheel --out-dir /wheelhouse extensions/ptz_attention \
 && uv build --wheel --out-dir /wheelhouse extensions/vision \
 && uv build --wheel --out-dir /wheelhouse extensions/spatial_video \
 && uv build --wheel --out-dir /wheelhouse extensions/streaming


FROM python:3.12-slim-bookworm AS go2rtc-build

ARG BUILD_ARCH
ARG TARGETARCH
ARG GO2RTC_VERSION=

COPY --from=wheel-build /wheelhouse /wheelhouse

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates \
 && rm -rf /var/lib/apt/lists/*

RUN set -e; \
  build_arch="${BUILD_ARCH:-${TARGETARCH:-$(uname -m)}}"; \
  case "${build_arch}" in \
    amd64|x86_64) go2rtc_arch="amd64" ;; \
    aarch64|arm64) go2rtc_arch="arm64" ;; \
    *) echo "Unsupported architecture for go2rtc: ${build_arch}" >&2; exit 1 ;; \
  esac; \
  GO2RTC_ARCH="${go2rtc_arch}" GO2RTC_VERSION="${GO2RTC_VERSION}" python - <<'PY'
import glob
import os
import re
import shutil
import stat
import urllib.request
import zipfile


def wheel_go2rtc_version() -> str:
    for wheel_path in sorted(glob.glob("/wheelhouse/toposync_ext_streaming-*.whl")):
        with zipfile.ZipFile(wheel_path) as wheel:
            source = wheel.read("toposync_ext_streaming/streaming/__init__.py").decode("utf-8")
        match = re.search(r'^GO2RTC_VERSION\s*=\s*"([^"]+)"', source, re.MULTILINE)
        if match:
            return match.group(1)
    return ""


arch = os.environ["GO2RTC_ARCH"]
version = os.environ.get("GO2RTC_VERSION") or wheel_go2rtc_version() or "v1.9.14"
target = "/go2rtc/go2rtc"
temp_path = f"{target}.download"
url = f"https://github.com/AlexxIT/go2rtc/releases/download/{version}/go2rtc_linux_{arch}"
os.makedirs(os.path.dirname(target), exist_ok=True)
request = urllib.request.Request(
    url,
    headers={"user-agent": "toposync-docker/1.0", "accept": "*/*"},
    method="GET",
)
with urllib.request.urlopen(request, timeout=60.0) as response, open(temp_path, "wb") as writer:
    shutil.copyfileobj(response, writer)
os.replace(temp_path, target)
mode = os.stat(target).st_mode
os.chmod(target, mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

# Use the release and checksum verification from the selected streaming wheel.
import sys
from pathlib import Path

(wheel,) = glob.glob("/wheelhouse/toposync_ext_streaming-*.whl")
sys.path.insert(0, wheel)
from toposync_ext_streaming.streaming.mediamtx_binary import extract_mediamtx_binary
from toposync_ext_streaming.streaming.platform import MediaMTXPlatform

machine = "x64" if arch == "amd64" else "arm64"
platform = MediaMTXPlatform("linux", machine, "linux-" + machine, "mediamtx")
verified = extract_mediamtx_binary(data_dir=Path("/tmp"), platform=platform)
shutil.copy(verified, "/go2rtc/mediamtx")
PY


FROM python:3.12-slim-bookworm@sha256:34386ef0cb081344d7ec1c103ba398e6e9f64e9ab3a1509accc92a4e24a07258 AS runtime-cpu

ARG TOPOSYNC_INSTALL_WHEEL="/wheelhouse/toposync-*.whl"
ARG TOPOSYNC_BUNDLE_WHEELS="/wheelhouse/toposync_core-*.whl /wheelhouse/toposync_ext_structural-*.whl /wheelhouse/toposync_ext_models-*.whl /wheelhouse/toposync_ext_home_assistant-*.whl /wheelhouse/toposync_ext_images-*.whl /wheelhouse/toposync_ext_cameras-*.whl /wheelhouse/toposync_ext_ptz_attention-*.whl /wheelhouse/toposync_ext_vision-*.whl /wheelhouse/toposync_ext_spatial_video-*.whl /wheelhouse/toposync_ext_cinematic-*.whl /wheelhouse/toposync_ext_streaming-*.whl /wheelhouse/toposync_streaming-*.whl"
ARG TOPOSYNC_EXTRA_WHEELS=""
ARG TOPOSYNC_EXTRA_PIP_PACKAGES=""
ARG TOPOSYNC_APT_PACKAGES=""

COPY requirements/runtime-cpu.txt /opt/toposync/requirements.txt
COPY requirements/runtime-cpu.constraints.txt /opt/toposync/constraints.txt

WORKDIR /srv/toposync
ENV PIP_CONSTRAINT=/opt/toposync/constraints.txt
ENV PYTHONUNBUFFERED=1
ENV PIP_NO_CACHE_DIR=1
ENV VIRTUAL_ENV=/opt/toposync/.venv
ENV PATH="/opt/toposync/.venv/bin:${PATH}"
ENV TOPOSYNC_DATA_DIR=/data
ENV TOPOSYNC_STREAMING_ENGINE_CACHE_DIR=/data/runtime
ENV TOPOSYNC_STREAMING_ENGINE_PATH=/usr/local/bin/mediamtx
ENV TOPOSYNC_STREAMING_GO2RTC_PATH=/usr/local/bin/go2rtc

COPY --from=wheel-build /wheelhouse /wheelhouse
COPY --from=go2rtc-build /go2rtc/go2rtc /usr/local/bin/go2rtc
COPY --from=go2rtc-build /go2rtc/mediamtx /usr/local/bin/mediamtx

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates tini ffmpeg \
    build-essential \
    cmake \
    ninja-build \
    git \
    pkg-config \
    curl \
    ${TOPOSYNC_APT_PACKAGES} \
 && rm -rf /var/lib/apt/lists/* \
 && python -m venv "${VIRTUAL_ENV}" \
 && "${VIRTUAL_ENV}/bin/python" -m pip install --upgrade pip==26.0.1 \
 && "${VIRTUAL_ENV}/bin/python" -m pip install --require-hashes -r /opt/toposync/requirements.txt \
 && "${VIRTUAL_ENV}/bin/python" -m pip install --find-links=/wheelhouse ${TOPOSYNC_BUNDLE_WHEELS} ${TOPOSYNC_INSTALL_WHEEL} ${TOPOSYNC_EXTRA_WHEELS} ${TOPOSYNC_EXTRA_PIP_PACKAGES} \
 && "${VIRTUAL_ENV}/bin/python" -m pip check \
 && "${VIRTUAL_ENV}/bin/python" -m pip inspect > /opt/toposync/installed.json \
 && rm -rf /wheelhouse

EXPOSE 8000
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=5 CMD "${VIRTUAL_ENV}/bin/python" -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3).status == 200 else 1)"

ENTRYPOINT ["tini", "--"]
CMD ["toposync", "serve", "--host", "0.0.0.0", "--port", "8000", "--data-dir", "/data"]


FROM nvidia/cuda:13.0.2-cudnn-runtime-ubuntu24.04@sha256:14d94b039cb94bbd5da559f303b46bc4b0d5d6c24ab1a9d7b186e566ed3400dc AS runtime-cuda

ARG TOPOSYNC_INSTALL_WHEEL="/wheelhouse/toposync_vision_cuda-*.whl"
ARG TOPOSYNC_BUNDLE_WHEELS="/wheelhouse/toposync_core-*.whl /wheelhouse/toposync_ext_structural-*.whl /wheelhouse/toposync_ext_models-*.whl /wheelhouse/toposync_ext_home_assistant-*.whl /wheelhouse/toposync_ext_images-*.whl /wheelhouse/toposync_ext_cameras-*.whl /wheelhouse/toposync_ext_ptz_attention-*.whl /wheelhouse/toposync_ext_vision-*.whl /wheelhouse/toposync_ext_spatial_video-*.whl /wheelhouse/toposync_ext_cinematic-*.whl /wheelhouse/toposync_ext_streaming-*.whl /wheelhouse/toposync_streaming-*.whl"
ARG TOPOSYNC_EXTRA_WHEELS=""
ARG TOPOSYNC_EXTRA_PIP_PACKAGES=""
ARG TOPOSYNC_APT_PACKAGES=""

COPY requirements/runtime-cuda.txt /opt/toposync/requirements.txt
COPY requirements/runtime-cuda.constraints.txt /opt/toposync/constraints.txt

WORKDIR /srv/toposync
ENV PIP_CONSTRAINT=/opt/toposync/constraints.txt
ENV PYTHONUNBUFFERED=1
ENV PIP_NO_CACHE_DIR=1
ENV VIRTUAL_ENV=/opt/toposync/.venv
ENV PATH="/opt/toposync/.venv/bin:${PATH}"
ENV TOPOSYNC_DATA_DIR=/data
ENV TOPOSYNC_STREAMING_ENGINE_CACHE_DIR=/data/runtime
ENV TOPOSYNC_STREAMING_ENGINE_PATH=/usr/local/bin/mediamtx
ENV TOPOSYNC_STREAMING_GO2RTC_PATH=/usr/local/bin/go2rtc

COPY --from=wheel-build /wheelhouse /wheelhouse
COPY --from=go2rtc-build /go2rtc/go2rtc /usr/local/bin/go2rtc
COPY --from=go2rtc-build /go2rtc/mediamtx /usr/local/bin/mediamtx

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates python3 python3-venv python3-pip python3-dev tini ffmpeg build-essential cmake ninja-build git pkg-config curl ${TOPOSYNC_APT_PACKAGES} \
 && rm -rf /var/lib/apt/lists/* \
 && python3 -m venv "${VIRTUAL_ENV}" \
 && "${VIRTUAL_ENV}/bin/python" -m pip install --upgrade pip==26.0.1 \
 && "${VIRTUAL_ENV}/bin/python" -m pip install --require-hashes -r /opt/toposync/requirements.txt \
 && "${VIRTUAL_ENV}/bin/python" -m pip install --find-links=/wheelhouse ${TOPOSYNC_BUNDLE_WHEELS} ${TOPOSYNC_INSTALL_WHEEL} ${TOPOSYNC_EXTRA_WHEELS} ${TOPOSYNC_EXTRA_PIP_PACKAGES} \
 && "${VIRTUAL_ENV}/bin/python" -m pip check \
 && "${VIRTUAL_ENV}/bin/python" -m pip inspect > /opt/toposync/installed.json \
 && rm -rf /wheelhouse

EXPOSE 8000
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=5 CMD "${VIRTUAL_ENV}/bin/python" -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3).status == 200 else 1)"

ENTRYPOINT ["tini", "--"]
CMD ["toposync", "serve", "--host", "0.0.0.0", "--port", "8000", "--data-dir", "/data"]
