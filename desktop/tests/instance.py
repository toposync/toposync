"""A second launch reuses the first. Killing the controller releases the server."""

import subprocess
import shutil
import socket
import tempfile
import time
from pathlib import Path
import sys

from toposync_desktop.server_child import lock

program = """
from pathlib import Path
from toposync_desktop import app
import sys
root=Path(sys.argv[1])
app.profile=lambda: root
def record(url):
    with (root/'opened').open('a') as log:
        print(url.toString(),file=log)
    return True
app.QDesktopServices.openUrl=record
sys.exit(app.main())
"""


def until(test):
    for _ in range(600):
        if test():
            return
        time.sleep(0.1)
    raise TimeoutError()


with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        (root / "port").write_text(str(sock.getsockname()[1]))
    command = [sys.executable, "-I", "-B", "-c", program, directory]
    opened = root / "opened"
    first = subprocess.Popen(command)
    try:
        until(opened.exists)
        subprocess.run(command, check=True, timeout=15)
        until(lambda: len(opened.read_text().splitlines()) == 2)
        assert len(set(opened.read_text().splitlines())) == 1
        assert first.poll() is None
    finally:
        first.kill()
        first.wait()

    def released():
        with (root / "server.lock").open("a+b") as guard:
            try:
                lock(guard)
                return True
            except OSError:
                return False

    until(released)
    if sys.platform == "win32":
        # The server lock is released before Windows closes the last SQLite handles.
        def remove_profile():
            try:
                shutil.rmtree(root)
            except PermissionError as error:
                if error.winerror != 32:
                    raise
                return False
            return True

        until(remove_profile)
    print("Reopen and controller loss passed")
