"""Validate the onboarding server's model resolver and streaming ports without starting it."""
from __future__ import annotations

import importlib
import os
from pathlib import Path
import shutil
import sys


MODEL_ID = "rfdetr_det_medium"
VISION = Path(__file__).resolve().parents[1] / "extensions" / "vision"


def prepare_model() -> str:
    data = Path(os.environ["TOPOSYNC_DATA_DIR"])
    run = Path(os.environ["TOPOSYNC_ONBOARDING_RUN_DIRECTORY"])
    root = Path.home() / ".codex" / "task-artifacts" / "toposync" / "onboarding-primeira-notificacao"
    if (run.resolve().parent != root.resolve() or data != run / "data"
            or run.stat().st_mode & 0o077 or any(run.iterdir())):
        raise SystemExit("Use um novo diretório privado e vazio para esta rodada.")
    mode = os.environ["TOPOSYNC_ONBOARDING_MODEL"]
    supplied = os.getenv("TOPOSYNC_ONBOARDING_DETECTOR_ARTIFACT")
    source = Path(os.environ["PYTHONPATH"])
    if mode == "clean" or supplied:
        # Built-in manifests override search-path overrides. Give the server its
        # own Python package and manifests, with no adjacent models directory.
        if source != data.parent / "vision" / "src":
            raise SystemExit("O diretório privado da extensão é inválido.")
        package = "toposync_ext_vision"
        shutil.copytree(VISION / "src" / package, source / package,
                        ignore=shutil.ignore_patterns("__pycache__", "models", "manifests", "*.onnx"))
        shutil.copytree(VISION / "manifests", source.parent / "manifests")
        # Python may have cached the missing PYTHONPATH entry during startup.
        importlib.invalidate_caches()
    if supplied:
        artifact = Path(supplied).expanduser().resolve()
        if not artifact.is_file() or ".toposync-data" in artifact.parts or not artifact.stat().st_size:
            raise SystemExit("Informe um arquivo de detector local fora dos dados da aplicação.")
        destination = data / "vision-models" / "rfdetr" / f"{MODEL_ID}.inference_model.onnx"
        destination.parent.mkdir(parents=True)
        shutil.copyfile(artifact, destination)

    from toposync_ext_vision.registry import manifests

    if not Path(manifests.__file__).resolve().is_relative_to(source.resolve()):
        raise SystemExit("O servidor não carregou a extensão de visão esperada.")
    registry = manifests.build_default_model_registry()
    resolved = registry.resolve_detector_manifest(MODEL_ID).resolve_artifact_path()
    if supplied:
        if resolved != destination.resolve() or not resolved.is_file():
            raise SystemExit("O detector fornecido não foi selecionado.")
        return "supplied"
    if mode == "clean":
        if (not resolved.is_relative_to(data.resolve()) or resolved.exists()
                or any(item.resolve_artifact_path().is_file() for item in registry.list_manifests())):
            raise SystemExit("O cenário sem detector encontrou pesos fora do isolamento.")
        return "missing"
    if resolved.is_file() and resolved.stat().st_size:
        if not resolved.is_relative_to((VISION / "models").resolve()):
            raise SystemExit("O detector veio de um diretório inesperado.")
        return "extension"
    if mode == "ready":
        raise SystemExit("O detector precisa estar disponível antes desta rodada.")
    return "missing"


def check_ports(ports: list[int]) -> None:
    from toposync_ext_streaming.api.models import StreamingEngineSettings
    from toposync_ext_streaming.streaming import engine_manager, go2rtc_manager

    host = "127.0.0.1"
    for port in ports:
        if not engine_manager._can_bind(host, port):
            raise SystemExit(f"Porta da rodada indisponível ({port}).")
    # Use the same fallback policy as a fresh installation. Never stop or
    # reuse a running video service to gain access to a preferred port.
    settings = StreamingEngineSettings()
    engine_manager._resolve_ports(
        bind_host=host, allow_fallback=not engine_manager._strict_port_contract_active(settings),
        **{f"preferred_{name}": value for name, value in settings.preferred_ports.model_dump().items()},
    )
    go2rtc_manager._pick_port(bind_host=host, preferred=settings.mse_sidecar.api_port)


if __name__ == "__main__":
    if sys.argv[1:]:
        check_ports([int(port) for port in sys.argv[1:]])
    print(prepare_model())
