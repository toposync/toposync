"""Camera I/O for autonomous panoramas, without changing camera configuration.

Only the shared fenced controller moves the head. Decoder time is never
presented as media/exposure time, and visual evidence does not change the
controller's geometry_safe contract.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import math
import re
import time
import uuid
from typing import Any, Awaitable, Callable, Literal

import numpy as np

from .ptz_availability import PtzAvailabilityError
from .capture_service import CameraCaptureRequest, navigation_capture_fps
from .onvif.client import NORMALIZED_ZOOM_POSITION_SPACE, pending_status_completion
from .onvif.reolink_cgi import ReolinkCgiClient
from .ptz_controller import PtzControlError, PtzFailureCode, PtzFailureStage
from .settings import (
    camera_source_has_ptz,
    get_camera_device,
    get_camera_source,
    normalize_cameras_settings,
)

# The controller holds an automatic lease after a completed command, including
# Stop. These states alone never certify the physical state of the head.
CONTROL_REST_STATES = frozenset({"idle", "manual_override", "acquired", "holding"})


class PanoramaCaptureError(RuntimeError):
    """A public, credential-free failure code for the acquisition job."""

    def __init__(
        self,
        code: str,
        *,
        ptz_failure_code: PtzFailureCode | str | None = None,
        ptz_failure_stage: PtzFailureStage | str | None = None,
    ):
        super().__init__(code)
        self.code = code
        self.ptz_failure_code: str | None = None
        self.ptz_failure_stage: str | None = None
        if ptz_failure_code is not None:
            try:
                self.ptz_failure_code = PtzFailureCode(ptz_failure_code).value
            except (TypeError, ValueError):
                self.ptz_failure_code = PtzFailureCode.UNKNOWN.value
        if ptz_failure_stage is not None:
            try:
                self.ptz_failure_stage = PtzFailureStage(ptz_failure_stage).value
            except (TypeError, ValueError):
                self.ptz_failure_stage = PtzFailureStage.SERVICE_BOUNDARY.value


class PresetOpticsRejected(PanoramaCaptureError):
    """The preset was rejected before its movement could be dispatched."""


def unknown_motion_settings(automation: dict[str, bool | None]) -> list[str]:
    return [key for key in ("auto_tracking", "automatic_return") if automation.get(key) is not False]


def absolute_return_available(capabilities: dict, pose: dict) -> bool:
    return bool(
        capabilities.get("absolute_supported")
        and pose.get("pan_tilt_space", "") in {"", capabilities.get("defaults", {}).get("absolute")}
        and all(_finite(pose.get(axis)) is not None and -1 <= pose[axis] <= 1 for axis in ("pan", "tilt"))
        and all(not capabilities.get("limits", {}).get(axis) or
                capabilities["limits"][axis]["min"] <= pose[axis] <= capabilities["limits"][axis]["max"]
                for axis in ("pan", "tilt"))
    )


def require_motion_automation(automation: dict[str, bool | None], camera: dict[str, Any]) -> None:
    if any(value is True for value in automation.values()):
        raise PanoramaCaptureError("external_automation_active")
    if (unknown_motion_settings(automation)
            and camera.get("control", {}).get("automation_exclusive_control_confirmed") is not True):
        raise PanoramaCaptureError("motion_automation_unqualified")


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _return_optics_match(saved: Any, observed: dict[str, Any]) -> bool:
    if not isinstance(saved, dict):
        return False
    if ({key: value for key, value in saved.items() if key != "position"}
            != {key: value for key, value in observed.items() if key != "position"}):
        return False
    expected = _finite(saved.get("position"))
    actual = _finite(observed.get("position"))
    if expected is None or actual is None:
        return False
    if observed.get("source") == "Reolink.GetZoomFocus":
        minimum = _finite(observed.get("minimum"))
        maximum = _finite(observed.get("maximum"))
        if (minimum is None or maximum is None or not minimum < maximum
                or not minimum <= expected <= maximum or not minimum <= actual <= maximum):
            return False
        # Native positions have no common unit across heads. Allow 1% of
        # this device's range for repeatability, never a different range or channel.
        return abs(actual - expected) <= (maximum - minimum) * 0.01
    if (observed.get("source") == "ONVIF.GetStatus"
            and observed.get("space") == NORMALIZED_ZOOM_POSITION_SPACE):
        return 0 <= expected <= 1 and 0 <= actual <= 1 and abs(actual - expected) <= 1e-3
    return actual == expected


_MANAGED_RETURN_PRESET_NAME = re.compile(
    r"^(?:Pano [OW] [a-f0-9]{16}|Panorama [a-f0-9]{20})$"
)


def _configuration_signature(camera: dict[str, Any], source: dict[str, Any]) -> str:
    # Asset/crop metadata and labels deliberately do not affect transport identity.
    control = camera.get("control")
    if isinstance(control, dict) and "automation_exclusive_control_confirmed" in control:
        control = {**control, "automation_exclusive_control_confirmed": False}
    value = {
        "camera_enabled": camera.get("enabled"),
        "control": control,
        "onvif": camera.get("onvif"),
        "source_id": source.get("id"),
        "enabled": source.get("enabled"),
        "origin": source.get("origin"),
        "video": source.get("video"),
        "mount_revision": camera.get("metadata", {}).get("panorama_mount_revision"),
    }
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class PanoramaCamera:
    """One job's camera, capture lease and fenced control lease.

    ``resolve_onvif`` is the plugin's existing operation-context resolver. It
    accepts camera_id, camera_source_id, transport_context=None and returns
    (client, ptz_xaddr, profile_token, source_id, bound_context).
    ``capture_service`` is the existing CameraCaptureService instance, and
    ``dependencies`` supplies its normal ConfigStore and service registry.
    No request credential or authenticated URL is returned to the job manifest.
    """

    def __init__(
        self,
        *,
        camera_id: str,
        source_id: str,
        owner_id: str,
        services: Any,
        capture_service: Any,
        dependencies: Any,
        resolve_onvif: Callable[..., Awaitable[Any]],
        borrowed_control: dict[str, Any] | None = None,
    ):
        self.camera_id, self.source_id, self.owner_id = camera_id, source_id, owner_id
        self.services, self.capture_service = services, capture_service
        self.dependencies, self.resolve_onvif = dependencies, resolve_onvif
        self.lease: dict[str, Any] | None = dict(borrowed_control) if borrowed_control is not None else None
        self._borrowed_control = borrowed_control is not None
        self._capture_lease: Any = None
        self._client: Any = None
        self._ptz_xaddr = ""
        self._media_xaddr = ""
        self._profile_token = ""
        self._signature = ""
        self._camera: dict[str, Any] = {}
        self._source: dict[str, Any] = {}
        self._capabilities: dict[str, Any] | None = None
        self._discovered_monotonic: float | None = None
        self._device_information: dict[str, Any] = {}
        self._reolink: ReolinkCgiClient | None = None
        self._renewal: asyncio.Task[Any] | None = None
        self._control_error: str | None = None
        self._last_frame_key: tuple[str, int, int] | None = None
        self._dimensions: tuple[int, int] | None = None
        self._temporary_presets: set[str] = set()
        self._return_destinations: dict[str, dict[str, Any]] = {}
        self._return_creations: dict[str, dict[str, Any]] = {}
        self._reference_destination: dict[str, Any] | None = None
        self._reference_visual_model_sha256: str | None = None
        self._return_may_change_zoom = False
        # Only a single prepared acquisition can supply these guards. They
        # are never copied into camera settings, discovery or another lease.
        self.prepared_motion_guard: Callable[[dict, dict], None] | None = None
        self.before_control_submit: Callable[[bool], None] | None = None
        self.allow_temporary_return = True
        self._automation_read_at = 0.0
        self._automation: dict[str, bool | None] = {"auto_tracking": None, "automatic_return": None}
        self._continuous_preparation: asyncio.Task | None = None
        self.dispatch_guard: Callable[[], None] | None = None

    async def _configuration(self) -> None:
        settings = await self.dependencies.config_store.get_settings()
        configuration = normalize_cameras_settings(
            settings.extensions.get("com.toposync.cameras", {})
        )
        camera = get_camera_device(configuration, camera_id=self.camera_id)
        if camera is None or not camera.get("enabled", True):
            raise PanoramaCaptureError("camera_unavailable")
        source = get_camera_source(
            camera, source_id=self.source_id, kind="video", enabled_only=True
        )
        if source is None or not camera_source_has_ptz(source):
            raise PanoramaCaptureError("source_binding_unverified")
        signature = _configuration_signature(camera, source)
        if self._signature and self._signature != signature:
            raise PanoramaCaptureError("camera_configuration_changed")
        self._signature, self._camera, self._source = signature, camera, source

    def reuse_discovery_from(self, previous: PanoramaCamera) -> bool:
        """Copy recent protocol metadata, never control, capture or observation ownership."""
        if (not isinstance(previous, PanoramaCamera) or self._capabilities is not None
                or (self.camera_id, self.source_id) != (previous.camera_id, previous.source_id)
                or previous._capabilities is None or previous._discovered_monotonic is None
                or not 0 <= time.monotonic() - previous._discovered_monotonic <= 30
                or previous.lease is not None or previous._capture_lease is not None
                or previous._renewal is not None or previous._continuous_preparation is not None
                or previous._control_error):
            return False
        # The signature makes the next configuration read reject changed endpoints or optics.
        for name in ("_client", "_ptz_xaddr", "_media_xaddr", "_profile_token", "_signature",
                     "_reolink", "_discovered_monotonic"):
            setattr(self, name, getattr(previous, name))
        self._device_information = copy.deepcopy(previous._device_information)
        self._capabilities = copy.deepcopy(previous._capabilities)
        return True

    async def discover(self) -> dict[str, Any]:
        """Read capabilities and the exact optical profile; never acquire control."""
        await self._configuration()
        if self._capabilities is not None:
            return self._capabilities
        try:
            client, endpoint, token, source_id, _ = await self.resolve_onvif(
                camera_id=self.camera_id,
                camera_source_id=self.source_id,
                transport_context=None,
            )
            if source_id != self.source_id:
                raise PanoramaCaptureError("source_binding_unverified")
            self._client, self._ptz_xaddr, self._profile_token = client, endpoint, token
            media, _ = await client.get_capabilities()
            self._media_xaddr = str(media or "")
            profiles = await client.get_profiles(self._media_xaddr)
            matches = [profile for profile in profiles if profile.token == token and profile.has_ptz]
            if len(matches) != 1:
                raise PanoramaCaptureError("source_binding_unverified")
            configured_token = self._source.get("origin", {}).get("profile_token")
            if configured_token and configured_token != token:
                raise PanoramaCaptureError("source_binding_unverified")
            profile = matches[0]
            try:
                information = await client.get_device_information()
                self._device_information = {
                    key: str(information.get(key) or "")
                    for key in ("manufacturer", "model", "firmware_version")
                }
            except Exception:
                self._device_information = {}
            manufacturer = self._device_information.get("manufacturer", "").lower()
            if "reolink" in manufacturer:
                self._reolink = ReolinkCgiClient(
                    device_xaddr=client.xaddr,
                    username=client.username,
                    password=client.password,
                    timeout_s=client.timeout_s,
                )
            # The exact optical profile is already verified. These independent
            # read-only requests must all finish before exposing capabilities;
            # no pose or automation reading is reused from another operation.
            reads = [
                asyncio.create_task(client.get_ptz_capabilities(
                    endpoint, profile_token=token,
                    configuration_token=getattr(profile, "ptz_configuration_token", ""),
                )),
                asyncio.create_task(self.position()),
                asyncio.create_task(self._read_motion_automation()),
            ]
            try:
                capabilities, position, automation = await asyncio.gather(*reads)
            finally:
                for read in reads:
                    if not read.done():
                        read.cancel()
                await asyncio.gather(*reads, return_exceptions=True)
            capabilities = dict(capabilities)
            self._automation = automation
            capabilities.update(
                camera_id=self.camera_id,
                source_id=self.source_id,
                source_identity={
                    "camera_id": self.camera_id,
                    "source_id": self.source_id,
                    "profile_token": token,
                    "configuration_token": capabilities.get("configuration_token"),
                    "node_token": capabilities.get("node_token"),
                    "width": profile.width,
                    "height": profile.height,
                    "device": self._device_information,
                    "zoom": position["zoom"],
                    "zoom_state": "reported" if position["zoom"] is not None else "unreported",
                    "mount_revision": self._camera.get("metadata", {}).get("panorama_mount_revision"),
                },
                position=position,
                motion_automation=self._automation,
            )
            # The shared transport currently accepts normalized absolute axes.
            # Do not silently send coordinates in another advertised space.
            for mode in ("absolute", "continuous", "relative", "absolute_zoom"):
                spaces = capabilities.get("spaces", {}).get(mode, [])
                default = capabilities.get("defaults", {}).get(mode)
                capabilities[f"{mode}_supported"] = bool(
                    capabilities.get(mode) is True
                    and sum(bool(space.get("normalized") and space.get("uri") == default) for space in spaces) == 1
                )
            capabilities["absolute_zoom_supported"] = bool(
                capabilities["absolute_zoom_supported"] and capabilities.get("limits", {}).get("zoom")
            )
            timeout_bounds = capabilities.get("continuous_timeout_s")
            minimum_timeout = (
                _finite(timeout_bounds.get("min")) if isinstance(timeout_bounds, dict) else None
            )
            maximum_timeout = (
                _finite(timeout_bounds.get("max")) if isinstance(timeout_bounds, dict) else None
            )
            capabilities["velocity_supported"] = bool(
                capabilities["continuous_supported"]
                and minimum_timeout is not None
                and maximum_timeout is not None
                and maximum_timeout > 0
                and 0 <= minimum_timeout <= min(maximum_timeout, 2.0)
            )
            mode = next(
                (
                    mode
                    for mode, supported in (
                        ("continuous", capabilities["velocity_supported"]),
                        ("relative", capabilities["relative_supported"]),
                        ("absolute", capabilities["absolute_supported"]),
                    )
                    if supported
                ),
                None,
            )
            selected = next((space for space in capabilities.get("spaces", {}).get(mode, [])
                             if space.get("uri") == capabilities.get("defaults", {}).get(mode)), {})
            capabilities["axes"] = {
                axis: bounds.get("min") != bounds.get("max") if bounds else None
                for axis, bounds in (("pan", selected.get("x")), ("tilt", selected.get("y")))
            }
            self._capabilities = capabilities
            self._discovered_monotonic = time.monotonic()
            return capabilities
        except PanoramaCaptureError:
            raise
        except PtzAvailabilityError as error:
            raise PanoramaCaptureError(error.issue_code) from None
        except Exception:
            raise PanoramaCaptureError("camera_discovery_failed") from None

    async def _read_motion_automation(self) -> dict[str, bool | None]:
        if self._reolink is not None:
            try:
                return await self._reolink.get_motion_automation()
            except Exception:
                pass
        return {"auto_tracking": None, "automatic_return": None}

    async def refresh_discovery_metadata(self) -> dict[str, Any]:
        """Rediscover under the existing lease without recycling its capture."""
        await self._guard()
        binding = self._return_binding()
        self._capabilities = None
        self._reolink = None
        try:
            capabilities = await self.discover()
            if self._return_binding() != binding:
                raise PanoramaCaptureError("return_binding_changed")
            await self._guard()
            return capabilities
        except BaseException:
            # Partial or mismatched discovery must never become reusable metadata.
            self._capabilities = None
            raise

    async def refresh_discovery_observations(self) -> dict[str, Any]:
        """Reuse discovered protocol metadata, never an old pose or automation state."""
        await self._configuration()
        if self._capabilities is None:
            return await self.discover()

        reads = [asyncio.create_task(self.position()), asyncio.create_task(self._read_motion_automation())]
        try:
            position, automation = await asyncio.gather(*reads)
        finally:
            for read in reads:
                if not read.done():
                    read.cancel()
            await asyncio.gather(*reads, return_exceptions=True)
        self._automation = automation
        self._capabilities = {
            **self._capabilities, "position": position, "motion_automation": automation,
            "source_identity": {**self._capabilities["source_identity"], "zoom": position["zoom"],
                                "zoom_state": "reported" if position["zoom"] is not None else "unreported"},
        }
        return self._capabilities

    async def acquire_with_capabilities(self) -> dict[str, Any]:
        """Acquire with fresh observations and return those same capabilities."""
        await self.acquire()
        return self._capabilities

    async def acquire(self) -> dict[str, Any]:
        await self.refresh_discovery_observations()
        if self.prepared_motion_guard is None:
            require_motion_automation(self._automation, self._camera)
        else:
            self.prepared_motion_guard(self._capabilities or {}, self._camera)
            self._automation_read_at = time.monotonic()
        if self.lease is not None:
            await self._guard()
            return self.lease
        try:
            lease = await self.services.call(
                "cameras.control.acquire",
                camera_id=self.camera_id,
                camera_source_id=self.source_id,
                owner_kind="manual",
                owner_id=f"panorama:{self.owner_id}",
                ttl_s=15.0,
            )
            if not isinstance(lease, dict) or not lease.get("lease_id") or not lease.get("fence"):
                raise PanoramaCaptureError("control_unavailable")
            self.lease = lease
            self._control_error = None
            self._renewal = asyncio.create_task(self._keep_control(), name=f"panorama-lease:{self.owner_id}")
            return lease
        except PanoramaCaptureError:
            raise
        except Exception:
            raise PanoramaCaptureError("control_unavailable") from None

    async def _keep_control(self) -> None:
        try:
            while self.lease is not None:
                await asyncio.sleep(4.0)
                await self.renew()
        except asyncio.CancelledError:
            return
        except Exception:
            self._control_error = "control_lost"

    async def renew(self) -> None:
        if not self.lease:
            raise PanoramaCaptureError("control_unavailable")
        for attempt in range(3):
            try:
                await self.services.call(
                    "cameras.control.renew",
                    lease_id=self.lease["lease_id"], fence=self.lease["fence"], ttl_s=15.0,
                )
                return
            except Exception:
                # A finite pulse's automatic Stop temporarily blocks renewal.
                # Retry only after independently checking the same lease/fence;
                # an expired or replacement owner is never reacquired here.
                try:
                    snapshot = await self._guard(stopping=True)
                except Exception:
                    break
                if (
                    attempt == 2 or snapshot.get("state") == "fault"
                    or snapshot.get("transport_binding_current") is False
                ):
                    break
                await asyncio.sleep(0.1)
        self._control_error = "control_lost"
        raise PanoramaCaptureError("control_lost") from None

    async def _guard(self, *, stopping: bool = False) -> dict[str, Any]:
        if not self.lease or (self._control_error and not stopping):
            raise PanoramaCaptureError(self._control_error or "control_unavailable")
        if not stopping:
            await self._configuration()
        try:
            snapshot = await self.services.call(
                "cameras.control.snapshot", camera_id=self.camera_id,
                source_id=self.source_id, refresh_physical=False, include_readiness=False,
            )
        except Exception:
            raise PanoramaCaptureError("control_unavailable") from None
        active = snapshot.get("active_lease") or {}
        if any(active.get(key) != self.lease[key] for key in ("lease_id", "fence")):
            self._control_error = "control_lost"
            raise PanoramaCaptureError("control_lost")
        if not stopping and snapshot.get("transport_binding_current") is False:
            raise PanoramaCaptureError("camera_configuration_changed")
        return snapshot

    async def prepare_continuous_move(self) -> bool:
        if self._continuous_preparation is not None:
            return await asyncio.shield(self._continuous_preparation)
        self._continuous_preparation = asyncio.current_task()
        try:
            await self._guard()
            result = await self.services.call("cameras.control.prepare_continuous_move",
                                             lease_id=self.lease["lease_id"], fence=self.lease["fence"])
            await self._guard()
            return isinstance(result, dict) and result.get("prepared") is True
        finally:
            self._continuous_preparation = None

    async def motion_epoch(self) -> int | None:
        """Identify our final controller epoch while the same lease still owns it."""
        snapshot = await self._guard(stopping=True)
        epoch = snapshot.get("motion_epoch")
        return epoch if type(epoch) is int else None

    async def stop_receipt_is_current(self, receipt: dict[str, Any]) -> bool:
        """Validate ownership/configuration, not physical stillness."""
        if (not isinstance(receipt, dict) or not self.lease
                or receipt.get("accepted") is not True
                or receipt.get("stale_after_execution") is not False
                or receipt.get("command_kind") != "stop"
                or not receipt.get("command_id")
                or type(receipt.get("motion_epoch")) is not int
                or any(receipt.get(key) != self.lease[key] for key in ("lease_id", "fence"))):
            return False
        snapshot = await self._guard()
        command = snapshot.get("last_command") or {}
        return bool(snapshot.get("state") in CONTROL_REST_STATES
                    and snapshot.get("transport_binding_current") is True
                    and type(snapshot.get("motion_epoch")) is int
                    and snapshot.get("motion_epoch") == receipt["motion_epoch"]
                    and command.get("command_id") == receipt["command_id"]
                    and command.get("kind") == "stop")

    async def position(self) -> dict[str, Any]:
        if self._client is None:
            await self.discover()
        if self.lease is not None:
            await self._guard()
        try:
            # Discovery can begin after a poll timed out but before its socket
            # closed. Wait only before acquisition, never during movement or Stop.
            if self.lease is None:
                pending = pending_status_completion(self._ptz_xaddr)
                if pending is not None:
                    await asyncio.wait_for(pending, timeout=self._client.timeout_s)
            status_started = time.monotonic()
            status = await self._client.get_ptz_status(
                self._ptz_xaddr, profile_token=self._profile_token
            )
            error = str(status.error or "").strip()
            maker = self._device_information.get("manufacturer", "").lower()
            model = self._device_information.get("model", "").upper()
            # Verified Tapo C530WS responses use the literal zero as no error.
            if (
                error == "0" and model in {"C530WS", "TAPO C530WS"}
                and ("tp-link" in maker or "tapo" in maker)
            ):
                error = ""
            result = {
                "pan": _finite(status.pan), "tilt": _finite(status.tilt),
                "zoom": _finite(status.zoom), "native_pan": None, "native_tilt": None,
                "pan_tilt_space": str(getattr(status, "pan_tilt_space", "") or ""),
                "zoom_space": str(getattr(status, "zoom_space", "") or ""),
                "move_status": str(status.move_status or "UNKNOWN").upper(),
                "error": error, "observed_monotonic": time.monotonic(),
            }
            result["position_provenance"] = {
                "pan_tilt": {"source": "ONVIF.GetStatus", "space": result["pan_tilt_space"] or None,
                             "started_monotonic": status_started,
                             "observed_monotonic": result["observed_monotonic"]},
                "zoom": {"source": "ONVIF.GetStatus", "space": result["zoom_space"] or None},
                "native": None,
            }
            if self._reolink is not None:
                try:
                    native_started = time.monotonic()
                    native = await self._reolink.get_current_position()
                    result.update(native_pan=native.pan, native_tilt=native.tilt)
                    result["position_provenance"]["native"] = {
                        "source": "Reolink.GetPtzCurPos", "pan_field": "Ppos", "tilt_field": "Tpos",
                        "units": "device_native", "degrees_conversion_verified": False,
                        "started_monotonic": native_started,
                        "observed_monotonic": time.monotonic(),
                    }
                except Exception:
                    result["native_position_unavailable"] = True
            return result
        except Exception:
            raise PanoramaCaptureError("position_unavailable") from None

    async def refresh_motion_automation(self) -> None:
        """Read slow device state before reserving a pulse, recheck it at dispatch."""
        if (self.prepared_motion_guard is not None and self._reolink is not None
                and time.monotonic() - self._automation_read_at >= 5):
            self._automation = await self._read_motion_automation()
            self._automation_read_at = time.monotonic()
            await self._guard()

    async def _submit(self, command: dict[str, Any], *, dispatch_guard: Callable[[], None] | None = None) -> dict[str, Any]:
        stopping = command.get("kind") == "stop"
        guard = dispatch_guard if dispatch_guard is not None else self.dispatch_guard
        await self._guard(stopping=stopping)
        if not stopping:
            if self.prepared_motion_guard is not None:
                # Never delay Stop. A failed refresh must not silently turn a
                # previously readable setting into permission to move.
                await self.refresh_motion_automation()
                self.prepared_motion_guard(
                    {**(self._capabilities or {}), "motion_automation": self._automation}, self._camera,
                )
            await self.renew()
        if self.before_control_submit is not None:
            self.before_control_submit(stopping)
        lease = dict(self.lease or {})
        command_id = f"panorama_{uuid.uuid4().hex}"
        try:
            receipt = await self.services.call(
                "cameras.control.submit", lease_id=lease["lease_id"], fence=lease["fence"],
                command_id=command_id, command=command,
                operation=self.owner_id,
                **({"dispatch_guard": guard} if not stopping and guard is not None else {}),
            )
        except PanoramaCaptureError:
            raise
        except PtzControlError as error:
            raise PanoramaCaptureError(
                "movement_unconfirmed",
                ptz_failure_code=error.failure_code,
                ptz_failure_stage=error.failure_stage,
            ) from None
        except Exception:
            raise PanoramaCaptureError(
                "movement_unconfirmed",
                ptz_failure_code=PtzFailureCode.UNKNOWN,
                ptz_failure_stage=PtzFailureStage.SERVICE_BOUNDARY,
            ) from None
        if not isinstance(receipt, dict) or not (
            receipt.get("accepted") is True and receipt.get("stale_after_execution") is False
            and receipt.get("lease_id") == lease["lease_id"]
            and receipt.get("fence") == lease["fence"] and receipt.get("command_id") == command_id
        ):
            raise PanoramaCaptureError(
                "movement_unconfirmed",
                ptz_failure_code=PtzFailureCode.UNKNOWN,
                ptz_failure_stage=PtzFailureStage.RECEIPT_VALIDATION,
            )
        return receipt

    async def move_absolute(
        self, *, pan: float, tilt: float, zoom: float | None = None
    ) -> dict[str, Any]:
        if not self._capabilities or not self._capabilities.get("absolute_supported"):
            raise PanoramaCaptureError("absolute_position_unavailable")
        for value, name in ((pan, "pan"), (tilt, "tilt")):
            limit = self._capabilities.get("limits", {}).get(name)
            if _finite(value) is None or not -1 <= value <= 1:
                raise PanoramaCaptureError("outside_camera_limits")
            if limit and not limit["min"] <= value <= limit["max"]:
                raise PanoramaCaptureError("outside_camera_limits")
        command = {"kind": "absolute_move", "pan": pan, "tilt": tilt}
        if zoom is not None:
            if not self._capabilities.get("absolute_zoom_supported"):
                raise PanoramaCaptureError("return_optical_state_mismatch")
            limit = self._capabilities.get("limits", {}).get("zoom")
            if _finite(zoom) is None or not 0 <= zoom <= 1:
                raise PanoramaCaptureError("outside_camera_limits")
            if not limit or not limit["min"] <= zoom <= limit["max"]:
                raise PanoramaCaptureError("outside_camera_limits")
            command["zoom"] = zoom
            self._return_may_change_zoom = True
        return await self._submit(command)

    async def move_velocity(
        self, *, pan: float = 0.0, tilt: float = 0.0, timeout_s: float = 0.5,
        dispatch_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        if not self._capabilities or not self._capabilities.get("velocity_supported"):
            raise PanoramaCaptureError("normalized_motion_unavailable")
        if any(_finite(value) is None or abs(value) > 1 for value in (pan, tilt)):
            raise PanoramaCaptureError("invalid_velocity")
        if _finite(timeout_s) is None or not 0.05 <= timeout_s <= 2.0:
            raise PanoramaCaptureError("invalid_movement_duration")
        if self._continuous_preparation is not None:
            # Join only before a continuous command. Preset travel and Stop do
            # not wait for optional metadata preparation. Submit still performs
            # its ordinary ownership, configuration and device-timeout checks.
            await asyncio.shield(asyncio.gather(self._continuous_preparation, return_exceptions=True))
        pan, tilt = self._motion_coordinates("continuous", pan, tilt)
        return await self._submit(
            {"kind": "continuous_move", "pan": pan, "tilt": tilt, "zoom": 0.0,
             "timeout_s": timeout_s, "allow_relative_fallback": False},
            **({"dispatch_guard": dispatch_guard} if dispatch_guard is not None else {}),
        )

    async def move_relative(self, *, pan: float = 0.0, tilt: float = 0.0) -> dict:
        if not self._capabilities or not self._capabilities.get("relative_supported"):
            raise PanoramaCaptureError("normalized_motion_unavailable")
        if any(_finite(value) is None or abs(value) > 1 for value in (pan, tilt)):
            raise PanoramaCaptureError("invalid_relative_movement")
        pan, tilt = self._motion_coordinates("relative", pan, tilt)
        return await self._submit({"kind": "relative_move", "pan": pan, "tilt": tilt, "zoom": 0.0})

    def _motion_coordinates(self, mode: str, pan: float, tilt: float) -> tuple[float, float]:
        capabilities = self._capabilities or {}
        selected = next((space for space in capabilities.get("spaces", {}).get(mode, [])
                         if space.get("uri") == capabilities.get("defaults", {}).get(mode)), {})
        values = []
        for axis, requested in (("x", pan), ("y", tilt)):
            bounds = selected.get(axis)
            value = max(bounds["min"], min(bounds["max"], requested)) if bounds else requested
            if (requested == 0 and value != 0) or (requested != 0 and value * requested <= 0):
                raise PanoramaCaptureError("axis_movement_unavailable")
            values.append(value)
        return values[0], values[1]

    async def stop(self) -> dict[str, Any]:
        # The controller's finite-pulse watchdog may already be stopping the
        # same head. Its transient state must not turn a redundant Stop into
        # a permanent failure. Every retry still verifies lease and fence.
        include_zoom = self._return_may_change_zoom
        for attempt in range(3):
            try:
                result = await self._submit(
                    {"kind": "stop", "pan_tilt": True, "zoom": include_zoom}
                )
                self._return_may_change_zoom = False
                try:
                    snapshot = await self._guard(stopping=True)
                    automatic_stop = snapshot.get("last_automatic_stop")
                    if isinstance(automatic_stop, dict) and automatic_stop.get("fence") == (self.lease or {}).get("fence"):
                        result["automatic_stop"] = dict(automatic_stop)
                except Exception:
                    result["automatic_stop_observation_unavailable"] = True
                return result
            except PanoramaCaptureError as error:
                if error.code != "movement_unconfirmed" or attempt == 2:
                    raise
                # A retry may be recovering a transient controller fault. Only
                # a Stop covering every PTZ axis may clear that state.
                include_zoom = True
                await asyncio.sleep(0.1)
        raise PanoramaCaptureError("movement_unconfirmed")

    async def _open_frames(self) -> None:
        await self.discover()
        if self._capture_lease is not None:
            await self.capture_service.release(self._capture_lease.lease_id)
            self._capture_lease = None
        # Keep snapshot consumers from replacing the decoder during a physical observation.
        source_fps = navigation_capture_fps(self._source.get("video", {}).get("fps"))
        request = CameraCaptureRequest(
            owner_id=f"panorama:{self.owner_id}", camera_id=self.camera_id,
            source_id=self.source_id, fps=source_fps,
        )
        try:
            self._capture_lease = await self.capture_service.open(request, self.dependencies)
        except Exception:
            raise PanoramaCaptureError("video_unavailable") from None
        self._last_frame_key = None

    def peek_frame(self, *, after: tuple[str, int, int] | None = None) -> dict[str, Any] | None:
        """Read an already-open decoder without waiting or consuming another reader's frame.

        This does not open capture or authorize movement; dispatch keeps its current guards.
        """
        if self._control_error:
            raise PanoramaCaptureError(self._control_error)
        if self._capture_lease is None:
            return None
        sample = self._capture_lease.grabber.get_latest_sample()
        key = (sample.capture_instance, sample.generation, sample.sequence)
        if sample.frame is not None and sample.sequence > 0 and key != after:
            image = np.asarray(sample.frame)
            if image.ndim != 3 or image.shape[2] != 3 or image.dtype != np.uint8:
                raise PanoramaCaptureError("invalid_frame")
            height, width = image.shape[:2]
            identity = (self._capabilities or {}).get("source_identity", {})
            expected = (identity.get("width"), identity.get("height"))
            if all(expected) and expected != (width, height):
                raise PanoramaCaptureError("source_geometry_changed")
            if self._dimensions and self._dimensions != (width, height):
                raise PanoramaCaptureError("source_geometry_changed")
            self._dimensions = (width, height)
            return {
                "image": image.copy(),
                "media_time": _finite(getattr(sample, "media_time", None)),
                "received_monotonic": sample.source_received_monotonic,
                "published_at": sample.published_at,
                "capture_instance": sample.capture_instance,
                "sequence": sample.sequence, "generation": sample.generation,
                "physical_timestamp_verified": bool(sample.physical_capture_verified),
                "captured_monotonic": sample.captured_monotonic or None,
                "width": width, "height": height,
                "transport": "configured",
                "capture_evidence": sample.evidence(),
            }
        return None

    async def frame(self, *, timeout_s: float = 3.0) -> dict[str, Any]:
        """Return a distinct atomic decoded sample, without fabricating PTS."""
        if _finite(timeout_s) is None or not 0 < timeout_s <= 30:
            raise PanoramaCaptureError("invalid_frame_timeout")
        await self._configuration()
        if self._control_error:
            raise PanoramaCaptureError(self._control_error)
        if self._capture_lease is None:
            # A relay is an intentional video route, not permission to open
            # another upstream camera session when that route is unavailable.
            await self._open_frames()
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._control_error:
                raise PanoramaCaptureError(self._control_error)
            frame = self.peek_frame(after=self._last_frame_key)
            if frame is not None:
                self._last_frame_key = (frame["capture_instance"], frame["generation"], frame["sequence"])
                return frame
            await asyncio.sleep(0.025)
        raise PanoramaCaptureError("fresh_frame_unavailable")

    def _return_binding(self) -> dict[str, Any]:
        capabilities = self._capabilities or {}
        identity = capabilities.get("source_identity", {})
        return {
            "configuration_signature": self._signature,
            "camera_id": self.camera_id, "source_id": self.source_id,
            "profile_token": self._profile_token,
            "configuration_token": capabilities.get("configuration_token"),
            "node_token": capabilities.get("node_token"),
            "width": identity.get("width"), "height": identity.get("height"),
            "mount_revision": identity.get("mount_revision"),
        }

    async def _verify_return_binding(self, saved: dict[str, Any]) -> None:
        await self._configuration()
        binding = saved.get("binding")
        if not binding and "role" not in saved:
            return
        if not isinstance(binding, dict):
            raise PanoramaCaptureError("return_binding_unverified")
        if binding != self._return_binding():
            raise PanoramaCaptureError("return_binding_changed")

    @staticmethod
    def _return_error(error: Exception, default: str) -> PanoramaCaptureError:
        # Service errors can contain authenticated URLs. Expose only known codes.
        if isinstance(error, PanoramaCaptureError):
            return error
        if isinstance(error, PtzAvailabilityError):
            return PanoramaCaptureError(error.issue_code)
        status = getattr(error, "status_code", None)
        detail = str(getattr(error, "detail", error)).lower()
        if status in {401, 403} or any(value in detail for value in ("notauthorized", "not authorized", "unauthorized", "failedauthentication")):
            return PanoramaCaptureError("return_authorization_failed")
        if any(value in detail for value in (
            "toomanypresets", "presetfull", "preset limit",
        )):
            return PanoramaCaptureError("return_capacity_unavailable")
        if status in {405, 501} or any(value in detail for value in (
            "actionnotsupported", "not supported", "notsupported", "not implemented",
            "no presets", "nopresets",
        )):
            return PanoramaCaptureError("return_unavailable")
        return PanoramaCaptureError(default)

    async def _preset_inventory(self) -> list[dict[str, Any]]:
        try:
            inventory = await self.services.call(
                "cameras.ptz.list_presets", camera_id=self.camera_id,
                camera_source_id=self.source_id,
            )
        except Exception as error:
            raise self._return_error(error, "preset_inventory_unavailable") from None
        if not isinstance(inventory, list) or any(
            not isinstance(item, dict) or not str(item.get("token") or "") for item in inventory
        ):
            raise PanoramaCaptureError("preset_inventory_unavailable")
        tokens = [str(item["token"]) for item in inventory]
        if len(tokens) != len(set(tokens)):
            raise PanoramaCaptureError("return_preset_ambiguous")
        return inventory

    async def remove_managed_returns(self) -> int:
        """Remove stale return presets from Toposync's reserved namespace only."""
        try:
            inventory = await self._preset_inventory()
        except PanoramaCaptureError as error:
            if error.code == "return_unavailable":
                return 0
            raise
        managed = [
            (str(item["token"]), str(item.get("name") or ""))
            for item in inventory
            if _MANAGED_RETURN_PRESET_NAME.fullmatch(str(item.get("name") or ""))
        ]
        for token, name in managed:
            try:
                await self.services.call(
                    "cameras.ptz.remove_preset",
                    camera_id=self.camera_id,
                    camera_source_id=self.source_id,
                    preset_token=token,
                    expected_preset_name=name,
                )
            except Exception as error:
                failure = self._return_error(error, "return_cleanup_unconfirmed")
                remaining = await self._preset_inventory()
                if any(str(item["token"]) == token for item in remaining):
                    raise failure
        remaining = await self._preset_inventory()
        if any(
            _MANAGED_RETURN_PRESET_NAME.fullmatch(str(item.get("name") or ""))
            for item in remaining
        ):
            raise PanoramaCaptureError("return_cleanup_unconfirmed")
        return len(managed)

    async def save_return(
        self, role: str = "original", *,
        before_create: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        preserve_zoom: bool = False,
        destination_kind: Literal["auto", "preset", "absolute"] = "auto",
        visual_model_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Save one immutable destination per role; never retry an uncertain creation."""
        if role not in {"original", "work", "reference"}:
            raise PanoramaCaptureError("return_role_invalid")
        if destination_kind not in {"auto", "preset", "absolute"}:
            raise PanoramaCaptureError("return_destination_kind_invalid")
        if visual_model_sha256 is not None and role != "reference":
            raise PanoramaCaptureError("return_optical_policy_unverified")
        if role == "reference" and (not preserve_zoom or before_create is None):
            # Durable reference preparation must persist ownership before any
            # device mutation and must never restore an optical zoom setting.
            raise PanoramaCaptureError("reference_preparation_unqualified")
        await self._guard()
        if role in self._return_destinations:
            saved = self._return_destinations[role]
            if destination_kind != "auto" and saved.get("kind") != destination_kind:
                raise PanoramaCaptureError("return_destination_kind_changed")
            if preserve_zoom != saved.get("preserve_zoom", False):
                raise PanoramaCaptureError("return_optical_policy_changed")
            if saved.get("optical_validation", {}).get("model_sha256") not in {None, visual_model_sha256}:
                raise PanoramaCaptureError("return_optical_policy_changed")
            await self._verify_return_binding(saved)
            if saved["kind"] == "preset":
                await self._verify_return_preset(saved)
            return dict(saved)
        if role in self._return_creations and destination_kind == "absolute":
            raise PanoramaCaptureError("return_destination_kind_changed")
        binding = self._return_binding()
        if role not in self._return_creations:
            try:
                pose = await self.position()
            except PanoramaCaptureError as error:
                if error.code != "position_unavailable":
                    raise
                pose = {"pan": None, "tilt": None, "zoom": None}
            if destination_kind != "preset" and absolute_return_available(self._capabilities or {}, pose):
                saved = {
                    "kind": "absolute", "role": role, "binding": binding,
                    "pan": pose["pan"], "tilt": pose["tilt"], "zoom": pose["zoom"],
                    "space": self._capabilities.get("defaults", {}).get("absolute"),
                    "zoom_space": pose.get("zoom_space") or self._capabilities.get("defaults", {}).get("absolute_zoom"),
                }
                if preserve_zoom:
                    # Absolute pan/tilt can omit Z entirely, including cameras
                    # with no zoom axis or no zoom telemetry.
                    saved["preserve_zoom"] = True
                if role == "reference":
                    saved["owner_id"] = self.owner_id
                    if visual_model_sha256 is not None:
                        saved.update(await self._reference_optical_fields(visual_model_sha256))
                self._return_destinations[role] = saved
                return dict(saved)
            if destination_kind == "absolute" or not self.allow_temporary_return:
                raise PanoramaCaptureError("return_absolute_unavailable")
            optical_fields = (await self._reference_optical_fields(visual_model_sha256)
                              if preserve_zoom else {})
            inventory = await self._preset_inventory()
            name = self._return_name(role)
            if any(item.get("name") == name for item in inventory):
                raise PanoramaCaptureError("return_owner_mismatch")
            maximum = (self._capabilities or {}).get("presets", {}).get("maximum_count")
            reserve_original = int(role == "work" and "original" not in self._return_destinations)
            if isinstance(maximum, int) and not isinstance(maximum, bool) and len(inventory) + reserve_original >= maximum:
                raise PanoramaCaptureError("return_capacity_unavailable")
            if len(self._temporary_presets) >= 2:
                raise PanoramaCaptureError("return_capacity_unavailable")
            pending = {
                "kind": "pending_preset", "role": role, "binding": binding,
                "preset_name": name, "owner_id": self.owner_id,
                "baseline_tokens": [str(item["token"]) for item in inventory],
                "zoom": pose["zoom"],
                # A later session may recreate a preset already removed by this job.
                "idempotency_key": f"panorama-return:{self.owner_id}:{role}:{uuid.uuid4().hex}",
            }
            if optical_fields:
                pending.update(optical_fields)
                pending["preserve_zoom"] = True
            self._return_creations[role] = pending
            if before_create is not None:
                await before_create(dict(pending))
            await self._guard()
            try:
                result = await self.services.call(
                    "cameras.ptz.set_preset", camera_id=self.camera_id,
                    camera_source_id=self.source_id, preset_name=name,
                    idempotency_key=pending["idempotency_key"],
                )
                token = str(result.get("token") or "") if isinstance(result, dict) else ""
                if token in pending["baseline_tokens"]:
                    raise PanoramaCaptureError("return_preset_changed")
                pending["resolved_token"] = token
            except Exception as error:
                pending["error_code"] = self._return_error(error, "return_creation_unconfirmed").code
        pending = self._return_creations[role]
        if preserve_zoom != pending.get("preserve_zoom", False):
            raise PanoramaCaptureError("return_optical_policy_changed")
        if pending.get("optical_validation", {}).get("model_sha256") not in {None, visual_model_sha256}:
            raise PanoramaCaptureError("return_optical_policy_changed")
        await self._verify_return_binding(pending)
        if pending.get("error_code") in {"return_preset_changed", "return_authorization_failed"}:
            raise PanoramaCaptureError(pending["error_code"])
        inventory = await self._preset_inventory()
        candidates = [item for item in inventory if item.get("name") == pending["preset_name"]]
        if len(candidates) > 1:
            raise PanoramaCaptureError("return_preset_ambiguous")
        if not candidates:
            raise PanoramaCaptureError(pending.get("error_code", "return_creation_unconfirmed"))
        token = str(candidates[0]["token"])
        if token in pending["baseline_tokens"] or token in self._temporary_presets:
            raise PanoramaCaptureError("return_preset_changed")
        if pending.get("resolved_token") and token != pending["resolved_token"]:
            raise PanoramaCaptureError("return_preset_changed")
        saved = {key: pending[key] for key in ("role", "binding", "preset_name", "owner_id", "zoom")}
        for optical_key in ("optical_state", "optical_validation"):
            if optical_key in pending:
                saved[optical_key] = copy.deepcopy(pending[optical_key])
        if pending.get("preserve_zoom") is True:
            saved["preserve_zoom"] = True
        saved.update(kind="preset", preset_token=token)
        pending["resolved_token"] = token
        await self._guard()
        # No await may split ownership removal from delivery to the caller.
        self._temporary_presets.add(token)
        self._return_destinations[role] = saved
        del self._return_creations[role]
        return dict(saved)

    def pending_return_destinations(self) -> list[dict[str, Any]]:
        """Persist these ownership intents if a creation cannot be reconciled."""
        return [dict(value) for value in self._return_creations.values()]

    async def _reference_optical_fields(self, visual_model_sha256: str | None) -> dict[str, Any]:
        if visual_model_sha256 is None:
            return {"optical_state": await self._return_optical_state()}
        if not isinstance(visual_model_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", visual_model_sha256):
            raise PanoramaCaptureError("return_optical_policy_unverified")
        try:
            pose = await self.position()
        except PanoramaCaptureError as error:
            if error.code != "position_unavailable":
                raise
            pose = {}
        space = pose.get("zoom_space") or (self._capabilities or {}).get("defaults", {}).get("absolute_zoom")
        if self._reolink is not None or space:
            # A failed expected telemetry read must not silently become visual proof.
            return {"optical_state": await self._return_optical_state()}
        self._reference_visual_model_sha256 = visual_model_sha256
        return {"optical_validation": {"mode": "visual_model", "model_sha256": visual_model_sha256}}

    def _verify_visual_reference_policy(self, saved: dict[str, Any]) -> None:
        policy = saved.get("optical_validation")
        if (saved.get("role") != "reference" or saved.get("preserve_zoom") is not True
                or not isinstance(policy, dict) or set(policy) != {"mode", "model_sha256"}
                or policy["mode"] != "visual_model" or "optical_state" in saved
                or not isinstance(policy["model_sha256"], str)
                or not re.fullmatch(r"[a-f0-9]{64}", policy["model_sha256"])
                or policy["model_sha256"] != self._reference_visual_model_sha256):
            raise PanoramaCaptureError("return_optical_policy_unverified")

    async def external_preset_reference(
        self, preset_token: str, expected_name: str, *, visual_model_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Associate an existing preset for observation without acquiring cleanup ownership."""
        await self._guard()
        inventory = await self._preset_inventory()
        matches = [item for item in inventory if item["token"] == preset_token]
        if len(matches) != 1 or matches[0].get("name") != expected_name:
            raise PanoramaCaptureError("return_preset_changed")
        resource = matches[0]
        saved = {
            "kind": "preset", "role": "reference", "ownership": "external",
            "binding": self._return_binding(), "preset_token": preset_token,
            "preset_name": expected_name, "zoom": resource.get("zoom"), "preserve_zoom": True,
            "preset_position": {key: resource[key] for key in
                                ("pan", "tilt", "zoom", "pan_tilt_space", "zoom_space")
                                if resource.get(key) is not None},
            **await self._reference_optical_fields(visual_model_sha256),
        }
        await self.bind_reference_destination(saved, visual_model_sha256=visual_model_sha256)
        return copy.deepcopy(saved)

    async def _return_optical_state(self) -> dict[str, Any]:
        """Read comparable native coordinates; do not infer magnification."""
        if self._reolink is not None:
            try:
                native = await self._reolink.get_native_zoom_position()
            except Exception:
                raise PanoramaCaptureError("return_optical_state_unavailable") from None
            return {"source": "Reolink.GetZoomFocus", "position": native.position,
                    "minimum": native.minimum, "maximum": native.maximum, "channel": native.channel}
        pose = await self.position()
        space = pose.get("zoom_space") or (self._capabilities or {}).get("defaults", {}).get("absolute_zoom")
        zoom = _finite(pose.get("zoom"))
        if zoom is None or not space:
            raise PanoramaCaptureError("return_optical_state_unavailable")
        return {"source": "ONVIF.GetStatus", "space": space, "position": zoom}

    async def navigation_optical_state(self) -> dict[str, Any]:
        """Sample once for ranking. Dispatch must still verify the chosen destination."""
        await self._guard()
        return await self._return_optical_state()

    async def verify_return_optical_state(self, saved: dict[str, Any]) -> None:
        """Also call after observed arrival; a preset receipt cannot prove zoom."""
        if "optical_validation" in saved:
            raise PanoramaCaptureError("return_visual_optics_required")
        if saved.get("preserve_zoom") is True and saved.get("kind") == "preset" and "optical_state" not in saved:
            raise PanoramaCaptureError("return_optical_state_unavailable")
        if "optical_state" not in saved:
            return
        await self._guard()
        await self._verify_return_binding(saved)
        if not _return_optics_match(saved["optical_state"], await self._return_optical_state()):
            raise PanoramaCaptureError("return_optical_state_mismatch")

    async def return_to(self, saved: dict[str, Any]) -> dict[str, Any]:
        await self._verify_return_binding(saved)
        if saved.get("role", "original") not in {"original", "work", "reference"}:
            raise PanoramaCaptureError("return_role_invalid")
        visual_optics = "optical_validation" in saved
        if visual_optics:
            self._verify_visual_reference_policy(saved)
        if saved.get("role") == "reference":
            if saved.get("preserve_zoom") is not True:
                raise PanoramaCaptureError("reference_preparation_unqualified")
            if saved.get("kind") == "absolute":
                if saved.get("owner_id") != self.owner_id and saved != self._reference_destination:
                    raise PanoramaCaptureError("return_owner_mismatch")
                await self._guard()
        if saved.get("kind") == "preset":
            await self._check_preset_recall(saved)
        elif not visual_optics:
            await self.verify_return_optical_state(saved)
        if saved.get("kind") == "absolute":
            if "space" in saved and saved["space"] != (self._capabilities or {}).get("defaults", {}).get("absolute"):
                raise PanoramaCaptureError("return_binding_changed")
            zoom = _finite(saved.get("zoom"))
            commanded_zoom = None
            if zoom is not None and saved.get("preserve_zoom") is not True:
                position = await self.position()
                zoom_space = (self._capabilities or {}).get("defaults", {}).get("absolute_zoom")
                saved_space = saved.get("zoom_space") or zoom_space
                current_space = position.get("zoom_space") or zoom_space
                unchanged = (
                    saved_space == current_space and position.get("zoom") is not None
                    and abs(position["zoom"] - zoom) <= 1e-3
                )
                if not unchanged:
                    if (
                        not (self._capabilities or {}).get("absolute_zoom_supported")
                        or saved_space != zoom_space or current_space != zoom_space
                    ):
                        raise PanoramaCaptureError("return_optical_state_mismatch")
                    commanded_zoom = zoom
            return await self.move_absolute(pan=saved["pan"], tilt=saved["tilt"], zoom=commanded_zoom)
        if saved.get("kind") == "preset":
            self._return_may_change_zoom = True
            return await self._submit({"kind": "goto_preset", "preset_token": saved["preset_token"]})
        raise PanoramaCaptureError("return_unavailable")

    def _return_name(self, role: str = "original") -> str:
        # Role comes first so device truncation cannot turn work into original.
        marker = {"original": "O", "work": "W", "reference": "R"}.get(role)
        if marker is None:
            raise PanoramaCaptureError("return_role_invalid")
        digest = hashlib.sha256(self.owner_id.encode()).hexdigest()[:16]
        return f"Pano {marker} {digest}"

    def _verify_return_owner(self, saved: dict[str, Any]) -> None:
        if saved.get("role") == "reference" and saved == self._reference_destination:
            return
        role = saved.get("role", "original")
        names = {self._return_name(role)}
        if role == "original":
            names.add(f"Panorama {self.owner_id[:20]}")
        if role not in {"original", "work", "reference"} or saved.get("owner_id") != self.owner_id or saved.get("preset_name") not in names:
            raise PanoramaCaptureError("return_owner_mismatch")

    async def bind_reference_destination(
        self, saved: dict[str, Any], *, visual_model_sha256: str | None = None,
    ) -> None:
        """Bind a server-loaded reference without transferring its cleanup ownership.

        The caller validates the persisted panorama/model association. Device
        identity, optical state and inventory remain checked on every recall.
        """
        owner = saved.get("owner_id")
        external = saved.get("ownership") == "external"
        if (external and (not isinstance(saved.get("preset_token"), str) or not saved["preset_token"]
                          or not isinstance(saved.get("preset_name"), str)
                          or not isinstance(saved.get("preset_position"), dict))):
            raise PanoramaCaptureError("return_preset_unverified")
        if (saved.get("role") != "reference" or saved.get("preserve_zoom") is not True
                or (external and (owner is not None or saved.get("kind") != "preset"))
                or (not external and (not isinstance(owner, str) or not owner.startswith("native-")
                    or len(owner) != 39 or any(character not in "0123456789abcdef" for character in owner[7:])))):
            raise PanoramaCaptureError("return_owner_mismatch")
        if saved.get("kind") == "preset" and not external:
            expected = f"Pano R {hashlib.sha256(owner.encode()).hexdigest()[:16]}"
            if saved.get("preset_name") != expected:
                raise PanoramaCaptureError("return_owner_mismatch")
        elif saved.get("kind") not in {"absolute", "preset"}:
            raise PanoramaCaptureError("return_unavailable")
        await self._verify_return_binding(saved)
        if "optical_validation" in saved:
            previous = self._reference_visual_model_sha256
            self._reference_visual_model_sha256 = visual_model_sha256
            try:
                self._verify_visual_reference_policy(saved)
            except Exception:
                self._reference_visual_model_sha256 = previous
                raise
        # JSON records contain only values; keep caller mutations from changing
        # the exact destination authorized for this adapter's lifetime.
        self._reference_destination = copy.deepcopy(saved)

    async def verify_bound_preset(self, saved: dict[str, Any]) -> None:
        """Check a prepared return against the device before leaving the guard view."""
        if saved.get("kind") != "preset" or saved != self._reference_destination:
            raise PanoramaCaptureError("return_owner_mismatch")
        await self._guard()
        await self._check_preset_recall(saved)

    async def _check_preset_recall(self, saved: dict[str, Any]) -> None:
        # Independent reads, both required before dispatch. Drain failed or
        # cancelled checks before the caller can release camera ownership.
        checks = [asyncio.create_task(self._verify_return_preset(saved))]
        if "optical_validation" not in saved:
            checks.append(asyncio.create_task(self.verify_return_optical_state(saved)))
        try:
            await asyncio.gather(*checks)
        except PanoramaCaptureError as error:
            if error.code in {"return_optical_state_mismatch", "return_optical_state_unavailable"}:
                raise PresetOpticsRejected(error.code) from None
            raise
        finally:
            for check in checks:
                if not check.done():
                    check.cancel()
            await asyncio.gather(*checks, return_exceptions=True)

    async def _verify_return_preset(self, saved: dict[str, Any], *, allow_absent: bool = False) -> bool:
        self._verify_return_owner(saved)
        await self._verify_return_binding(saved)
        inventory = await self._preset_inventory()
        matches = [item for item in inventory if item.get("token") == saved.get("preset_token")]
        if not matches and allow_absent:
            return False
        if len(matches) != 1 or matches[0].get("name") != saved["preset_name"]:
            raise PanoramaCaptureError("return_preset_changed")
        if any(matches[0].get(key) != value for key, value in saved.get("preset_position", {}).items()):
            raise PanoramaCaptureError("return_preset_changed")
        if saved.get("ownership") != "external" and sum(item.get("name") == saved["preset_name"] for item in inventory) != 1:
            raise PanoramaCaptureError("return_preset_ambiguous")
        return True

    def _forget_return_preset(self, saved: dict[str, Any]) -> None:
        token = saved.get("preset_token") or saved.get("resolved_token")
        self._temporary_presets.discard(token)
        role = saved.get("role", "original")
        pending = self._return_creations.get(role)
        if pending and all(pending.get(key) == saved.get(key) for key in ("owner_id", "preset_name", "binding")):
            if not pending.get("resolved_token") or pending["resolved_token"] == token:
                del self._return_creations[role]

    async def remove_return(self, saved: dict[str, Any]) -> None:
        if saved.get("ownership") == "external":
            raise PanoramaCaptureError("return_owner_mismatch")
        if saved.get("kind") == "pending_preset":
            self._verify_return_owner(saved)
            if "role" not in saved:
                raise PanoramaCaptureError("return_binding_unverified")
            await self._verify_return_binding(saved)
            inventory = await self._preset_inventory()
            candidates = [item for item in inventory if item.get("name") == saved.get("preset_name")]
            resolved = str(saved.get("resolved_token") or "")
            absent = resolved and not any(item["token"] == resolved for item in inventory)
            if not candidates and (not resolved or absent):
                self._forget_return_preset(saved)
                return
            elif (
                len(candidates) != 1
                or candidates[0]["token"] in saved.get("baseline_tokens", [])
                or (resolved and candidates[0]["token"] != resolved)
            ):
                raise PanoramaCaptureError("return_cleanup_unconfirmed")
            else:
                saved = {**saved, "kind": "preset", "preset_token": candidates[0]["token"]}
        token = str(saved.get("preset_token") or "")
        if saved.get("kind") != "preset" or not token:
            return
        if saved.get("owner_id") != self.owner_id:
            raise PanoramaCaptureError("return_owner_mismatch")
        if not await self._verify_return_preset(saved, allow_absent=True):
            self._forget_return_preset(saved)
            return
        try:
            await self.services.call(
                "cameras.ptz.remove_preset", camera_id=self.camera_id,
                camera_source_id=self.source_id, preset_token=token,
                expected_preset_name=saved["preset_name"],
            )
        except Exception as error:
            failure = self._return_error(error, "return_cleanup_unconfirmed")
            if await self._verify_return_preset(saved, allow_absent=True):
                raise failure from None
        if await self._verify_return_preset(saved, allow_absent=True):
            raise PanoramaCaptureError("return_cleanup_unconfirmed")
        self._forget_return_preset(saved)

    async def release(self) -> None:
        """Release resources only; callers choose Stop/return based on job outcome."""
        renewal, self._renewal = self._renewal, None
        if renewal is not None:
            renewal.cancel()
            await asyncio.gather(renewal, return_exceptions=True)
        lease, self.lease = self.lease, None
        try:
            if lease and not self._borrowed_control:
                await self.services.call(
                    "cameras.control.release", lease_id=lease["lease_id"], fence=lease["fence"],
                )
        except Exception:
            # A replacement owner must never be stopped to clean up our lease.
            pass
        finally:
            if self._capture_lease is not None:
                capture, self._capture_lease = self._capture_lease, None
                await self.capture_service.release(capture.lease_id)

    async def close(self) -> None:
        preparation = self._continuous_preparation
        if preparation is not None:
            await self.stop()
            await asyncio.shield(asyncio.gather(preparation, return_exceptions=True))
        await self.release()
