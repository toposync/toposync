"""Install into user-owned paths only. Run from the staged payload."""

import os
from pathlib import Path
import shlex
import shutil
import sys
from toposync_desktop.app import profile
from toposync_desktop.identity import CHANNEL, TITLE
from toposync_desktop.server_child import lock

stage = Path(__file__).resolve().parent
base = Path.home() / f".local/opt/toposync-{CHANNEL.lower()}"
if stage.parent != base.resolve():
    raise SystemExit("Invalid installation path")
mac = sys.platform == "darwin"
entry = (
    Path.home() / f"Applications/{TITLE}.app"
    if mac
    else profile().parents[1] / f"applications/toposync-{CHANNEL.lower()}.desktop"
)
current = base / "current"
profile().mkdir(parents=True, exist_ok=True)
guard = (profile() / "server.lock").open("a+b")
lock(guard)
if (profile() / "controller.lock").exists():
    raise SystemExit("Quit Toposync first / Encerre o Toposync primeiro")
if sys.argv[1:] == ["--remove"]:
    if current.resolve() != stage:
        raise SystemExit("Inactive version")
    if entry.is_symlink() and entry.readlink().parent == current:
        entry.unlink()
    current.unlink()
    for folder in base.iterdir():
        if not folder.is_symlink() and (folder / ".toposync-version").is_file():
            shutil.rmtree(folder)
    print("Data / Dados:", profile())
    sys.exit()


def script(path, command):
    path.write_text("#!/bin/sh\nexec " + command + "\n")
    path.chmod(0o700)


python = shlex.quote(str(stage / "python/bin/python3"))
command = python + " -I -B -m toposync_desktop.app"
script(stage / "start", command)
script(stage / "remove", python + " -I -B " + shlex.quote(str(stage / "setup.py")) + " --remove")
if not mac:
    if any(c in str(base) for c in '\n\r"$%\\`'):
        raise SystemExit("Unsupported home directory")
    (stage / entry.name).write_text(
        f'[Desktop Entry]\nType=Application\nName={TITLE}\nExec="{current}/start"\nIcon={current}/python/lib/python3.12/site-packages/toposync_desktop/icon.png\nTerminal=false\nCategories=Utility;\n'
    )
entry.parent.mkdir(parents=True, exist_ok=True)
if not (entry.is_symlink() and entry.readlink() == current / entry.name):
    entry.symlink_to(current / entry.name)
(stage / ".toposync-version").touch()
(stage / "switch").symlink_to(stage)
os.replace(stage / "switch", current)
print(f"{TITLE}: {entry}")
