"""Verify public GHCR images. Only the release workflow may opt in to copying tags."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

IMAGE = "ghcr.io/toposync/toposync"
REGISTRY = "https://ghcr.io/v2/toposync/toposync"
MEDIA = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
EXAMPLE_FILES = (
    "docker-compose.yml",
    "docker-compose.cuda.yml",
    "docker-compose.cuda-cdi.yml",
    "scripts/check_docker_registry_image.py",
    *(
        f"{directory}/installation/{guide}.mdx"
        for directory in (
            "docs-site/docs",
            "docs-site/i18n/pt-BR/docusaurus-plugin-content-docs/current",
        )
        for guide in ("docker", "docker-cpu", "docker-cuda", "processing-server-docker")
    ),
)


def update_examples(root: Path, version: str) -> None:
    pin = re.compile(r"(?<=ghcr\.io/toposync/toposync:)[0-9]+\.[0-9]+\.[0-9]+(?![0-9.])")
    changes = []
    for file in EXAMPLE_FILES:
        path = root / file
        original = path.read_text(encoding="utf-8")
        if path.name == "docker.mdx":
            marker = re.compile(r"(?<![\w.])[0-9]+\.[0-9]+\.[0-9]+(?=\.[^0-9])")
        else:
            marker = pin
        matches = marker.findall(original)
        if not matches or any(version_tuple(old) > version_tuple(version) for old in matches):
            raise RuntimeError(f"Missing or newer image pin in {file}")
        updated = marker.sub(version, original)
        if original != updated:
            changes.append((path, updated))
    for path, updated in changes:
        path.write_text(updated, encoding="utf-8")
        print(path.relative_to(root))


def version_tuple(value: str) -> tuple[int, ...]:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
        raise ValueError(f"Expected a release version, got {value!r}")
    return tuple(map(int, value.split(".")))


def check_digest(value: str) -> str:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise ValueError("Expected a SHA-256 image digest")
    return value


def report(message: str) -> None:
    print(message, flush=True)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as output:
            print(message, file=output)


class Registry:
    """Anonymous reads even when the promotion job is logged in to Docker."""

    def __init__(self) -> None:
        with urllib.request.urlopen(
            "https://ghcr.io/token?service=ghcr.io&scope=repository:toposync/toposync:pull",
            timeout=30,
        ) as response:
            self.token = json.load(response)["token"]

    def request(self, path: str, method: str = "GET"):
        request = urllib.request.Request(f"{REGISTRY}/{path}", method=method)
        request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        if path.startswith("manifests/"):
            request.add_header("Accept", MEDIA)
        return urllib.request.urlopen(request, timeout=30)

    def resolve(self, tag: str) -> str | None:
        try:
            with self.request(f"manifests/{tag}", "HEAD") as response:
                return check_digest(response.headers.get("Docker-Content-Digest", ""))
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
            return None

    def read(self, kind: str, digest: str) -> dict:
        with self.request(f"{kind}/{check_digest(digest)}") as response:
            data = response.read()
        if "sha256:" + hashlib.sha256(data).hexdigest() != digest:
            raise RuntimeError(f"Registry returned unexpected content for {digest}")
        return json.loads(data)

    def metadata(self, digest: str) -> tuple[str, str, set[str]]:
        root = self.read("manifests", digest)
        manifests = [root]
        if "manifests" in root:
            manifests = [
                self.read("manifests", entry["digest"])
                for entry in root["manifests"]
                if entry.get("platform", {}).get("os") == "linux"
            ]
        versions = set()
        platforms = set()
        for manifest in manifests:
            config = self.read("blobs", manifest["config"]["digest"])
            labels = config["config"]["Labels"]
            versions.add(
                (
                    labels["org.opencontainers.image.version"],
                    labels["org.opencontainers.image.revision"],
                )
            )
            platforms.add(f"{config['os']}/{config['architecture']}")
        if len(versions) != 1:
            raise RuntimeError(f"Inconsistent or absent release labels for {digest}")
        version, revision = versions.pop()
        return version, revision, platforms


def copy_tag(tag: str, digest: str) -> None:
    subprocess.run(
        [
            "docker",
            "buildx",
            "imagetools",
            "create",
            "--prefer-index=false",
            "--tag",
            f"{IMAGE}:{tag}",
            f"{IMAGE}@{digest}",
        ],
        check=True,
    )


def verify_group(registry: Registry, targets: dict[str, str], *, wait: bool) -> None:
    for tag, digest in targets.items():
        for delay in [0, 2, 4, 8, 16] if wait else [0]:
            if delay:
                time.sleep(delay)
            actual = registry.resolve(tag)
            if actual == digest:
                report(f"- Verified `{tag}` → `{digest}`")
                break
        else:
            raise RuntimeError(f"{tag}: expected {digest}, found {actual or 'missing'}")


def pull_exact(version: str) -> None:
    with tempfile.TemporaryDirectory() as config:
        for suffix in ("", "-cuda"):
            subprocess.run(
                [
                    "docker",
                    "--config",
                    config,
                    "pull",
                    "--platform",
                    "linux/amd64",
                    f"{IMAGE}:{version}{suffix}",
                ],
                check=True,
            )


def release(
    registry: Registry, version: str, revision: str, cpu: str, cuda: str, *, promote: bool = False
) -> None:
    requested = version_tuple(version)
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Expected the full Git commit SHA")
    minor = version.rsplit(".", 1)[0]
    exact = {version: check_digest(cpu), version + "-cuda": check_digest(cuda)}
    aliases = {minor: cpu, minor + "-cuda": cuda, "latest": cpu, "cuda": cuda}
    report(f"### Docker {version} · {revision}")
    metadata = {}
    for digest, required in [(cpu, {"linux/amd64", "linux/arm64"}), (cuda, {"linux/amd64"})]:
        metadata[digest] = registry.metadata(digest)
        if metadata[digest] != (version, revision, required):
            raise RuntimeError(f"Unexpected version, revision or platforms for {digest}")
    if not promote:
        verify_group(registry, exact | aliases, wait=False)
        return

    # Inspect every destination before the first write, including mutable aliases.
    previous = {tag: registry.resolve(tag) for tag in exact | aliases}
    for tag, old in previous.items():
        report(f"- Before `{tag}` → `{old or 'missing'}`")
    for tag, target in (exact | aliases).items():
        old = previous[tag]
        if old is None or old == target:
            continue
        if tag in exact:
            raise RuntimeError(f"Refusing to overwrite immutable tag {tag}")
        if old not in metadata:
            metadata[old] = registry.metadata(old)
        if version_tuple(metadata[old][0]) >= requested:
            raise RuntimeError(f"Refusing to replace {tag} at version {metadata[old][0]}")

    for group in (exact, aliases):
        for tag, digest in group.items():
            current = registry.resolve(tag)
            if current == digest:
                continue
            if current != previous[tag]:
                raise RuntimeError(f"Concurrent change to {tag}, stopping promotion")
            copy_tag(tag, digest)
        verify_group(registry, group, wait=True)
        if group is exact:
            pull_exact(version)
    verify_group(registry, exact | aliases, wait=False)
    report("**Published** · verified anonymous pulls and all six public tags.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("version", "revision", "cpu-digest", "cuda-digest"):
        parser.add_argument("--" + flag, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--promote", action="store_true")
    mode.add_argument("--update-examples", action="store_true")
    args = parser.parse_args()
    if args.promote and (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("GITHUB_JOB") != "promote"
        or os.environ.get("GITHUB_REF") != f"refs/tags/toposync-v{args.version}"
        or os.environ.get("GITHUB_SHA") != args.revision
    ):
        parser.error("Promotion requires the matching GitHub release tag and promotion job")
    try:
        release(
            Registry(),
            args.version,
            args.revision,
            args.cpu_digest,
            args.cuda_digest,
            promote=args.promote,
        )
        if args.update_examples:
            update_examples(Path(__file__).resolve().parents[1], args.version)
    except Exception:
        if args.promote:
            report(
                "**Incomplete** · inspect destinations above and retry only failed jobs with the original digests."
            )
        raise


if __name__ == "__main__":
    main()
