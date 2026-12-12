from __future__ import annotations

import pytest

from toposync_ext_cameras.onvif import parse_ws_discovery_probe_matches
from toposync_ext_cameras.onvif.discovery import resolve_onvif_discovery_targets
import toposync_ext_cameras.onvif.discovery as discovery_mod


def test_parse_ws_discovery_probe_matches_extracts_device_id_xaddrs_and_scopes() -> None:
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope"
            xmlns:wsa="http://schemas.xmlsoap.org/ws/2004/08/addressing"
            xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery">
  <e:Body>
    <d:ProbeMatches>
      <d:ProbeMatch>
        <wsa:EndpointReference><wsa:Address>urn:uuid:1234</wsa:Address></wsa:EndpointReference>
        <d:Types>dn:NetworkVideoTransmitter</d:Types>
        <d:Scopes>
          onvif://www.onvif.org/name/Front%20Gate
          onvif://www.onvif.org/hardware/Tapo%20C200
        </d:Scopes>
        <d:XAddrs>http://192.168.0.10/onvif/device_service</d:XAddrs>
      </d:ProbeMatch>
    </d:ProbeMatches>
  </e:Body>
</e:Envelope>
"""

    devices = parse_ws_discovery_probe_matches(xml, source_ip="192.168.0.10")
    assert len(devices) == 1
    d = devices[0]
    assert d.device_id == "urn:uuid:1234"
    assert d.xaddrs == ["http://192.168.0.10/onvif/device_service"]
    assert d.source_ip == "192.168.0.10"
    assert d.name == "Front Gate"
    assert d.hardware == "Tapo C200"


def test_resolve_onvif_discovery_targets_includes_configured_targets(monkeypatch) -> None:
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    monkeypatch.setenv("TOPOSYNC_ONVIF_DISCOVERY_TARGETS", "192.168.0.255,10.0.0.255:3703")

    targets, warnings = resolve_onvif_discovery_targets()

    assert warnings == []
    assert [target.label for target in targets] == [
        "239.255.255.250",
        "255.255.255.255",
        "192.168.0.255",
        "10.0.0.255:3703",
    ]


def test_resolve_onvif_discovery_targets_uses_home_assistant_supervisor_network(
    monkeypatch,
) -> None:
    monkeypatch.setenv("SUPERVISOR_TOKEN", "test-token")
    monkeypatch.delenv("TOPOSYNC_ONVIF_DISCOVERY_TARGETS", raising=False)
    monkeypatch.setattr(
        discovery_mod,
        "_supervisor_network_info",
        lambda: {
            "interfaces": [
                {
                    "enabled": True,
                    "connected": True,
                    "ipv4": {"ip_address": "192.168.0.100/24"},
                },
                {
                    "enabled": True,
                    "connected": True,
                    "ipv4": {"ip_address": "172.30.32.1/23"},
                },
            ]
        },
    )

    targets, warnings = resolve_onvif_discovery_targets()

    assert warnings == []
    assert "192.168.0.255" in [target.label for target in targets]
    assert "172.30.33.255" in [target.label for target in targets]


class DiscoveryNetwork:
    """Advance a virtual clock only while sleeping or waiting for UDP replies."""

    def __init__(self, monkeypatch):
        self.now = 0.0
        self.sent = []
        self.opened = self.closed = 0
        self.respond = lambda host: []
        self.receive_error = None
        monkeypatch.setattr(discovery_mod, "time", self)
        monkeypatch.setattr(discovery_mod.socket, "socket", self.socket)

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds > 0
        self.now += seconds

    def socket(self, *args):
        self.opened += 1
        return DiscoverySocket(self)


class DiscoverySocket:
    def __init__(self, network):
        self.network = network
        self.queue = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        self.network.closed += 1

    def setsockopt(self, *args):
        pass

    def bind(self, address):
        pass

    def settimeout(self, timeout):
        self.timeout = timeout

    def sendto(self, probe, address):
        self.network.sent.append((round(self.network.now, 3), address[0]))
        self.queue.extend(self.network.respond(address[0]))
        return len(probe)

    def recvfrom(self, size):
        if self.queue:
            return self.queue.pop(0), ("192.0.2.1", 3702)
        if self.network.receive_error:
            raise self.network.receive_error
        self.network.sleep(self.timeout)
        raise TimeoutError


def _match(identifier="camera", path="main"):
    return (
        f"<Envelope><ProbeMatch><Address>{identifier}</Address>"
        f"<XAddrs>http://camera.test/{path}</XAddrs></ProbeMatch></Envelope>"
    ).encode()


def _search(*hosts, timeout_s=6.4, max_results=128):
    return discovery_mod.discover_onvif_devices_with_status(
        targets=[discovery_mod.OnvifDiscoveryTarget(host) for host in hosts],
        timeout_s=timeout_s,
        max_rounds=4,
        max_results=max_results,
    )


@pytest.mark.parametrize(("allowed_at", "rounds"), [(0.5, 1), (2.5, 3), (5.0, 4)])
@pytest.mark.parametrize("silent_drop", [False, True])
def test_one_search_recovers_when_access_becomes_available(
    monkeypatch, allowed_at, rounds, silent_drop
):
    network = DiscoveryNetwork(monkeypatch)

    def respond(host):
        if network.now >= allowed_at:
            return [_match()]
        if silent_drop:
            return []
        raise PermissionError

    network.respond = respond
    result = _search("multicast", "broadcast")
    assert [device.device_id for device in result.devices] == ["camera"]
    assert result.issue is None
    assert network.sent == [
        (round(index * 0.8, 3), host)
        for index in range(rounds * 2)
        for host in ("multicast", "broadcast")
    ]
    assert network.now == pytest.approx(rounds * 1.6)
    assert network.opened == network.closed == rounds


def test_collect_full_first_round_and_merge_replies(monkeypatch):
    network = DiscoveryNetwork(monkeypatch)
    network.respond = lambda host: (
        [_match()] if network.now == 0 else [_match(path="sub"), _match("second")]
    )
    result = _search("multicast")
    assert [item.device_id for item in result.devices] == ["camera", "second"]
    assert result.devices[0].xaddrs == ["http://camera.test/main", "http://camera.test/sub"]
    assert network.now == pytest.approx(1.6)
    assert network.opened == network.closed == 1


@pytest.mark.parametrize(
    "error, issue", [(PermissionError, "access_denied"), (OSError, "network_error"), (None, None)]
)
def test_silence_and_persistent_failures_are_distinct_and_bounded(monkeypatch, error, issue):
    network = DiscoveryNetwork(monkeypatch)

    def respond(host):
        if error:
            raise error("private detail")
        return []

    network.respond = respond
    result = _search("multicast")
    assert result.devices == []
    assert result.issue == issue
    assert network.opened == network.closed == 4
    assert len(network.sent) == 8
    assert network.now == pytest.approx(6.4)


def test_discovery_without_targets_does_not_open_socket(monkeypatch):
    network = DiscoveryNetwork(monkeypatch)
    assert _search().issue == "no_targets"
    assert network.opened == 0


def test_one_failed_destination_preserves_other_replies(monkeypatch):
    network = DiscoveryNetwork(monkeypatch)

    def respond(host):
        if host == "broadcast":
            raise PermissionError
        return [_match()]

    network.respond = respond
    result = _search("multicast", "broadcast")
    assert result.issue == "partial"
    assert len(result.devices) == 1
    assert network.opened == network.closed == 1


def test_receive_failure_is_reported_without_busy_loop(monkeypatch):
    network = DiscoveryNetwork(monkeypatch)
    network.receive_error = OSError("private detail")
    assert _search("multicast").issue == "network_error"
    assert [at for at, _ in network.sent] == [0, 1.6, 3.2, 4.8]
    assert network.opened == network.closed == 4


def test_small_budget_and_legacy_list_return(monkeypatch):
    network = DiscoveryNetwork(monkeypatch)
    assert not _search("multicast", timeout_s=0.2).devices
    assert network.now == pytest.approx(0.2)
    assert network.opened == network.closed == 1
    network.respond = lambda host: [_match(), _match("second")]
    devices = discovery_mod.discover_onvif_devices(
        targets=[discovery_mod.OnvifDiscoveryTarget("multicast")],
        max_results=1,
    )
    assert [device.device_id for device in devices] == ["camera"]
    assert network.opened == network.closed == 2


def test_public_search_retries_after_permission_prompt(monkeypatch):
    network = DiscoveryNetwork(monkeypatch)

    def respond(host):
        if network.now < 0.5:
            raise PermissionError
        return [_match()]

    network.respond = respond
    devices = discovery_mod.discover_onvif_devices(
        timeout_s=1.6, targets=[discovery_mod.OnvifDiscoveryTarget("multicast")]
    )
    assert [device.device_id for device in devices] == ["camera"]


def test_failed_socket_setup_is_retried_on_the_next_round(monkeypatch):
    network = DiscoveryNetwork(monkeypatch)
    network.respond = lambda host: [_match()]

    def bind(sock, address):
        if network.now < 1.0:
            raise PermissionError

    monkeypatch.setattr(DiscoverySocket, "bind", bind)
    result = _search("multicast")
    assert result.issue is None
    assert len(result.devices) == 1
    assert network.sent == [(1.6, "multicast"), (2.4, "multicast")]
    assert network.opened == network.closed == 2
