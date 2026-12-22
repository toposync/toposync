from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path

import pytest
from packaging.specifiers import SpecifierSet

from desktop.install.preview import pin_manifest
from desktop.src.toposync_desktop.channel import verify_preview
from scripts import test_distribution_install as smoke
from scripts import toposync_distribution as distribution

ROOT = Path(__file__).resolve().parents[1]


def extension(root: Path, name: str, identity: str) -> Path:
    folder = root / "extensions" / name
    source = folder / "src" / f"toposync_ext_{name}"
    (source / "static").mkdir(parents=True)
    (source / "static" / "custom.js").write_bytes(b"ui")
    (source / "extension.json").write_text(
        json.dumps(
            {
                "id": identity,
                "version": "1.0",
                "requires_core_version": ">=1.0",
                "frontend": {"remote_entry": "custom.js"},
            }
        )
    )
    (folder / "pyproject.toml").write_text(
        f'[project]\nname="toposync-ext-{name}"\nversion="1.0"\n'
        f'[project.entry-points."toposync.extensions"]\n{name}="toposync_ext_{name}.plugin:Plugin"\n'
    )
    return folder


def install_fixture(site, name, package):
    module = name.replace("-", "_")
    info = site / (module + "-1.0.dist-info")
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n")
    (info / "entry_points.txt").write_text(
        "[toposync.extensions]\n" + "".join(f"{k} = {v}\n" for k, v in package["entries"].items())
    )
    folder = module.removeprefix("toposync_ext_")
    shutil.copytree(site.parent / "extensions" / folder / "src" / module, site / module)


def test_preview_accepts_added_extension_and_detects_equal_count_replacement(tmp_path, monkeypatch):
    monkeypatch.setattr(distribution, "ROOT", tmp_path)
    folders = [extension(tmp_path, "one", "sample.one"), extension(tmp_path, "two", "sample.two")]
    site = tmp_path / "site"
    for count in (1, 2):
        contract = distribution.contract("preview", folders[:count])
        packages = contract["packages"]
        for name, package in packages.items():
            if not (site / name.replace("-", "_")).exists():
                install_fixture(site, name, package)
        build = {
            "contract": contract,
            "wheels": dict.fromkeys(packages),
            "assets": {
                path: digest for item in packages.values() for path, digest in item["files"].items()
            },
        }
        verify_preview(site, build)

    metadata = site / "toposync_ext_two-1.0.dist-info" / "METADATA"
    original = metadata.read_text()
    metadata.write_text(original.replace("ext-two", "ext-wrong"))
    with pytest.raises(ValueError, match="preview.*ext-two.*ext-wrong"):
        verify_preview(site, build)
    metadata.write_text(original.replace("Version: 1.0", "Version: 2.0"))
    with pytest.raises(ValueError, match="preview/toposync-ext-two.*version"):
        verify_preview(site, build)
    metadata.write_text(original)
    entries = metadata.with_name("entry_points.txt")
    expected = entries.read_text()
    entries.write_text(expected.replace("plugin:Plugin", "plugin:Wrong"))
    with pytest.raises(ValueError, match="preview/toposync-ext-two.*entry points"):
        verify_preview(site, build)
    entries.write_text(expected)
    asset = site / "toposync_ext_two/static/custom.js"
    for changed in (b"wrong", None):
        if changed is None:
            asset.unlink()
        else:
            asset.write_bytes(changed)
        with pytest.raises(ValueError, match="preview/toposync-ext-two.*custom.js"):
            verify_preview(site, build)
    asset.write_bytes(b"ui")
    verify_preview(site, build)
    build["wheels"]["unrelated"] = build["wheels"].pop("toposync-ext-two")
    with pytest.raises(ValueError, match="preview.*toposync-ext-two"):
        verify_preview(site, build)


