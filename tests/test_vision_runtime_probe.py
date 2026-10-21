from __future__ import annotations

import pytest

from toposync_ext_vision.processing.runtime_probe import (
    last_execution_provider_probe,
    probe_execution_provider,
)


@pytest.fixture(autouse=True)
def isolate_probe_receipts():
    from toposync_ext_vision.processing import runtime_probe

    previous = runtime_probe._last_results.copy()
    runtime_probe._last_results.clear()
    yield
    runtime_probe._last_results.clear()
    runtime_probe._last_results.update(previous)


def test_cpu_probe_checks_variable_inputs_and_kernel():
    result = probe_execution_provider("CPUExecutionProvider")
    assert result["state"] == "passed", result
    assert result["scope"] == "variable_input_matmul"
    assert result["kernel"]["provider"] == "CPUExecutionProvider"
    assert result["kernel"]["events"] == 3
    assert result["checked_at"]
    assert last_execution_provider_probe("CPUExecutionProvider") == result


def test_advertised_cuda_without_native_libraries_fails(monkeypatch):
    import onnxruntime as ort

    monkeypatch.setattr(ort, "get_available_providers", lambda: ["CUDAExecutionProvider"])
    def missing_library(*args, **kwargs):
        raise RuntimeError("libcudnn.so.9 unavailable")
    monkeypatch.setattr(ort, "InferenceSession", missing_library)
    result = probe_execution_provider("CUDAExecutionProvider")
    assert result["state"] == "failed"
    assert result["reason"] == "session_or_numerical_check_failed"
    assert result["kernel"] is None


def test_provider_fallback_does_not_certify_cuda(monkeypatch):
    import onnxruntime as ort

    class FallbackSession:
        def disable_fallback(self):
            pass
        def get_providers(self):
            return ["CPUExecutionProvider"]

    monkeypatch.setattr(ort, "get_available_providers", lambda: ["CUDAExecutionProvider"])
    monkeypatch.setattr(ort, "InferenceSession", lambda *args, **kwargs: FallbackSession())
    result = probe_execution_provider("CUDAExecutionProvider")
    assert result["state"] == "failed"
    assert result["reason"] == "session_provider_fallback"


def test_missing_provider_is_not_reached(monkeypatch):
    import onnxruntime as ort

    monkeypatch.setattr(ort, "get_available_providers", lambda: ["CPUExecutionProvider"])
    result = probe_execution_provider("CUDAExecutionProvider")
    assert result["state"] == "not_reached"
    assert result["reason"] == "provider_unavailable"


def test_probe_route_requires_authenticated_processing_write(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from toposync.app import create_app
    from toposync_ext_vision.plugin import VisionExtension
    import toposync.extensions.manager as manager

    class EntryPoint:
        name = "vision"
        def load(self):
            return VisionExtension

    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "enforced")
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")
    monkeypatch.setattr(manager, "_iter_entry_points", lambda _group: [EntryPoint()])
    with TestClient(create_app()) as client:
        payload = {"provider": "CPUExecutionProvider"}
        setup = client.post("/api/auth/setup", json={
            "username": "owner", "display_name": "Owner", "password": "password123", "device_label": "pytest",
        })
        assert setup.status_code == 200, setup.text
        cookies = dict(client.cookies)
        client.cookies.clear()
        assert client.post("/api/vision/runtime/probe", json=payload).status_code == 401
        client.cookies.update(cookies)
        result = client.post("/api/vision/runtime/probe", json=payload)
        assert result.status_code == 200, result.text
        assert result.json()["state"] == "passed"
        assert client.post("/api/vision/runtime/probe", json={"provider": "other"}).status_code == 422


def test_overlapping_packages_cannot_pass_explicit_probe(monkeypatch):
    from toposync_ext_vision.processing import runtime_probe

    monkeypatch.setattr(runtime_probe.metadata, "version", lambda name: "1.30.0")
    result = probe_execution_provider("CUDAExecutionProvider")
    assert result["state"] == "failed"
    assert result["reason"] == "overlapping_distributions"
    assert result["kernel"] is None


@pytest.mark.parametrize(("requested", "observed", "operator", "event_name", "expected"), [
    ("DmlExecutionProvider", "DmlExecutionProvider", "DmlFusedNode_0_0", "DmlFusedNode_0_0_kernel_time", True),
    ("CPUExecutionProvider", "CPUExecutionProvider", "MatMul", "probe_kernel_time", True),
    ("DmlExecutionProvider", "CPUExecutionProvider", "MatMul", "probe_kernel_time", False),
    ("DmlExecutionProvider", "DmlExecutionProvider", "Memcpy", "copy_kernel_time", False),
    ("CUDAExecutionProvider", "CUDAExecutionProvider", "DmlFusedNode_0_0", "probe_kernel_time", False),
    ("DmlExecutionProvider", "DmlExecutionProvider", "DmlFusedNode_0_0", "probe_fence_after", False),
])
def test_probe_kernel_profile_recognizes_scoped_directml_fusion(requested, observed, operator, event_name, expected):
    from toposync_ext_vision.processing.runtime_probe import _is_probe_kernel

    event = {"name": event_name, "args": {"provider": observed, "op_name": operator}}
    assert _is_probe_kernel(event, requested) is expected
