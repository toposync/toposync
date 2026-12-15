#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"


def _load_project(path: Path) -> dict[str, object]:
    with path.open("rb") as handle:
        return tomllib.load(handle)["project"]


CORE_PROJECT = _load_project(ROOT / "pyproject.toml")
APP_PROJECT = _load_project(ROOT / "packages" / "toposync" / "pyproject.toml")
STREAMING_PROJECT = _load_project(ROOT / "packages" / "toposync-streaming" / "pyproject.toml")
APP_VERSION = str(APP_PROJECT["version"])


def _distribution_extension_names(project: dict[str, object] = APP_PROJECT) -> tuple[str, ...]:
    extension_prefix = "toposync-ext-"
    extension_names: list[str] = []
    for dependency in project.get("dependencies", []):
        match = re.match(r"\s*([A-Za-z0-9_.-]+)", str(dependency))
        if not match:
            continue
        package_name = match.group(1).lower().replace("_", "-")
        if package_name.startswith(extension_prefix):
            extension_names.append(package_name[len(extension_prefix) :].replace("-", "_"))
    return tuple(extension_names)


DEFAULT_EXTENSION_NAMES = _distribution_extension_names()
STREAMING_AI_EXTENSION_NAMES = (*_distribution_extension_names(STREAMING_PROJECT), "ai")


def _load_extension_manifest(extension_name: str) -> dict[str, object]:
    manifest_path = (
        ROOT
        / "extensions"
        / extension_name
        / "src"
        / f"toposync_ext_{extension_name}"
        / "extension.json"
    )
    return json.loads(manifest_path.read_text(encoding="utf-8"))


DEFAULT_EXTENSION_MANIFESTS = {
    extension_name: _load_extension_manifest(extension_name)
    for extension_name in DEFAULT_EXTENSION_NAMES
}
EXPECTED_EXTENSION_IDS = tuple(
    str(DEFAULT_EXTENSION_MANIFESTS[extension_name]["id"])
    for extension_name in DEFAULT_EXTENSION_NAMES
)
EXPECTED_FRONTEND_REMOTES = {
    str(manifest["id"]): f"/extensions/{manifest['id']}/{manifest['frontend']['remote_entry']}"
    for manifest in DEFAULT_EXTENSION_MANIFESTS.values()
    if isinstance(manifest.get("frontend"), dict)
}


def _print_step(message: str) -> None:
    print(f"\n== {message} ==")


def _run(
    command: list[str | Path],
    *,
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
) -> None:
    printable = [str(part) for part in command]
    print(f"+ {shlex.join(printable)}")
    subprocess.run(printable, cwd=cwd, env=env, check=True)


def _venv_bin_dir(venv_dir: Path) -> Path:
    return venv_dir / ("Scripts" if os.name == "nt" else "bin")


def _venv_python(venv_dir: Path) -> Path:
    executable = "python.exe" if os.name == "nt" else "python"
    return _venv_bin_dir(venv_dir) / executable


def _venv_toposync(venv_dir: Path) -> Path:
    executable = "toposync.exe" if os.name == "nt" else "toposync"
    return _venv_bin_dir(venv_dir) / executable


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((HOST, 0))
        return int(sock.getsockname()[1])


def _read_json(url: str, *, timeout: float = 5.0) -> object:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _read_text(url: str, *, timeout: float = 5.0) -> str:
    request = urllib.request.Request(
        url, headers={"Accept": "text/html, text/plain;q=0.9, */*;q=0.1"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


def _tail_lines(path: Path, *, limit: int = 120) -> str:
    if not path.is_file():
        return ""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-limit:])


def _wait_for_server(
    *, base_url: str, process: subprocess.Popen[str], log_path: Path, timeout_s: float = 120.0
) -> None:
    deadline = time.time() + timeout_s
    last_error = "server did not become healthy"
    while time.time() < deadline:
        if process.poll() is not None:
            tail = _tail_lines(log_path)
            raise RuntimeError(
                "Toposync server exited before becoming healthy.\n"
                f"Exit code: {process.returncode}\n"
                f"Recent log output:\n{tail}"
            )
        try:
            payload = _read_json(f"{base_url}/api/health", timeout=3.0)
            if isinstance(payload, dict) and payload.get("status") == "ok":
                return
            last_error = f"unexpected health payload: {payload!r}"
        except urllib.error.URLError as exc:
            last_error = str(exc)
        except TimeoutError as exc:
            last_error = str(exc)
        time.sleep(1.0)

    tail = _tail_lines(log_path)
    raise RuntimeError(
        "Timed out waiting for Toposync health endpoint.\n"
        f"Last error: {last_error}\n"
        f"Recent log output:\n{tail}"
    )


