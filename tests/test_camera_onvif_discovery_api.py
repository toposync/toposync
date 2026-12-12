from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock

import pytest

from test_auth_local import _create_client, _setup_owner
from test_camera_pipeline_presets import _ExtensionEntryPoint
from toposync_ext_cameras import plugin
from toposync_ext_cameras.onvif.discovery import (
    OnvifDiscoveredDevice,
    OnvifDiscoveryResult,
    OnvifDiscoveryTarget,
)


DISCOVER = "/api/cameras/onvif/discover"
TARGET = OnvifDiscoveryTarget(host="192.0.2.255")


def _device(identifier, host):
    return OnvifDiscoveredDevice(
        device_id=identifier, xaddrs=[f"http://{host}/onvif/device_service"], scopes=[]
    )


@pytest.fixture
def discovery(tmp_path, monkeypatch):
    collect = Mock(return_value=OnvifDiscoveryResult(devices=[]))
    monkeypatch.setattr(plugin, "discover_onvif_devices_with_status", collect)
    monkeypatch.setattr(plugin, "resolve_onvif_discovery_targets", lambda: ([TARGET], []))
    monkeypatch.setenv("TOPOSYNC_ONVIF_DISCOVERY_TTL_S", "60")
    extension = _ExtensionEntryPoint("toposync_ext_cameras.plugin:CamerasExtension")
    with _create_client(tmp_path, monkeypatch, entry_points=[extension]) as client:
        _setup_owner(client)
        yield client, collect


def test_discovery_filters_raw_cache_after_collection_and_honors_force(discovery):
    client, collect = discovery
    settings = {
        "schema_version": 4,
        "devices": [
            {
                "id": "saved",
                "enabled": False,
                "control": {"type": "onvif"},
                "onvif": {
                    "device_id": "known",
                    "xaddr": "http://saved.test:8000/onvif/device_service",
                },
            }
        ],
    }
    saved = client.patch("/api/settings/extensions/com.toposync.cameras", json=settings)
    assert saved.status_code == 200, saved.text

    known = [_device("known", "moved.test"), _device("changed", "saved.test")]
    collect.return_value = OnvifDiscoveryResult(devices=known)
    response = client.post(
        DISCOVER,
        json={
            "timeout_ms": 6400,
            "max_rounds": 4,
            "force": True,
            "exclude_known": True,
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["devices"] == []
    assert result["only_known"] is True
    assert result["discovery_issue"] is None
    assert "moved.test" not in response.text
    collect.assert_called_once_with(
        timeout_s=6.4, max_rounds=4, attempts=2, max_results=128, targets=[TARGET]
    )

    cached = client.post(DISCOVER, json={"exclude_known": False}).json()
    assert cached["cached"] is True
    assert cached["only_known"] is False
    assert [device["device_id"] for device in cached["devices"]] == ["known", "changed"]
    collect.assert_called_once()

    collect.return_value = OnvifDiscoveryResult(devices=[*known, _device("new", "new.test")])
    fresh = client.post(DISCOVER, json={"force": True}).json()
    assert fresh["cached"] is False
    assert fresh["only_known"] is False
    assert [device["device_id"] for device in fresh["devices"]] == ["new"]
    assert collect.call_count == 2
    assert collect.call_args.kwargs["max_rounds"] == 1


def test_discovery_reports_network_issues_without_caching_failures(discovery, monkeypatch):
    client, collect = discovery
    for issue in ("access_denied", "network_error", None):
        collect.return_value = OnvifDiscoveryResult(devices=[], issue=issue)
        response = client.post(DISCOVER, json={})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["discovery_issue"] == issue
        assert result["only_known"] is False
        assert result["cached"] is False
        assert result["devices"] == []

    collect.return_value = OnvifDiscoveryResult(
        devices=[_device("available", "available.test")], issue="partial"
    )
    partial = client.post(DISCOVER, json={}).json()
    assert partial["discovery_issue"] == "partial"
    assert partial["devices"][0]["device_id"] == "available"
    cached = client.post(DISCOVER, json={}).json()
    assert cached["cached"] is True
    assert cached["discovery_issue"] == "partial"
    assert cached["devices"] == partial["devices"]
    assert collect.call_count == 4

    monkeypatch.setattr(plugin, "resolve_onvif_discovery_targets", lambda: ([], []))
    collect.return_value = OnvifDiscoveryResult(devices=[], issue="no_targets")
    missing = client.post(DISCOVER, json={}).json()
    assert missing["cached"] is False
    assert missing["discovery_issue"] == "no_targets"
    assert missing["targets"] == []
    assert missing["devices"] == []


def test_discovery_rejects_invalid_rounds_and_unauthorized_users_before_collection(discovery):
    client, collect = discovery
    for rounds in (0, 5):
        assert client.post(DISCOVER, json={"max_rounds": rounds}).status_code == 422
    credentials = {"username": "visitor", "password": "password123"}
    created = client.post(
        "/api/access/users",
        json={
            **credentials,
            "display_name": "Visitor",
            "role": "guest",
        },
    )
    assert created.status_code == 200, created.text
    client.cookies.clear()
    login = client.post("/api/auth/login", json={**credentials, "device_label": "test"})
    assert login.status_code == 200, login.text
    denied = client.post(DISCOVER, json={"force": True})
    assert denied.status_code == 403
    assert TARGET.host not in denied.text
    collect.assert_not_called()


def test_concurrent_discovery_reuses_first_result_without_overlapping_scans(discovery, monkeypatch):
    client, collect = discovery
    started, second_request = Event(), Event()
    iter_devices = plugin.iter_camera_devices

    def observe_settings(settings):
        if started.is_set():
            second_request.set()
        return iter_devices(settings)

    def wait_for_second_request(**kwargs):
        started.set()
        assert second_request.wait(timeout=5)
        return OnvifDiscoveryResult(devices=[_device("new", "new.test")])

    monkeypatch.setattr(plugin, "iter_camera_devices", observe_settings)
    collect.side_effect = wait_for_second_request
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(client.post, DISCOVER, json={"force": True})
        assert started.wait(timeout=5)
        second = client.post(DISCOVER, json={}).json()
        assert first.result().json()["cached"] is False
    assert second["cached"] is True
    assert second["devices"][0]["device_id"] == "new"
    collect.assert_called_once()
