import hashlib
import plistlib
import shutil
import subprocess
import tempfile
import sys
import tarfile
import tomllib
from pathlib import Path

platform, source, output = sys.argv[1:]
here = Path(__file__).parent
preview = (Path(source) / "preview.nsh").exists()
version = tomllib.loads((here.parent / "pyproject.toml").read_text())["project"]["version"]
archive = Path(output).with_suffix(".tar.gz")
with tempfile.TemporaryDirectory() as temp, tarfile.open(archive, "w:gz", compresslevel=2) as payload:
    if platform == "mac":
        channel = "Preview" if preview else "Desktop"
        title = f"Toposync {channel}"
        bundle = Path(temp) / f"{title}.app"
        contents = bundle / "Contents"
        (contents / "MacOS").mkdir(parents=True)
        (contents / "Resources").mkdir()
        shutil.copy(Path(source) / "icon.icns", contents / "Resources")
        (contents / "Info.plist").write_bytes(plistlib.dumps({
            "CFBundleExecutable": "Toposync", "CFBundleIdentifier": f"com.toposync.{channel.lower()}",
            "CFBundleName": title, "CFBundleDisplayName": title, "CFBundlePackageType": "APPL",
            "CFBundleIconFile": "icon.icns", "CFBundleVersion": "0.2.0" if preview else version,
            "CFBundleShortVersionString": "0.2.0" if preview else version,
            "LSUIElement": True,
        }))
        subprocess.run(["xcrun", "clang", "-arch", "arm64", "-framework", "Foundation",
                        str(here / "mac_main.m"), "-o", str(contents / "MacOS/Toposync")], check=True)
        subprocess.run(["codesign", "--force", "--sign", "-", str(bundle)], check=True)
        payload.add(bundle, arcname=bundle.name)
    payload.add(source, arcname=".")
    payload.add(here / "setup.py", arcname="setup.py")
header = (here / "unix.sh").read_text().replace("@STAGE@", "preview" if preview else version)
if preview:
    header = (
        header.replace("toposync-desktop", "toposync-preview")
        .replace("Toposync Desktop", "Toposync Preview")
    )
with archive.open("rb") as payload, open(output, "wb") as installer:
    digest = hashlib.file_digest(payload, "sha256").hexdigest()
    installer.write(
        header.replace("@PLATFORM@", platform)
        .replace("@DIGEST@", digest)
        .replace("@LINE@", str(header.count("\n") + 1))
        .encode()
    )
    payload.seek(0)
    shutil.copyfileobj(payload, installer)
archive.unlink()