def _build_frontends() -> None:
    _print_step("Building bundled frontend assets")
    _run(["npm", "run", "build:frontend"])
    _run(["npm", "run", "build:extensions"])


def _build_wheelhouse(wheelhouse_dir: Path, *, include_optional: bool = False) -> None:
    _print_step("Building wheelhouse")
    targets = [
        ROOT,
        ROOT / "packages" / "toposync",
        *(ROOT / "extensions" / extension_name for extension_name in DEFAULT_EXTENSION_NAMES),
    ]
    if include_optional:
        targets.append(ROOT / "packages" / "toposync-streaming")
        targets.extend(
            ROOT / "extensions" / name
            for name in STREAMING_AI_EXTENSION_NAMES
            if name not in DEFAULT_EXTENSION_NAMES
        )
    for target in targets:
        _run(["uv", "build", "--wheel", "--out-dir", wheelhouse_dir, target])
    _assert_core_wheel_has_bundled_frontend(wheelhouse_dir)
    _assert_vision_wheel_publishable(wheelhouse_dir)


def _check_package_contents(wheelhouse_dir: Path) -> None:
    _print_step("Checking source and wheel archives for agent kits")
    _run(["uv", "build", "--sdist", "--out-dir", wheelhouse_dir, ROOT])
    (source,) = wheelhouse_dir.glob("toposync_core-*.tar.gz")
    with tarfile.open(source) as archive:
        if any(Path(name).match("toposync-agent*.json") for name in archive.getnames()):
            raise RuntimeError("Core source distribution contains an agent kit")
    for wheel in wheelhouse_dir.glob("*.whl"):
        with zipfile.ZipFile(wheel) as archive:
            if any(Path(name).match("toposync-agent*.json") for name in archive.namelist()):
                raise RuntimeError(f"{wheel.name} contains an agent kit")


def _assert_core_wheel_has_bundled_frontend(wheelhouse_dir: Path) -> None:
    core_wheels = sorted(wheelhouse_dir.glob("toposync_core-*.whl"))
    if len(core_wheels) != 1:
        raise RuntimeError(
            f"Expected exactly one core wheel in wheelhouse, found {len(core_wheels)}"
        )
    core_wheel = core_wheels[0]
    with zipfile.ZipFile(core_wheel) as archive:
        names = archive.namelist()
    required_files = {
        "toposync/_frontend/dist/index.html",
    }
    missing = sorted(required_files.difference(names))
    if missing:
        raise RuntimeError(f"Core wheel is missing bundled frontend assets: {', '.join(missing)}")


def _assert_vision_wheel_publishable(wheelhouse_dir: Path) -> None:
    vision_wheels = sorted(wheelhouse_dir.glob("toposync_ext_vision-*.whl"))
    if len(vision_wheels) != 1:
        raise RuntimeError(
            f"Expected exactly one vision wheel in wheelhouse, found {len(vision_wheels)}"
        )
    vision_wheel = vision_wheels[0]
    max_bytes = 100 * 1024 * 1024
    size_bytes = vision_wheel.stat().st_size
    if size_bytes >= max_bytes:
        raise RuntimeError(
            f"Vision wheel is too large for default PyPI limits: {vision_wheel.name} ({size_bytes} bytes)"
        )
    with zipfile.ZipFile(vision_wheel) as archive:
        names = archive.namelist()
    if any(name.startswith("toposync_ext_vision/models/") for name in names):
        raise RuntimeError(
            f"Vision wheel unexpectedly packaged model artifacts: {vision_wheel.name}"
        )


def _wheel_for_project(wheelhouse_dir: Path, project_name: object) -> Path:
    wheel_prefix = str(project_name).replace("-", "_").replace(".", "_")
    wheels = sorted(wheelhouse_dir.glob(f"{wheel_prefix}-*.whl"))
    if len(wheels) != 1:
        raise RuntimeError(
            f"Expected exactly one {project_name} wheel in wheelhouse, found {len(wheels)}"
        )
    return wheels[0]


