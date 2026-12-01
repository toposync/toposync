"""Read-only device inventory; advertised support is not physical verification."""

from __future__ import annotations

import asyncio
import time
from dataclasses import asdict
from urllib.parse import urlsplit

from .client import OnvifClient, OnvifError
from .events import OnvifCameraEventContext, OnvifEventsClient


def camera_service_address(device_address: str, service_address: str) -> str:
    device, service = urlsplit(device_address), urlsplit(service_address)
    if (service.scheme not in {"http", "https"} or not service.hostname
            or service.hostname.lower() != (device.hostname or "").lower()
            or service.username is not None or service.password is not None):
        raise OnvifError("Service address does not belong to the configured camera")
    return service_address


async def qualify_observation_signal(*, camera_id, source, selection, catalog, events):
    """Qualify a selected Boolean property against its exact physical video source."""
    if not selection.coverage_confirmed:
        raise ValueError("Confirm event coverage and reopening latency for this source")
    origin = source.get("origin") or {}
    if origin.get("type") not in {"onvif_profile", "rtsp"} or not origin.get("profile_token"):
        raise ValueError("Optimization requires an exactly bound ONVIF video profile")
    inventory = await catalog.inspect(camera_id)
    profiles = [
        item
        for item in inventory.get("profiles", [])
        if item.get("token") == origin["profile_token"]
    ]
    if len(profiles) != 1:
        raise ValueError("The video profile could not be confirmed")
    profile = profiles[0]
    if origin.get("type") == "rtsp" and not await catalog.matches_stream(
        camera_id,
        profile_token=origin["profile_token"],
        rtsp_url=str(origin.get("rtsp_url") or ""),
        binding=(origin.get("metadata") or {}).get("onvif_profile_binding"),
    ):
        raise ValueError("The RTSP stream does not match the selected ONVIF profile")
    expected = {
        "VideoSourceToken": profile.get("video_source_token"),
        "VideoSourceConfigurationToken": profile.get("video_source_configuration_token"),
    }
    if selection.topic == "VideoSource/MotionAlarm":
        expected["Source"] = profile.get("video_source_token")
    matching = [name for name in expected if name in selection.source]
    if not matching or any(
        not expected[name] or selection.source[name] != expected[name] for name in matching
    ):
        raise ValueError("Event origin does not match the selected video source")
    descriptors = [
        item
        for item in inventory.get("events", [])
        if item.get("topic") == selection.topic
        and item.get("qualified_topic") == selection.qualified_topic
        and item.get("item_name") == selection.item_name
        and item.get("is_property")
        and item.get("is_boolean")
    ]
    if (
        len(descriptors) != 1
        or selection.topic
        not in {
            "RuleEngine/CellMotionDetector/Motion",
            "VideoSource/MotionAlarm",
            "RuleEngine/PeopleDetector/People",
            "RuleEngine/PeopleDetector/Person",
        }
        or not selection.qualified_topic.startswith("{http://www.onvif.org/ver10/topics}")
    ):
        raise ValueError("This event's detection semantics are not integrated")
    observed = await events.snapshot(
        camera_id=camera_id,
        topic=selection.topic,
        item_name=selection.item_name,
        qualified_topic=selection.qualified_topic,
        source=selection.source,
        key=selection.key,
    )
    if (
        not observed.get("known")
        or not observed.get("available")
        or type(observed.get("value")) is not bool
    ):
        raise ValueError("Observe and synchronize the selected camera event first")
    return observed


