"""Numerical provider check; never certifies a provider from package metadata."""
from __future__ import annotations

import argparse
import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from importlib import metadata
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict


_last_results: dict[str, dict[str, Any]] = {}


def last_execution_provider_probe(provider: str) -> dict[str, Any]:
    return dict(_last_results.get(provider, {"state": "not_run", "provider": provider, "reason": "explicit_probe_required"}))


def probe_execution_provider(provider: str) -> dict[str, Any]:
    result = _execute_provider_probe(provider)
    _last_results[provider] = result
    return result



def _is_probe_kernel(event: dict[str, Any], provider: str) -> bool:
    arguments = event.get("args", {})
    operator = str(arguments.get("op_name", ""))
    # O DirectML compila até este grafo de um único MatMul como DmlFusedNode_*.
    # A exceção vale apenas para este ensaio de um operador, não para modelos arbitrários.
    expected_operator = operator == "MatMul" or (
        provider == "DmlExecutionProvider" and operator.startswith("DmlFusedNode_")
    )
    return (str(event.get("name", "")).endswith("_kernel_time")
            and arguments.get("provider") == provider and expected_operator)


def _execute_provider_probe(provider: str) -> dict[str, Any]:
    result: dict[str, Any] = {
        "state": "failed", "provider": provider,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "scope": "variable_input_matmul", "kernel": None,
    }
    try:
        distributions = {}
        for name in ("onnxruntime", "onnxruntime-gpu", "onnxruntime-directml"):
            try:
                distributions[name] = metadata.version(name)
            except metadata.PackageNotFoundError:
                pass
        result["installed_distributions"] = distributions
        if len(distributions) > 1:
            result["reason"] = "overlapping_distributions"
            return result
        import numpy as np
        import onnxruntime as ort
        from onnx import TensorProto, helper

        result["runtime_version"] = ort.__version__
        result["module_path"] = ort.__file__
        result["available_providers"] = list(ort.get_available_providers())
        if provider not in result["available_providers"]:
            result.update(state="not_reached", reason="provider_unavailable")
            return result
        model = helper.make_model(
            helper.make_graph(
                [helper.make_node("MatMul", ["left", "right"], ["output"], name="runtime_probe")],
                "runtime_probe",
                [helper.make_tensor_value_info(name, TensorProto.FLOAT, [32, 32])
                 for name in ("left", "right")],
                [helper.make_tensor_value_info("output", TensorProto.FLOAT, [32, 32])],
            ),
            opset_imports=[helper.make_operatorsetid("", 13)],
        )
        model.ir_version = 10
        with tempfile.TemporaryDirectory(prefix="toposync-runtime-probe-") as temporary:
            options = ort.SessionOptions()
            options.enable_profiling = True
            options.profile_file_prefix = str(Path(temporary) / "profile")
            options.intra_op_num_threads = 1
            options.inter_op_num_threads = 1
            # Falhar fechado: o ensaio certifica somente o provedor solicitado.
            if provider != "CPUExecutionProvider":
                options.add_session_config_entry("session.disable_cpu_ep_fallback", "1")
            if provider == "DmlExecutionProvider":
                options.enable_mem_pattern = False
                options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            providers = [(provider, {"use_tf32": "0"})] if provider == "CUDAExecutionProvider" else [provider]
            session = ort.InferenceSession(model.SerializeToString(), options, providers=providers)
            session.disable_fallback()
            result["session_providers"] = list(session.get_providers())
            if provider not in result["session_providers"]:
                result["reason"] = "session_provider_fallback"
                return result
            random = np.random.default_rng(1729)
            for _ in range(3):
                left, right = [random.normal(size=(32, 32)).astype(np.float32) for _ in range(2)]
                actual = session.run(None, {"left": left, "right": right})[0]
                np.testing.assert_allclose(actual, left @ right, rtol=1e-4, atol=1e-4)
            profile = json.loads(Path(session.end_profiling()).read_text())
            kernels = [event for event in profile if _is_probe_kernel(event, provider)]
            if not kernels:
                result["reason"] = "expected_kernel_not_observed"
                return result
            result.update(state="passed", reason="numerical_result_and_kernel_verified",
                          kernel={"operator": "MatMul", "provider": provider,
                                  "events": len(kernels),
                                  "observed_operators": sorted({event["args"]["op_name"] for event in kernels})})
    except Exception as error:
        result.update(reason="session_or_numerical_check_failed", error=str(error)[:1000])
    return result


class RuntimeProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Literal["CPUExecutionProvider", "CUDAExecutionProvider", "DmlExecutionProvider"]


def create_runtime_probe_router(probe_service) -> APIRouter:
    router = APIRouter(prefix="/api/vision/runtime", tags=["vision"])

    @router.post("/probe")
    async def probe(request: Request, body: RuntimeProbeRequest) -> dict[str, Any]:
        auth = getattr(request.app.state, "auth", None)
        context = getattr(request.state, "auth_context", None)
        if auth is None or context is None:
            raise HTTPException(401, "Authentication required")
        auth.authorize(context=context, action="core:processing_servers:write")
        try:
            return await probe_service(provider=body.provider)
        except RuntimeError as error:
            raise HTTPException(409, str(error)) from error

    return router


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", required=True, choices=[
        "CPUExecutionProvider", "CUDAExecutionProvider", "DmlExecutionProvider",
    ])
    args = parser.parse_args()
    result = probe_execution_provider(args.provider)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["state"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