def _install_distribution(
    *, wheelhouse_dir: Path, venv_dir: Path, streaming_and_ai: bool = False
) -> None:
    _print_step("Creating clean virtual environment")
    _run(["uv", "venv", "--seed", venv_dir])
    python = _venv_python(venv_dir)
    _run([python, "-m", "pip", "install", "--upgrade", "pip"])

    extensions = STREAMING_AI_EXTENSION_NAMES if streaming_and_ai else DEFAULT_EXTENSION_NAMES
    projects = [
        CORE_PROJECT,
        STREAMING_PROJECT if streaming_and_ai else APP_PROJECT,
        *(_load_project(ROOT / "extensions" / name / "pyproject.toml") for name in extensions),
    ]
    first_party_wheels = [_wheel_for_project(wheelhouse_dir, p["name"]) for p in projects]
    constraints = [f"{p['name']}=={p['version']}" for p in projects]
    constraints_path = venv_dir / "constraints.txt"
    constraints_path.write_text("\n".join(constraints) + "\n", encoding="utf-8")

    _print_step("Installing product bundle from built wheels")
    _run(
        [
            python,
            "-m",
            "pip",
            "install",
            "--find-links",
            wheelhouse_dir,
            "--constraint",
            constraints_path,
            "--prefer-binary",
            *first_party_wheels,
        ]
    )


def _assert_extensions(payload: object) -> list[str]:
    if not isinstance(payload, list):
        raise RuntimeError(f"/api/extensions returned an unexpected payload: {payload!r}")

    by_id = {}
    for item in payload:
        if not isinstance(item, dict):
            raise RuntimeError(f"/api/extensions returned a non-object extension entry: {item!r}")
        extension_id = str(item.get("id") or "").strip()
        if not extension_id:
            raise RuntimeError(f"/api/extensions returned an extension without id: {item!r}")
        by_id[extension_id] = item

    expected_ids = set(EXPECTED_EXTENSION_IDS)
    actual_ids = set(by_id)
    if actual_ids != expected_ids:
        raise RuntimeError(
            "Installed bundle exposed an unexpected extension set.\n"
            f"Expected: {sorted(expected_ids)}\n"
            f"Actual:   {sorted(actual_ids)}"
        )

    remote_urls: list[str] = []
    for extension_id, remote_path in EXPECTED_FRONTEND_REMOTES.items():
        frontend = by_id[extension_id].get("frontend")
        if not isinstance(frontend, dict):
            raise RuntimeError(
                f"Extension {extension_id!r} is missing frontend metadata in /api/extensions"
            )
        actual_remote_path = str(frontend.get("remote_entry_url") or "")
        if actual_remote_path != remote_path:
            raise RuntimeError(
                f"Extension {extension_id!r} exposed remote_entry_url {actual_remote_path!r}, expected {remote_path!r}"
            )
        remote_urls.append(remote_path)

    return sorted(remote_urls)


def _assert_host_frontend(base_url: str) -> None:
    payload = _read_text(f"{base_url}/")
    lowered = payload.lower()
    if "<!doctype html" not in lowered and "<html" not in lowered:
        raise RuntimeError("Installed server did not serve the bundled frontend at '/'.")


def _run_playwright(*, base_url: str, remote_urls: list[str], output_dir: Path) -> None:
    _print_step("Running distribution browser smoke test")
    env = os.environ.copy()
    env["TOPOSYNC_DISTRIBUTION_BASE_URL"] = base_url
    env["TOPOSYNC_DISTRIBUTION_EXPECTED_EXTENSIONS"] = json.dumps(sorted(EXPECTED_EXTENSION_IDS))
    env["TOPOSYNC_DISTRIBUTION_REMOTE_URLS"] = json.dumps(remote_urls)
    _run(
        [
            "npx",
            "playwright",
            "test",
            "--config",
            "playwright.distribution.config.js",
            "--output",
            output_dir,
        ],
        env=env,
    )


