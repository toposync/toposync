import hashlib
import shutil
import sys
import tarfile
from pathlib import Path

platform, source, output = sys.argv[1:]
here = Path(__file__).parent
archive = Path(output).with_suffix(".tar.gz")
with tarfile.open(archive, "w:gz", compresslevel=2) as payload:
    payload.add(source, arcname=".")
    payload.add(here / "setup.py", arcname="setup.py")
header = (here / "unix.sh").read_text()
if (Path(source) / "preview.nsh").exists():
    header = (
        header.replace("toposync-desktop", "toposync-preview")
        .replace("Toposync Desktop", "Toposync Preview")
        .replace("0.1.0.", "preview.")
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