class OnvifCapabilitiesCatalog:
    def __init__(self, resolve_context, event_manager):
        self._resolve_context = resolve_context
        self._event_manager = event_manager
        self._cache = {}
        self._locks = {}

    async def inspect(self, camera_id: str, *, refresh: bool = False) -> dict:
        lock = self._locks.setdefault(camera_id, asyncio.Lock())
        async with lock:
            context = await self._resolve_context(camera_id)
            cached = self._cache.get(camera_id)
            if not refresh and cached and cached[0] == context and time.time() < cached[1]["valid_until"]:
                return cached[1]
            result = await self._inspect(context, refresh=refresh)
            self._cache[camera_id] = (context, result)
            return result

    async def matches_stream(self, camera_id: str, *, profile_token: str, rtsp_url: str, binding: dict | None = None) -> bool:
        context = await self._resolve_context(camera_id)
        client = OnvifClient(xaddr=context.xaddr, username=context.username,
                             password=context.password, timeout_s=context.timeout_s)
        media_address, _ = await client.get_capabilities()
        if not media_address:
            return False
        discovered = await client.get_stream_uri(camera_service_address(context.xaddr, media_address),
                                                 profile_token=profile_token)
        def identity(raw):
            parsed = urlsplit(raw)
            return (parsed.scheme.lower(), (parsed.hostname or "").lower(), parsed.port or 554,
                    parsed.path, parsed.query)
        candidate = rtsp_url
        if (isinstance(binding, dict) and binding.get("profile_token") == profile_token
                and isinstance(binding.get("rtsp_url"), str)
                and isinstance(binding.get("upstream_rtsp_url"), str)
                and identity(binding["rtsp_url"]) == identity(rtsp_url)):
            candidate = binding["upstream_rtsp_url"]
        return identity(discovered) == identity(candidate)

    async def _inspect(self, context: OnvifCameraEventContext, *, refresh: bool) -> dict:
        client = OnvifClient(xaddr=context.xaddr, username=context.username,
                             password=context.password, timeout_s=context.timeout_s)
        now = time.time()
        result = {"camera_id": context.camera_id, "camera_name": context.camera_name,
                  "queried_at": now, "valid_until": now + 300,
                  "identification": {}, "services": [], "profiles": [], "events": [],
                  "ptz_nodes": [], "read_only": True, "physical_validation": "not_performed",
                  "sections": {}, "warnings": []}

        async def read(section, operation):
            try:
                value = await asyncio.wait_for(operation(), timeout=20)
                result["sections"][section] = "consulted"
                return value
            except Exception:
                result["sections"][section] = "unknown"
                result["warnings"].append(section)
                return None

        identification, services, addresses = await asyncio.gather(
            read("identification", client.get_device_information),
            read("services", OnvifEventsClient(client).get_services),
            read("media", client.get_capabilities),
        )
        result["identification"] = identification or {}
        result["services"] = [{"namespace": item.namespace, "status": "announced",
                               "integrated": item.namespace in {
                                   "http://www.onvif.org/ver10/media/wsdl",
                                   "http://www.onvif.org/ver20/ptz/wsdl",
                                   "http://www.onvif.org/ver10/events/wsdl"}}
                              for item in services or []]
        if addresses:
            media_address, ptz_address = addresses
            if media_address:
                inventories = {}
                profiles = await read("profiles", lambda: client.get_profiles(
                    camera_service_address(context.xaddr, media_address)))
                for profile in (profiles or [])[:32]:
                    row = asdict(profile)
                    row["ptz"] = None
                    row["ptz_status"] = None
                    if profile.has_ptz and ptz_address:
                        row["ptz"] = await read(f"ptz:{profile.token}", lambda: client.get_ptz_capabilities(
                            camera_service_address(context.xaddr, ptz_address),
                            profile_token=profile.token, configuration_token=profile.ptz_configuration_token))
                        status = await read(f"ptz_status:{profile.token}", lambda: client.get_ptz_status(
                            camera_service_address(context.xaddr, ptz_address), profile_token=profile.token))
                        row["ptz_status"] = asdict(status) if status is not None else None
                        capabilities = row["ptz"] or {}
                        if capabilities.get("reasons"):
                            result["warnings"].append(f"ptz:{profile.token}")
                        node_token = capabilities.get("node_token")
                        key = ("node", node_token) if node_token else ("profile", profile.token)
                        if key not in inventories:
                            presets = await read(f"presets:{profile.token}", lambda: client.get_ptz_presets(
                                camera_service_address(context.xaddr, ptz_address), profile_token=profile.token))
                            maximum = (capabilities.get("presets") or {}).get("maximum_count")
                            count = len(presets) if presets is not None else None
                            contradictory = presets is not None and (
                                len({preset.token for preset in presets}) != count
                                or maximum is not None and count > maximum
                            )
                            inventories[key] = {
                                "node_token": node_token, "profile_tokens": [], "configuration_tokens": [],
                                "presets": [asdict(preset) for preset in presets] if presets is not None else None,
                                "maximum_count": maximum, "used_count": count,
                                "available_count": maximum - count if maximum is not None and count is not None and not contradictory else None,
                                "status": "contradictory" if contradictory else "consulted" if presets is not None else "unknown",
                                "physical_validation": "not_performed",
                            }
                        inventory = inventories[key]
                        inventory["profile_tokens"].append(profile.token)
                        configuration_token = capabilities.get("configuration_token")
                        if configuration_token and configuration_token not in inventory["configuration_tokens"]:
                            inventory["configuration_tokens"].append(configuration_token)
                        maximum = (capabilities.get("presets") or {}).get("maximum_count")
                        if maximum is not None and inventory["maximum_count"] is None and inventory["status"] != "contradictory":
                            inventory["maximum_count"] = maximum
                            count = inventory["used_count"]
                            if count is not None:
                                if count > maximum:
                                    inventory["status"] = "contradictory"
                                else:
                                    inventory["available_count"] = maximum - count
                        elif maximum is not None and inventory["maximum_count"] != maximum:
                            inventory.update(status="contradictory", maximum_count=None, available_count=None)
                        if inventory["status"] == "contradictory":
                            result["warnings"].append(f"presets:{profile.token}")
                    result["profiles"].append(row)
                result["ptz_nodes"] = list(inventories.values())
        events = await read("events", lambda: self._event_manager.list_descriptors(
            context.camera_id, refresh=refresh))
        if events:
            result["events"] = events.get("events", [])[:256]
            result["observed_states"] = events.get("observed_states", [])[:256]
            result["observation"] = events.get("observation", "not_observed")
        else:
            result["observed_states"] = []
            result["observation"] = "unavailable"
        result["valid_until"] = time.time() + (30 if result["warnings"] else 300)
        result["status"] = "partial" if result["warnings"] else "consulted"
        return result