def _run_agent_journey(venv_dir: Path) -> None:
    _print_step("Running the agent browser journey against the installed bundle")
    env = os.environ.copy()
    env["TOPOSYNC_AGENT_TEST_PYTHON"] = str(_venv_python(venv_dir))
    env.pop("TOPOSYNC_AGENT_SCREENSHOTS", None)
    _run(["npm", "run", "test:e2e:agents"], env=env)


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _check_agent_access(base_url: str, *, streaming_and_ai: bool) -> None:
    # Only the owner stores cookies. Send the disposable credential exclusively to
    # the loopback server at the expected prefix, never to a proxy or redirect.
    owner = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirects(), urllib.request.HTTPCookieProcessor()
    )
    agent = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirects())

    def request(client, path, *, method="GET", body=None, token=None, expected=200, revision=None):
        headers = {"Content-Type": "application/json"}
        if revision:
            headers["If-Match"] = revision
        if token:
            headers["Authorization"] = f"Bearer {token}"
        http_request = urllib.request.Request(
            base_url + path,
            method=method,
            headers=headers,
            data=json.dumps(body).encode() if body is not None else None,
        )
        try:
            response = client.open(http_request, timeout=15)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            if response.status != expected:
                raise RuntimeError(
                    f"{method} {path}: expected HTTP {expected}, got {response.status}"
                )
            if expected != 200:
                return {}, response.headers
            return json.load(response), response.headers

    request(
        owner,
        "/api/auth/setup",
        method="POST",
        body={
            "username": "owner",
            "display_name": "Owner",
            "password": secrets.token_urlsafe(32),
            "device_label": "distribution",
        },
    )
    reference = uuid4()
    kits = "/api/access/agents"
    catalog = "/api/catalog"
    request(agent, catalog, expected=401)
    body = {
        "label": "Distribution",
        "request_id": str(reference),
        "base_url": base_url,
        "ttl_days": 1,
    }
    kit, headers = request(owner, kits, method="POST", body=body)
    if (
        kit["id"] != reference.hex
        or headers.get("X-Toposync-Kit-Id") != reference.hex
        or f"toposync-agent-{reference.hex}.json" not in headers.get("Content-Disposition", "")
        or "no-store" not in headers.get("Cache-Control", "")
        or kit["format"] != "toposync-agent/v1"
        or kit["base_url"] != base_url
        or kit["catalog_url"] != base_url + catalog
        or kit["scopes"] != ["read"]
        or not kit["token"]
    ):
        raise RuntimeError("Invalid agent kit, prefix or attachment headers")
    token = kit["token"]
    request(owner, kits, method="POST", body=body, expected=409)
    try:
        page, _ = request(agent, catalog, token=token)
        operations = list(page["items"])
        while (offset := page["next_offset"]) is not None:
            if offset != len(operations) or offset <= page["offset"]:
                raise RuntimeError("Catalog pagination did not advance")
            page, _ = request(agent, f"{catalog}?offset={offset}", token=token)
            operations.extend(page["items"])
        if not all(op["method"] == "GET" and op["access"] == "read" for op in operations):
            raise RuntimeError("Basic kit exposed operations outside its scope")
        routes = {op["path"]: op for op in operations}
        for extension, path in (
            ("com.toposync.cameras", "/api/cameras/summary"),
            ("com.toposync.streaming", "/api/streams/health"),
            ("com.toposync.ai", "/api/ai/catalog"),
        ):
            bundle_names = STREAMING_AI_EXTENSION_NAMES if streaming_and_ai else DEFAULT_EXTENSION_NAMES
            if extension.split(".")[-1] not in bundle_names:
                if path in routes:
                    raise RuntimeError(f"Unexpected optional extension: {extension}")
                continue
            operation = routes.get(path)
            if not operation or operation["extension"] != extension:
                raise RuntimeError(f"Missing catalog entry for {extension}: {path}")
            detail, _ = request(agent, operation["detail_path"], token=token)
            if list(detail["schema"]["paths"]) != [path]:
                raise RuntimeError(f"Invalid operation schema for {extension}")
            request(agent, path, token=token)
        request(agent, "/api/settings", token=token, expected=403)
        request(agent, "/api/cameras/cameras/example/snapshot", token=token, expected=403)
    finally:
        request(owner, f"{kits}/{reference.hex}", method="DELETE")
    request(agent, catalog, token=token, expected=401)
    print(f"[ok] {len(operations)} read operations, prefixed discovery, 409, 403 and revoked 401")
    kit, _ = request(owner, kits, method="POST", body={
        **body, "request_id": str(uuid4()), "mode": "operate",
    })
    token = kit["token"]
    try:
        if kit["format"] != "toposync-agent/v2" or kit["scopes"] != ["read", "operate"]:
            raise RuntimeError("Invalid v2 operator kit")
        page, _ = request(agent, catalog + "?q=planta", token=token)
        if not any(item["method"] == "PUT" and item["path"] == "/api/composition" for item in page["items"]):
            raise RuntimeError("Missing composition write in installed catalog")
        current, headers = request(agent, "/api/composition", token=token)
        current["name"] = "Kit verification"
        revision = headers["ETag"]
        request(agent, "/api/compositions/preview", method="POST", token=token,
                body={"composition": current, "revision": revision, "view": "3d"})
        request(agent, "/api/composition", method="PUT", token=token, body=current, revision=revision)
        request(agent, "/api/composition", method="PUT", token=token, body=current, revision=revision, expected=409)
        request(agent, "/api/settings", token=token, expected=403)
    finally:
        request(owner, f"{kits}/{kit['id']}", method="DELETE")
    request(agent, catalog, token=token, expected=401)
    print("[ok] v2 preview, conditional save and revocation")


