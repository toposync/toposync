"""Restart only the server owned by this isolated Playwright run."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from urllib.request import urlopen


def serve():
    run = Path(os.environ["TOPOSYNC_ONBOARDING_RUN_DIRECTORY"]).resolve()
    root = Path.home() / ".codex/task-artifacts/toposync/onboarding-primeira-notificacao"
    from onboarding_environment import profile_root
    profile = profile_root(run) if os.getenv("TOPOSYNC_ONBOARDING_WINDOWS_PROFILE") else run
    data = profile / "data"
    if run.parent != root.resolve() or Path(os.environ["TOPOSYNC_DATA_DIR"]).resolve() != data:
        raise SystemExit("Unexpected onboarding profile")
    port = int(sys.argv[1])
    command = [sys.executable, "-m", "toposync", "serve", "--host", "127.0.0.1",
               "--port", str(port), "--data-dir", str(data), "--log-level", "warning"]
    desktop = os.getenv("TOPOSYNC_ONBOARDING_DESKTOP_PYTHON")
    if desktop:
        # Check the channel before launching. Preview has a different origin policy.
        subprocess.run([desktop, "-I", "-B", "-c",
                        "from toposync_desktop.identity import PREVIEW; assert not PREVIEW"], check=True)
        command = [desktop, "-I", "-B", "-m", "toposync_desktop.server_child", str(profile), str(port)]
    native = os.getenv("TOPOSYNC_ONBOARDING_NATIVE") == "1"
    if native:
        if not desktop:
            raise SystemExit("Native onboarding needs the Desktop interpreter")
        command = [desktop, "-I", "-B", str(Path(__file__).with_name("onboarding_controller.py")), str(profile), str(port), str(run)]
    restart = run / "restart"
    for attempt in range(2):
        process = subprocess.Popen(command, stdin=subprocess.PIPE if desktop else None)
        try:
            if attempt:
                deadline = time.monotonic() + 60
                while process.poll() is None and time.monotonic() < deadline:
                    try:
                        with urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1) as response:
                            if response.status == 200:
                                (run / "restarted").touch(exist_ok=False)
                                break
                    except OSError:
                        time.sleep(.2)
            while process.poll() is None:
                if not attempt and restart.exists():
                    break
                time.sleep(.2)
            else:
                raise SystemExit(process.returncode)
        finally:
            if process.poll() is None:
                if process.stdin is not None:
                    process.stdin.close()
                else:
                    process.terminate()
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    serve()
