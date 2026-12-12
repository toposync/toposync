from __future__ import annotations

import ipaddress
import json
import os
import socket
import time
import uuid
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Literal


MULTICAST_HOST = "239.255.255.250"
MULTICAST_PORT = 3702
LIMITED_BROADCAST_HOST = "255.255.255.255"


@dataclass(frozen=True, slots=True)
class OnvifDiscoveredDevice:
    device_id: str
    xaddrs: list[str]
    scopes: list[str]
    source_ip: str = ""
    name: str = ""
    hardware: str = ""

    @property
    def xaddr(self) -> str:
        return self.xaddrs[0] if self.xaddrs else ""


@dataclass(frozen=True, slots=True)
class OnvifDiscoveryTarget:
    host: str
    port: int = MULTICAST_PORT
    source: str = "configured"

    @property
    def label(self) -> str:
        if self.port == MULTICAST_PORT:
            return self.host
        return f"{self.host}:{self.port}"


DiscoveryIssue = Literal["no_targets", "network_error", "access_denied", "partial"]


@dataclass(frozen=True, slots=True)
class OnvifDiscoveryResult:
    devices: list[OnvifDiscoveredDevice]
    issue: DiscoveryIssue | None = None


def _safe_text(value: str | None) -> str:
    return str(value or "").strip()


def _split_ws(value: str) -> list[str]:
    return [item for item in str(value or "").split() if item]


def _parse_onvif_scopes(scopes: list[str]) -> tuple[str, str]:
    name = ""
    hardware = ""
    for scope in scopes:
        s = str(scope or "").strip()
        if not s:
            continue
        if s.startswith("onvif://www.onvif.org/name/"):
            name = urllib.parse.unquote(s.split("/name/", 1)[1]).strip()
            continue
        if s.startswith("onvif://www.onvif.org/hardware/"):
            hardware = urllib.parse.unquote(s.split("/hardware/", 1)[1]).strip()
            continue
    return name, hardware