@contextmanager
def _installed_server(venv_dir: Path, runtime_dir: Path, *, authenticated: bool) -> Iterator[str]:
    runtime_dir.mkdir()
    log_path = runtime_dir / "toposync-serve.log"
    port = _find_free_port()
    base_url = f"http://{HOST}:{port}"
    mode = "enforced" if authenticated else "bypass"
    server_env = {
        key: os.environ[key]
        for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR", "LANG")
        if key in os.environ
    }
    server_env.update(
        HOME=str(runtime_dir),
        USERPROFILE=str(runtime_dir),
        TOPOSYNC_DATA_DIR=str(runtime_dir / "data"),
        TOPOSYNC_AUTH_MODE=mode,
        TOPOSYNC_EXTENSION_AUTO_INSTALL_ON_STARTUP="0",
    )
    if authenticated:
        # Serve an ASGI application mounted under a reverse proxy prefix.
        # Isolated mode imports only the installed packages.
        prefix = "/toposync"
        base_url += prefix
        command = [
            str(_venv_python(venv_dir)),
            "-I",
            "-c",
            "from toposync.app import create_app; from toposync.server import run; "
            f"app = create_app(); app.root_path = {prefix!r}; "
            f"run(app, host={HOST!r}, port={port}, log_level='warning')",
        ]
    else:
        command = [
            str(_venv_toposync(venv_dir)),
            "serve",
            "--host",
            HOST,
            "--port",
            str(port),
            "--log-level",
            "warning",
        ]
    _print_step(f"Starting installed Toposync server ({mode})")
    with log_path.open("w", encoding="utf-8") as server_log:
        process = subprocess.Popen(
            command,
            cwd=runtime_dir,
            env=server_env,
            stdout=server_log,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            _wait_for_server(base_url=base_url, process=process, log_path=log_path)
            yield base_url
        finally:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=15)


def main() -> int:
    for command in ("uv", "npm", "npx"):
        if shutil.which(command) is None:
            raise RuntimeError(f"{command} is required for the distribution smoke test")

    with tempfile.TemporaryDirectory(prefix="toposync-dist-test-") as tmp:
        temp_root = Path(tmp)
        wheelhouse_dir = temp_root / "wheelhouse"
        wheelhouse_dir.mkdir()
        _build_frontends()
        _build_wheelhouse(wheelhouse_dir, include_optional=True)
        _check_package_contents(wheelhouse_dir)

        for streaming_and_ai in (False, True):
            bundle = "streaming-ai" if streaming_and_ai else "default"
            _print_step(f"Testing installed {bundle} distribution")
            venv_dir = temp_root / f"venv-{bundle}"
            _install_distribution(
                wheelhouse_dir=wheelhouse_dir, venv_dir=venv_dir, streaming_and_ai=streaming_and_ai
            )
            if not streaming_and_ai:
                with _installed_server(venv_dir, temp_root / "browser", authenticated=False) as url:
                    _assert_host_frontend(url)
                    remotes = _assert_extensions(_read_json(f"{url}/api/extensions"))
                    _run_playwright(
                        base_url=url, remote_urls=remotes, output_dir=temp_root / "results"
                    )
                _run_agent_journey(venv_dir)

            with _installed_server(venv_dir, temp_root / bundle, authenticated=True) as url:
                _check_agent_access(url, streaming_and_ai=streaming_and_ai)

    print("\n[ok] Distribution smoke test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
