"""Private subprocess. EOF on the inherited pipe means the controller is gone."""

from contextlib import ExitStack
from .identity import PREVIEW, configure_media
import asyncio
import os
from pathlib import Path
import socket
import sys
import threading


def lock(file):
    if os.name == "nt":
        import msvcrt

        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


def prepare_stable_profile(root):
    # The pinned stable core predates first-run streaming defaults.
    from toposync.runtime.config_store import _default_config

    data = root / "data"
    data.mkdir(exist_ok=True)
    if any(data.iterdir()):
        return
    config = _default_config()
    config.settings.extensions["com.toposync.streaming"] = {
        "engine": {"enabled": True, "expose_to_lan": False, "media_auth": {"mode": "signed_proxy"}}
    }
    initial = root / "initial.tmp"
    initial.write_text(config.model_dump_json(), encoding="utf8")
    initial.replace(data / "config.json")


def main():
    root = Path(sys.argv[1]).resolve()
    port = int(sys.argv[2])
    alerts = os.environ.pop("TOPOSYNC_DESKTOP_ALERTS", "")
    for name in list(os.environ):
        if name.upper().startswith(("TOPOSYNC_", "QT_", "PYTHON", "UVICORN_", "SUPERVISOR_")):
            del os.environ[name]
    os.environ.update(TOPOSYNC_AUTH_MODE="enforced", TOPOSYNC_DATA_DIR=str(root / "data"))
    os.chdir(root)
    os.umask(0o077)
    with (root / "server.lock").open("a+b") as guard, socket.socket() as sock, ExitStack() as stack:
        try:
            lock(guard)
        except OSError:
            return 21
        sock.setsockopt(
            socket.SOL_SOCKET,
            socket.SO_EXCLUSIVEADDRUSE if os.name == "nt" else socket.SO_REUSEADDR,
            1,
        )
        try:
            sock.bind(("127.0.0.1", port))
            sockets = [sock]
            if PREVIEW:
                addresses = {
                    x[4][0] for x in socket.getaddrinfo("localhost", port, type=socket.SOCK_STREAM)
                }
                if not addresses or addresses - {"127.0.0.1", "::1"}:
                    return 25
                if socket.has_ipv6:
                    ipv6 = stack.enter_context(socket.socket(socket.AF_INET6))
                    ipv6.setsockopt(
                        socket.SOL_SOCKET,
                        socket.SO_EXCLUSIVEADDRUSE if os.name == "nt" else socket.SO_REUSEADDR,
                        1,
                    )
                    ipv6.bind(("::1", port))
                    sockets.append(ipv6)
        except OSError:
            return 22
        # Reserve a private descriptor. Native libraries may inspect stdin while
        # the watcher is blocked in read(), which serializes CRT calls on Windows.
        control = os.dup(0)
        with open(os.devnull, "rb") as empty:
            os.dup2(empty.fileno(), 0)
        verified_media = configure_media()
        from uvicorn import Config
        from toposync.server import Server

        class DesktopServer(Server):
            async def startup(self, sockets=None):
                await super().startup(sockets)
                if self.started:
                    print("DESKTOP_READY", flush=True)

        from toposync.app import create_app

        if PREVIEW:
            from .preview import prepare, LocalOrigin

            try:
                prepare(root)
            except (OSError, ValueError):
                return 26
        elif verified_media:
            prepare_stable_profile(root)

        def factory():
            app = create_app()
            if alerts:
                from .notifications import DesktopNotifications
                DesktopNotifications(root, alerts).install(app, port)
            if PREVIEW:
                app.state.desktop_channel = "preview"
                return LocalOrigin(app, port)
            return app

        server = DesktopServer(
            Config(
                factory,
                factory=True,
                host="127.0.0.1",
                port=port,
                proxy_headers=False,
                access_log=False,
                timeout_graceful_shutdown=15,
            )
        )

        async def run():
            loop = asyncio.get_running_loop()

            def watch():
                os.read(control, 1)
                loop.call_soon_threadsafe(setattr, server, "should_exit", True)

            threading.Thread(target=watch, daemon=True).start()
            await server.serve(sockets=sockets)

        asyncio.run(run())
        return 0 if server.started else 23


if __name__ == "__main__":
    sys.exit(main())