def _env_bool(name: str, *, default: bool) -> bool:
    raw = str(os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def _append_target(
    out: list[OnvifDiscoveryTarget],
    seen: set[tuple[str, int]],
    host: str,
    *,
    port: int = MULTICAST_PORT,
    source: str,
) -> None:
    normalized_host = str(host or "").strip()
    if not normalized_host:
        return
    try:
        normalized_port = int(port)
    except Exception:
        normalized_port = MULTICAST_PORT
    if normalized_port <= 0 or normalized_port > 65535:
        normalized_port = MULTICAST_PORT
    key = (normalized_host, normalized_port)
    if key in seen:
        return
    seen.add(key)
    out.append(OnvifDiscoveryTarget(host=normalized_host, port=normalized_port, source=source))


def _parse_configured_targets(raw: str | None) -> list[OnvifDiscoveryTarget]:
    out: list[OnvifDiscoveryTarget] = []
    seen: set[tuple[str, int]] = set()
    for item in str(raw or "").replace(";", ",").split(","):
        value = item.strip()
        if not value:
            continue
        host = value
        port = MULTICAST_PORT
        if ":" in value and not value.startswith("["):
            maybe_host, maybe_port = value.rsplit(":", 1)
            try:
                port = int(maybe_port)
                host = maybe_host
            except ValueError:
                host = value
                port = MULTICAST_PORT
        _append_target(out, seen, host, port=port, source="env")
    return out


def _broadcast_from_cidr(raw: str) -> str:
    try:
        interface = ipaddress.ip_interface(str(raw or "").strip())
    except ValueError:
        return ""
    ip = interface.ip
    network = interface.network
    if ip.version != 4:
        return ""
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return ""
    if network.prefixlen >= 31:
        return ""
    broadcast = network.broadcast_address
    if broadcast.is_unspecified or broadcast.is_loopback or broadcast.is_multicast:
        return ""
    return str(broadcast)


def _iter_network_ip_addresses(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        out: list[str] = []
        for item in value:
            out.extend(_iter_network_ip_addresses(item))
        return out
    if isinstance(value, dict):
        out: list[str] = []
        for key in ("ip_address", "address", "addresses"):
            if key in value:
                out.extend(_iter_network_ip_addresses(value.get(key)))
        ipv4 = value.get("ipv4")
        if isinstance(ipv4, dict):
            out.extend(_iter_network_ip_addresses(ipv4))
        return out
    return []


def _supervisor_network_info() -> dict[str, object]:
    token = str(os.getenv("SUPERVISOR_TOKEN") or "").strip()
    if not token:
        return {}
    supervisor_url = str(os.getenv("SUPERVISOR") or "http://supervisor").strip().rstrip("/")
    if not supervisor_url:
        supervisor_url = "http://supervisor"
    req = urllib.request.Request(
        f"{supervisor_url}/network/info",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=2.0) as response:  # noqa: S310
        payload = json.loads(response.read().decode("utf-8"))
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        return payload["data"]
    return payload if isinstance(payload, dict) else {}


def _supervisor_broadcast_targets() -> tuple[list[OnvifDiscoveryTarget], list[str]]:
    if not _env_bool("TOPOSYNC_ONVIF_DISCOVERY_SUPERVISOR_NETWORK", default=True):
        return [], []
    if not os.getenv("SUPERVISOR_TOKEN"):
        return [], []

    warnings: list[str] = []
    try:
        info = _supervisor_network_info()
    except Exception as exc:
        return [], [f"Could not read Home Assistant Supervisor network info: {exc}"]

    interfaces_raw = info.get("interfaces")
    if isinstance(interfaces_raw, dict):
        interfaces = list(interfaces_raw.values())
    elif isinstance(interfaces_raw, list):
        interfaces = interfaces_raw
    else:
        interfaces = []

    out: list[OnvifDiscoveryTarget] = []
    seen: set[tuple[str, int]] = set()
    for item in interfaces:
        if not isinstance(item, dict):
            continue
        if item.get("enabled") is False or item.get("connected") is False:
            continue
        for address in _iter_network_ip_addresses(item):
            broadcast = _broadcast_from_cidr(address)
            if broadcast:
                _append_target(out, seen, broadcast, source="home-assistant")

    if not out:
        warnings.append("Home Assistant Supervisor did not report an IPv4 LAN broadcast address.")
    return out, warnings


def resolve_onvif_discovery_targets() -> tuple[list[OnvifDiscoveryTarget], list[str]]:
    targets: list[OnvifDiscoveryTarget] = []
    seen: set[tuple[str, int]] = set()
    warnings: list[str] = []

    if _env_bool("TOPOSYNC_ONVIF_DISCOVERY_MULTICAST", default=True):
        _append_target(targets, seen, MULTICAST_HOST, source="multicast")
    if _env_bool("TOPOSYNC_ONVIF_DISCOVERY_LIMITED_BROADCAST", default=True):
        _append_target(targets, seen, LIMITED_BROADCAST_HOST, source="broadcast")

    supervisor_targets, supervisor_warnings = _supervisor_broadcast_targets()
    for target in supervisor_targets:
        _append_target(targets, seen, target.host, port=target.port, source=target.source)
    warnings.extend(supervisor_warnings)

    for target in _parse_configured_targets(os.getenv("TOPOSYNC_ONVIF_DISCOVERY_TARGETS")):
        _append_target(targets, seen, target.host, port=target.port, source=target.source)

    if not targets:
        warnings.append("No ONVIF discovery targets are configured.")
    return targets, warnings


def parse_ws_discovery_probe_matches(payload: bytes, *, source_ip: str = "") -> list[OnvifDiscoveredDevice]:
    """Parse a WS-Discovery ProbeMatches SOAP response.

    This intentionally uses wildcard namespaces to work across vendor variations.
    """
    try:
        root = ET.fromstring(payload)
    except Exception:
        return []

    out: list[OnvifDiscoveredDevice] = []
    for match in root.findall(".//{*}ProbeMatch"):
        device_id = _safe_text(match.findtext(".//{*}EndpointReference/{*}Address")) or _safe_text(
            match.findtext(".//{*}Address")
        )
        xaddrs_raw = _safe_text(match.findtext(".//{*}XAddrs"))
        scopes_raw = _safe_text(match.findtext(".//{*}Scopes"))

        xaddrs = [item for item in _split_ws(xaddrs_raw) if item.startswith(("http://", "https://"))]
        scopes = _split_ws(scopes_raw)
        name, hardware = _parse_onvif_scopes(scopes)

        if not device_id and xaddrs:
            device_id = xaddrs[0]
        if not device_id:
            continue

        out.append(
            OnvifDiscoveredDevice(
                device_id=device_id,
                xaddrs=xaddrs,
                scopes=scopes,
                source_ip=str(source_ip or "").strip(),
                name=name,
                hardware=hardware,
            )
        )
    return out


def _discovery_probe() -> bytes:
    message_id = f"uuid:{uuid.uuid4()}"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
        'xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" '
        'xmlns:dn="http://www.onvif.org/ver10/network/wsdl">'
        "<e:Header>"
        f"<w:MessageID>{message_id}</w:MessageID>"
        "<w:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>"
        "<w:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action>"
        "</e:Header>"
        "<e:Body>"
        "<d:Probe>"
        "<d:Types>dn:NetworkVideoTransmitter</d:Types>"
        "</d:Probe>"
        "</e:Body>"
        "</e:Envelope>"
    ).encode("utf-8")


def _send_probe(
    sock: socket.socket,
    probe: bytes,
    targets: list[OnvifDiscoveryTarget],
    deadline: float,
    denied: set[OnvifDiscoveryTarget],
) -> set[OnvifDiscoveryTarget]:
    sent = set()
    for target in targets:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sock.settimeout(min(remaining, 0.18))
        try:
            sock.sendto(probe, (target.host, target.port))
            sent.add(target)
        except PermissionError:
            denied.add(target)
        except OSError:
            denied.discard(target)
    return sent


def _collect_replies(
    sock: socket.socket,
    deadline: float,
    devices: dict[str, OnvifDiscoveredDevice],
    max_results: int,
) -> None:
    while len(devices) < max_results:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        sock.settimeout(remaining)
        try:
            data, addr = sock.recvfrom(64 * 1024)
        except socket.timeout:
            return

        for item in parse_ws_discovery_probe_matches(data, source_ip=addr[0]):
            existing = devices.get(item.device_id)
            if existing is None:
                devices[item.device_id] = item
                if len(devices) >= max_results:
                    return
            else:
                devices[item.device_id] = OnvifDiscoveredDevice(
                    device_id=item.device_id,
                    xaddrs=list(dict.fromkeys([*existing.xaddrs, *item.xaddrs])),
                    scopes=list(dict.fromkeys([*existing.scopes, *item.scopes])),
                    name=existing.name or item.name,
                    hardware=existing.hardware or item.hardware,
                    source_ip=existing.source_ip or item.source_ip,
                )


def discover_onvif_devices_with_status(
    *,
    timeout_s: float = 1.2,
    attempts: int = 2,
    max_results: int = 64,
    targets: list[OnvifDiscoveryTarget] | None = None,
    max_rounds: int = 1,
) -> OnvifDiscoveryResult:
    """Share one time budget across rounds. Finish the first round with replies."""
    if targets is None:
        targets, _ = resolve_onvif_discovery_targets()
    if not targets:
        return OnvifDiscoveryResult([], "no_targets")

    timeout_s = max(0.2, float(timeout_s))
    attempts = max(1, min(6, int(attempts)))
    max_results = max(1, min(512, int(max_results)))
    # Preserve at least 200 ms per round for callers with a short time budget.
    rounds = max(1, min(4, int(max_rounds), int(timeout_s * 1000) // 200))
    interval = timeout_s / (rounds * attempts)
    devices: dict[str, OnvifDiscoveredDevice] = {}
    completed: set[OnvifDiscoveryTarget] = set()
    denied: set[OnvifDiscoveryTarget] = set()
    started = time.monotonic()

    for index in range(rounds):
        first_slot = index * attempts
        # A failed socket may return immediately while the system prompt is open.
        delay = started + first_slot * interval - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        if time.monotonic() >= started + (first_slot + attempts) * interval:
            continue
        probe = _discovery_probe()
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
                sock.bind(("", 0))
                for slot in range(first_slot, first_slot + attempts):
                    deadline = started + (slot + 1) * interval
                    sent = _send_probe(sock, probe, targets, deadline, denied)
                    # Keep listening for late replies even if a resend failed.
                    _collect_replies(sock, deadline, devices, max_results)
                    completed.update(sent)
                    if len(devices) >= max_results:
                        break
        except PermissionError:
            denied.update(targets)
        except OSError:
            denied.clear()
        if devices:
            break

    # A completed send/listen window supersedes a transient error on that path.
    issue: DiscoveryIssue | None = None
    if not completed.issuperset(targets):
        if devices or completed:
            issue = "partial"
        elif denied.issuperset(targets):
            issue = "access_denied"
        else:
            issue = "network_error"
    return OnvifDiscoveryResult(list(devices.values()), issue)


def discover_onvif_devices(
    *,
    timeout_s: float = 1.2,
    attempts: int = 2,
    max_results: int = 64,
    targets: list[OnvifDiscoveryTarget] | None = None,
) -> list[OnvifDiscoveredDevice]:
    """Broadcast WS-Discovery probes and collect ONVIF devices."""
    return discover_onvif_devices_with_status(
        timeout_s=timeout_s, attempts=attempts, max_results=max_results, targets=targets
    ).devices