def test_duplicate_id_is_rejected_before_assembly_and_after_discovery(tmp_path, monkeypatch):
    monkeypatch.setattr(distribution, "ROOT", tmp_path)
    folders = [extension(tmp_path, name, "sample.one") for name in ("one", "two")]
    with pytest.raises(ValueError, match="preview/toposync-ext-two.*duplicate extension id"):
        distribution.contract("preview", folders)
    with pytest.raises(RuntimeError, match="default.*duplicate extension id"):
        smoke._assert_extensions([{"id": "test"}, {"id": "test"}])


def test_preview_pins_only_a_compatible_source_manifest(tmp_path):
    folder = extension(tmp_path, "example", "sample.one")
    version = "1.0.dev12+gabcdef"
    assert not SpecifierSet(">=1.0").contains(version, prereleases=True)
    with pytest.raises(ValueError, match="incompatible manifest"):
        pin_manifest(folder, "0.9", version)
    pin_manifest(folder, "1.0", version)
    manifest = json.loads((folder / "src/toposync_ext_example/extension.json").read_bytes())
    assert manifest["version"] == version
    assert manifest["requires_core_version"] == "==" + version


def test_portable_hooks_match_the_canonical_source(tmp_path):
    for file in sorted(ROOT.glob("extensions/*/pyproject.toml")):
        distribution.check_hook(file.parent)
    (tmp_path / "hatch_build.py").write_text("# drift")
    with pytest.raises(ValueError, match="refresh hatch_build"):
        distribution.check_hook(tmp_path)


@pytest.mark.parametrize(
    "channel,extension_name",
    [
        (channel, name)
        for channel in distribution.CHANNELS
        for name in distribution.extension_names(channel)
    ],
)
def test_missing_declared_entry_fails_each_channel(tmp_path, monkeypatch, channel, extension_name):
    manifest = distribution.manifest(extension_name)
    folder = tmp_path / "extensions" / extension_name
    package = f"toposync_ext_{extension_name}"
    static = folder / "src" / package / "static"
    static.mkdir(parents=True)
    original = ROOT / "extensions" / extension_name
    shutil.copyfile(original / "pyproject.toml", folder / "pyproject.toml")
    manifest["frontend"]["remote_entry"] = "custom.js"
    (static.parent / "extension.json").write_text(json.dumps(manifest))
    (static / "custom.js").write_bytes(b"declared")
    (static / "remoteEntry.js").write_bytes(b"default")
    monkeypatch.setattr(distribution, "ROOT", tmp_path)
    expected = distribution.contract(channel, [folder])
    (name,) = expected["packages"]
    requirement = expected["packages"][name]
    wheel = tmp_path / f"{package}-1-py3-none-any.whl"
    for content in (None, b"corrupted", b"declared"):
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr(
                f"{package}.dist-info/METADATA",
                f"Metadata-Version: 2.1\nName: {name}\nVersion: {requirement['version']}\n",
            )
            archive.writestr(
                f"{package}.dist-info/entry_points.txt",
                "[toposync.extensions]\n"
                + "".join(f"{k}={v}\n" for k, v in requirement["entries"].items()),
            )
            archive.write(static.parent / "extension.json", f"{package}/extension.json")
            archive.writestr(f"{package}/static/remoteEntry.js", b"default")
            if content is not None:
                archive.writestr(f"{package}/static/custom.js", content)
            archive.writestr(f"{package}/manifests/example.json", "{}")
            for binary in ("ffmpeg", "mediamtx"):
                archive.writestr(f"{package}/bin/{binary}/LICENSE", b"license")
        if content == b"declared":
            assert distribution.verify_wheelhouse(tmp_path, expected) == [wheel]
        else:
            with pytest.raises(ValueError, match=f"{channel}/{name}.*custom.js"):
                distribution.verify_wheelhouse(tmp_path, expected)


def test_docker_cuda_includes_streaming_without_cinematic():
    names = distribution.extension_names("docker-cuda")
    assert "streaming" in names
    assert "cinematic" not in names
    assert "cinematic" in distribution.extension_names("docker-cpu")
    assert {name for bundles, _ in distribution.CHANNELS.values() for name in bundles} == {
        source.parent.name for source in ROOT.glob("packages/*/pyproject.toml")
    }
