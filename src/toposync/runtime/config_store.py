from __future__ import annotations

import asyncio
import copy
import hashlib
import keyword
import json
import logging
import os
import re
import sys
import tempfile
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator

from . import automatic as automatic_policy
from .commit import wait_for_completion
from .automatic import LIVE_OBSERVATION, AutomaticState
from .registrations import RegistrationTable, collecting


PIPELINE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
PIPELINE_GRAPH_SCHEMA_VERSION_KEY = "schema_version"
PROCESSING_SERVERS_KEY = "processing_servers"
PROCESSING_SERVER_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
EXTENSION_MANAGEMENT_KEY = "extension_management"
_GROUND_NAME = "Térreo"


class ConfigUnavailableError(RuntimeError):
    def __init__(self, message: str = "Configuration unavailable. Check or restore config.json and try again."):
        super().__init__(message)


class ConfigRevisionConflictError(ConfigUnavailableError):
    def __init__(self):
        super().__init__("Configuration changed during the operation. Review the new version and try again.")


class ConfigWriteError(ConfigUnavailableError):
    def __init__(self):
        super().__init__("Could not save configuration. Check storage and try again.")


class PipelineValidationError(ValueError):
    pass


class PipelineAlreadyExistsError(ValueError):
    pass


class PipelineRevisionConflictError(PipelineAlreadyExistsError):
    pass


class Vector3(BaseModel):
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0


class CompositionElement(BaseModel):
    id: str
    type: str
    name: str = ""
    position: Vector3 = Field(default_factory=Vector3)
    rotation: Vector3 = Field(default_factory=Vector3)
    props: dict[str, Any] = Field(default_factory=dict)


class Composition(BaseModel):
    id: str
    name: str
    elements: list[CompositionElement] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)


def composition_revision(composition: Composition) -> str:
    """Canonical revision shared by persisted observations and the composition reader."""
    return hashlib.sha256(
        json.dumps(composition.model_dump(), sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


class InstallationTimezone(BaseModel):
    model_config = {"extra": "forbid"}
    timezone: str | None = Field(default=None, max_length=128)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Choose a valid IANA time zone") from None
        return value


class AppSettings(BaseModel):
    core: dict[str, Any] = Field(default_factory=dict)
    extensions: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @field_validator("core")
    @classmethod
    def validate_core_timezone(cls, value: dict[str, Any]) -> dict[str, Any]:
        InstallationTimezone(timezone=value.get("timezone"))
        return value


class Pipeline(BaseModel):
    name: str
    display_name: str = Field(default="", max_length=160)
    enabled: bool = True
    processing_server_id: str = "local"
    editor_mode: Literal["interactive", "json", "python"] = "json"
    python_source: str = ""
    graph: dict[str, Any] = Field(default_factory=dict)

    @field_validator("display_name")
    @classmethod
    def _validate_display_name(cls, value: str) -> str:
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError("Pipeline display name cannot contain control characters")
        return value.strip()

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise TypeError("Pipeline name must be a string")
        name = value.strip()
        if not name:
            raise ValueError("Pipeline name is required")
        if not PIPELINE_NAME_RE.match(name):
            raise ValueError("Pipeline name must be a valid Python identifier")
        if keyword.iskeyword(name):
            raise ValueError("Pipeline name cannot be a Python keyword")
        return name

    @field_validator("graph")
    @classmethod
    def _validate_graph(cls, value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise TypeError("Pipeline graph must be an object")
        schema_version = value.get(PIPELINE_GRAPH_SCHEMA_VERSION_KEY)
        if type(schema_version) is not int or int(schema_version) != 2:
            raise ValueError("Pipeline graph must include schema_version=2; graph v1 is no longer supported")
        return value

    @field_validator("processing_server_id", mode="before")
    @classmethod
    def _normalize_processing_server_id(cls, value: Any) -> str:
        raw = str(value or "").strip()
        return raw or "local"

    @field_validator("editor_mode", mode="before")
    @classmethod
    def _normalize_editor_mode(cls, value: Any) -> str:
        mode = str(value or "").strip().lower()
        if mode not in {"interactive", "json", "python"}:
            return "json"
        return mode

    @field_validator("python_source", mode="before")
    @classmethod
    def _normalize_python_source(cls, value: Any) -> str:
        return str(value or "")


class ProcessingServer(BaseModel):
    id: str
    name: str = ""
    kind: Literal["inprocess", "http"] = "inprocess"
    url: str = ""
    username: str = ""
    password: str = ""

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        server_id = str(value or "").strip().lower()
        if not server_id:
            raise ValueError("Processing server id is required")
        if not PROCESSING_SERVER_ID_RE.match(server_id):
            raise ValueError("Processing server id must match ^[a-z][a-z0-9_-]{0,63}$")
        return server_id

    @field_validator("name", "url", "username", "password", mode="before")
    @classmethod
    def _trim_strings(cls, value: Any) -> str:
        return str(value or "").strip()

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str, info) -> str:  # noqa: ANN001
        url = str(value or "").strip()
        kind = str(getattr(info, "data", {}).get("kind") or "").strip()
        if kind == "http" and not url:
            raise ValueError("Processing server url is required when kind='http'")
        return url


class AppConfig(BaseModel):
    schema_version: int = Field(default=1, ge=1)
    # Profiles predating these defaults must never be enrolled on upgrade.
    profile_generation: int = Field(default=0, ge=0)
    first_space_pending: bool = False
    compositions: list[Composition] = Field(default_factory=list)
    active_composition_id: str = "ground"
    settings: AppSettings = Field(default_factory=AppSettings)
    pipelines: list[Pipeline] = Field(default_factory=list)


def _default_data_dir() -> Path:
    override = os.getenv("TOPOSYNC_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()

    try:
        cwd_data_dir = Path.cwd() / ".toposync-data"
        if cwd_data_dir.exists() and cwd_data_dir.is_dir():
            return cwd_data_dir.resolve()
    except Exception:  # noqa: BLE001
        pass

    if sys.platform.startswith("linux"):
        base = os.getenv("XDG_DATA_HOME")
        if base:
            return Path(base) / "toposync"
        return Path.home() / ".local" / "share" / "toposync"

    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Toposync"

    if os.name == "nt":
        base = os.getenv("APPDATA") or os.getenv("LOCALAPPDATA")
        if base:
            return Path(base) / "Toposync"
        return Path.home() / "Toposync"

    return Path.home() / ".toposync"


def _normalize_pipeline_name(name: str) -> str:
    value = str(name or "").strip()
    if not value:
        raise PipelineValidationError("Pipeline name is required")
    if not PIPELINE_NAME_RE.match(value):
        raise PipelineValidationError("Pipeline name must be a valid Python identifier")
    if keyword.iskeyword(value):
        raise PipelineValidationError("Pipeline name cannot be a Python keyword")
    return value


def _normalize_settings(settings: AppSettings) -> AppSettings:
    core = dict(settings.core)
    # Legacy: previous versions used a pipelines feature flag for gradual rollout.
    core.pop("pipelines_v1_enabled", None)
    core[PROCESSING_SERVERS_KEY] = _normalize_processing_servers(core.get(PROCESSING_SERVERS_KEY))
    core[EXTENSION_MANAGEMENT_KEY] = _normalize_extension_management(
        core.get(EXTENSION_MANAGEMENT_KEY)
    )
    return AppSettings(core=core, extensions=dict(settings.extensions))


def _normalize_processing_servers(value: Any) -> list[dict[str, Any]]:
    raw = value if isinstance(value, list) else []
    out: list[ProcessingServer] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            server = ProcessingServer.model_validate(item)
        except Exception:
            continue
        if server.id in seen:
            continue
        seen.add(server.id)
        out.append(server)
    return [s.model_dump(mode="json") for s in out]


def _normalize_extension_management(value: Any) -> dict[str, Any]:
    raw = value if isinstance(value, dict) else {}
    desired_raw = raw.get("desired")
    desired_items = desired_raw if isinstance(desired_raw, list) else []
    desired: list[dict[str, Any]] = []
    seen_desired: set[str] = set()
    for item in desired_items:
        if not isinstance(item, dict):
            continue
        pip_spec = str(item.get("pip_spec") or "").strip()
        package = str(item.get("package") or "").strip()
        extension_id = str(item.get("extension_id") or "").strip()
        source = str(item.get("source") or "manual").strip()
        if source not in {"recommended", "manual"}:
            source = "manual"
        source_kind = str(item.get("source_kind") or "pypi").strip()
        if source_kind not in {"pypi", "github", "git", "local"}:
            source_kind = "pypi"
        editable = bool(item.get("editable") or False)
        key = extension_id or package or pip_spec
        if not pip_spec or not key or key in seen_desired:
            continue
        seen_desired.add(key)
        desired.append(
            {
                "pip_spec": pip_spec,
                "package": package,
                "extension_id": extension_id or None,
                "source": source,
                "source_kind": source_kind,
                "editable": editable,
            }
        )

    disabled_raw = raw.get("disabled_extension_ids")
    disabled_items = disabled_raw if isinstance(disabled_raw, list) else []
    disabled_extension_ids: list[str] = []
    seen_disabled: set[str] = set()
    for item in disabled_items:
        extension_id = str(item or "").strip()
        if not extension_id or extension_id in seen_disabled:
            continue
        seen_disabled.add(extension_id)
        disabled_extension_ids.append(extension_id)

    return {
        "desired": desired,
        "disabled_extension_ids": disabled_extension_ids,
    }


def _default_composition() -> Composition:
    return Composition(id="ground", name=_GROUND_NAME, elements=[], meta={"default_name_key": "ground"})


def _preserve_default_name(composition: Composition, previous: Composition | None) -> Composition:
    """Preserve the server's existing label across edits, including older editor saves."""
    if (previous is not None and previous.meta.get("default_name_key") == "ground"
            and previous.id == composition.id == "ground"
            and previous.name == composition.name == _GROUND_NAME):
        if composition.meta.get("default_name_key") != "ground":
            return composition.model_copy(update={"meta": {**composition.meta, "default_name_key": "ground"}})
    elif "default_name_key" in composition.meta:
        meta = {key: value for key, value in composition.meta.items() if key != "default_name_key"}
        return composition.model_copy(update={"meta": meta})
    return composition


@dataclass(frozen=True, slots=True)
class UserDataPaths:
    data_dir: Path
    config_path: Path
    files_dir: Path

    @classmethod
    def resolve(cls) -> "UserDataPaths":
        data_dir = _default_data_dir()
        return cls(
            data_dir=data_dir,
            config_path=data_dir / "config.json",
            files_dir=data_dir / "files",
        )


def _default_config() -> AppConfig:
    composition = _default_composition()
    automatic = AutomaticState(
        enabled=automatic_policy.AUTOMATIC_AVAILABLE,
        defaults={LIVE_OBSERVATION: {"enabled": automatic_policy.AUTOMATIC_AVAILABLE}},
    )
    return AppConfig(
        schema_version=1,
        profile_generation=1,
        first_space_pending=True,
        compositions=[composition],
        active_composition_id=composition.id,
        settings=_normalize_settings(AppSettings(core={"automatic": automatic.model_dump(mode="json")})),
        pipelines=[],
    )


def _normalize_config(config: AppConfig) -> AppConfig:
    # Also clear stale labels after an external name change in config.json.
    compositions = [_preserve_default_name(c, c) for c in config.compositions]
    if not compositions:
        compositions = [_default_composition()]

    ids = {c.id for c in compositions}
    active_id = config.active_composition_id
    if active_id not in ids:
        active_id = compositions[0].id

    seen_pipeline_names: set[str] = set()
    normalized_pipelines: list[Pipeline] = []
    for pipeline in config.pipelines:
        if pipeline.name in seen_pipeline_names:
            continue
        seen_pipeline_names.add(pipeline.name)
        normalized_pipelines.append(pipeline)

    return AppConfig(
        schema_version=config.schema_version,
        profile_generation=config.profile_generation,
        first_space_pending=config.first_space_pending and config.compositions == [_default_composition()],
        compositions=compositions,
        active_composition_id=active_id,
        settings=_normalize_settings(config.settings),
        pipelines=normalized_pipelines,
    )


@dataclass(frozen=True, slots=True)
class _FileStamp:
    mtime_ns: int
    size: int
    inode: int


def _stamp_from_stat(st: os.stat_result) -> _FileStamp:
    mtime_ns = getattr(st, "st_mtime_ns", None)
    if mtime_ns is None:
        mtime_ns = int(st.st_mtime * 1_000_000_000)
    return _FileStamp(mtime_ns=int(mtime_ns), size=int(st.st_size), inode=st.st_ino)


def _path_stamp(path: Path) -> _FileStamp | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return _stamp_from_stat(st)


def _has_previous_data(paths: UserDataPaths) -> bool:
    path = paths.config_path
    if path.is_symlink():
        return True
    backup_prefixes = tuple(
        f"{base}.{kind}" for base in (path.stem, path.name)
        for kind in ("corrupt-", "backup", "recovery", "bak")
    )
    if any(item.name.startswith(backup_prefixes) for item in path.parent.iterdir()):
        return True

    pending = [paths.files_dir]
    while pending:
        for item in pending.pop().iterdir():
            if item.is_symlink() or not item.is_dir():
                return True
            pending.append(item)
    return False


def _atomic_write_json(
    path: Path, data: dict[str, Any], *, expected_stamp: _FileStamp | None,
) -> _FileStamp:
    # Stage first. Recheck *after* serialization and fsync, just before publication.
    stream = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False,
        prefix=f".{path.name}.", suffix=".tmp",
    )
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(data, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            stamp = _stamp_from_stat(os.fstat(stream.fileno()))
        if expected_stamp is None:
            # Two processes may race on first run. Never replace the winner.
            try:
                os.link(temporary, path)
            except FileExistsError:
                raise ConfigRevisionConflictError() from None
        else:
            if _path_stamp(path) != expected_stamp:
                raise ConfigRevisionConflictError()
            os.replace(temporary, path)
        return stamp
    finally:
        temporary.unlink(missing_ok=True)


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _new_id(existing: set[str]) -> str:
    while True:
        candidate = uuid.uuid4().hex[:12]
        if candidate not in existing:
            return candidate


def _build_config(
    base: AppConfig,
    *,
    compositions: list[Composition] | None = None,
    active_composition_id: str | None = None,
    settings: AppSettings | None = None,
    pipelines: list[Pipeline] | None = None,
) -> AppConfig:
    return AppConfig(
        schema_version=base.schema_version,
        profile_generation=base.profile_generation,
        # Any explicit drawing, metadata or name write takes ownership of the space,
        # including saves from older clients that don't know about the first-use form.
        first_space_pending=base.first_space_pending and compositions is None,
        compositions=list(base.compositions if compositions is None else compositions),
        active_composition_id=base.active_composition_id
        if active_composition_id is None
        else active_composition_id,
        settings=base.settings if settings is None else settings,
        pipelines=list(base.pipelines if pipelines is None else pipelines),
    )


@dataclass(slots=True)
class _SettingsPreview:
    config: AppConfig | None


class SettingsConfirmation(Protocol):
    async def __call__(self, *, drafts: list[Pipeline] | None = None) -> None: ...


class ConfigStore:
    def __init__(self, *, paths: UserDataPaths):
        self._paths = paths
        self._preview: ContextVar[_SettingsPreview | None] = ContextVar("settings_preview", default=None)
        self._lock = asyncio.Lock()
        self._config: AppConfig | None = None
        self._config_stamp: _FileStamp | None = None
        self._read_failure: str | None = None
        self._last_confirmed_at: str | None = None
        self._runtime_poll_lock = asyncio.Lock()
        self._runtime_next_probe = 0.0
        self._extension_patch_filters = RegistrationTable[
            Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]
        ]()
        self._extension_settings_dependencies = RegistrationTable[
            tuple[str, Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]]]
        ]()
        self._pipeline_activation_validator: Callable[[Pipeline, AppConfig], Awaitable[None]] | None = None
        self._pipeline_resource_guards: dict[
            str, Callable[[list[Pipeline] | None, list[Pipeline]], Awaitable[None]]
        ] = {}
        self._pipeline_resource_reconcilers: dict[str, Callable[[list[Pipeline]], Awaitable[None]]] = {}
        self._pipeline_resource_retry: dict[str, float] = {}

    async def register_pipeline_resource_guard(
        self, owner: str,
        callback: Callable[[list[Pipeline] | None, list[Pipeline]], Awaitable[None]],
        *, reconcile: Callable[[list[Pipeline]], Awaitable[None]] | None = None,
    ) -> None:
        """Protect extension resources before persistence, including disabled graphs.

        Callbacks run under the configuration lock and must not reenter this store.
        They may reserve resources, never release them: a later guard or file write
        can fail. A None previous snapshot means startup or external-file reload;
        preserve available resources without requiring them all to be restored yet.

        Optional reconciliation receives only committed/loaded snapshots. Failures
        keep resources reserved and retry on a later load, without failing a save
        that already committed. Reconciliation must be atomic and idempotent.
        """
        await self.load()
        async with self._lock:
            if owner in self._pipeline_resource_guards:
                raise ValueError("Pipeline resource guard already registered")
            assert self._config is not None
            await callback(None, [pipeline.model_copy(deep=True) for pipeline in self._config.pipelines])
            # Guards must protect writes immediately, including during startup.
            # Retract only this guard if its extension never becomes ready.
            batch = collecting()
            if batch is not None:
                async def remove_guard() -> None:
                    async with self._lock:
                        if self._pipeline_resource_guards.get(owner) is callback:
                            self._pipeline_resource_guards.pop(owner)
                            self._pipeline_resource_reconcilers.pop(owner, None)
                            self._pipeline_resource_retry.pop(owner, None)

                batch.cleanup.append(remove_guard)
            self._pipeline_resource_guards[owner] = callback
            if reconcile is not None:
                self._pipeline_resource_reconcilers[owner] = reconcile
                self._pipeline_resource_retry[owner] = 0
                await self._reconcile_pipeline_resources()

    async def _reconcile_pipeline_resources(self, *, changed: bool = False) -> None:
        if changed:
            self._pipeline_resource_retry.update({owner: 0 for owner in self._pipeline_resource_reconcilers})
        if not self._pipeline_resource_retry or self._config is None or self._config_stamp is None:
            return
        due = [owner for owner, retry_at in self._pipeline_resource_retry.items() if time.monotonic() >= retry_at]
        if not due:
            return
        try:
            current_stamp = await asyncio.to_thread(_path_stamp, self._paths.config_path)
        except OSError:
            self._pipeline_resource_retry.update({owner: time.monotonic() + 30 for owner in due})
            logging.getLogger(__name__).warning("Cannot verify committed configuration for resource reconciliation; retaining resources", exc_info=True)
            return
        if current_stamp != self._config_stamp:
            return
        for owner in due:
            task = asyncio.create_task(self._pipeline_resource_reconcilers[owner](
                [pipeline.model_copy(deep=True) for pipeline in self._config.pipelines],
            ))
            cancelled = await wait_for_completion(task)
            try:
                task.result()
            except Exception:
                self._pipeline_resource_retry[owner] = time.monotonic() + 30
                logging.getLogger(__name__).warning("Pipeline resource reconciliation failed for %s; retaining resources", owner, exc_info=True)
            else:
                self._pipeline_resource_retry.pop(owner, None)
            if cancelled:
                raise asyncio.CancelledError

    async def _protect_pipeline_resources(self, config: AppConfig, *, loading: bool = False) -> None:
        previous = None if loading or self._config is None else self._config.pipelines
        if previous == config.pipelines:
            return
        self._pipeline_resource_retry.update({owner: 0 for owner in self._pipeline_resource_reconcilers})
        for callback in self._pipeline_resource_guards.values():
            await callback(
                None if previous is None else [pipeline.model_copy(deep=True) for pipeline in previous],
                [pipeline.model_copy(deep=True) for pipeline in config.pipelines],
            )

    def register_pipeline_activation_validator(
        self, callback: Callable[[Pipeline, AppConfig], Awaitable[None]]
    ) -> None:
        """Install application-owned preflight without coupling storage to operators."""
        self._pipeline_activation_validator = callback

    async def validate_pipeline_activation(
        self, pipeline: Pipeline, *, config: AppConfig | None = None
    ) -> None:
        if not pipeline.enabled or self._pipeline_activation_validator is None:
            return
        snapshot = config if config is not None else await self.load()
        # Validators can perform bounded I/O, so they run outside the write lock.
        # Copies prevent extension diagnostics from mutating stored configuration.
        await self._pipeline_activation_validator(
            pipeline.model_copy(deep=True), snapshot.model_copy(deep=True)
        )

    def _check_validated_revision(self, snapshot: AppConfig) -> None:
        if self._config is not snapshot:
            raise PipelineRevisionConflictError(
                "Configuration changed during pipeline validation; review it again"
            )

    def register_extension_settings_patch_filter(
        self,
        extension_id: str,
        callback: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
    ) -> None:
        """Let an extension protect runtime-managed settings from stale UI drafts.

        The synchronous callback runs under the settings lock. Internal atomic
        updates intentionally bypass it; domain rules remain in the extension.
        """
        self._extension_patch_filters.register(extension_id, callback)

    def _filter_extension_patch(
        self, extension_id: str, current: dict[str, Any], proposed: dict[str, Any]
    ) -> dict[str, Any]:
        callback = self._extension_patch_filters.visible.get(extension_id)
        result = callback(copy.deepcopy(current), copy.deepcopy(proposed)) if callback else proposed
        if not isinstance(result, dict):
            raise ValueError("extension_settings_must_be_an_object")
        return json.loads(json.dumps(result, allow_nan=False))

    def register_extension_settings_dependency(
        self,
        extension_id: str,
        dependency_id: str,
        callback: Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]],
    ) -> None:
        """Persist derived records with the settings they depend on, without runtime I/O.

        The owner may only return its own settings. It receives the previous and
        proposed dependency plus its own proposed settings, all detached.
        """
        self._extension_settings_dependencies.register(extension_id, (dependency_id, callback))

    def _derive_extension_settings(
        self, previous: AppSettings, extensions: dict[str, dict[str, Any]]
    ) -> None:
        changes = {}
        for owner, (dependency, callback) in self._extension_settings_dependencies.visible.items():
            before = previous.extensions.get(dependency, {})
            after = extensions.get(dependency, {})
            if before == after:
                continue
            result = callback(copy.deepcopy(before), copy.deepcopy(after), copy.deepcopy(extensions.get(owner, {})))
            if not isinstance(result, dict):
                raise ValueError("extension_settings_must_be_an_object")
            changes[owner] = json.loads(json.dumps(result, allow_nan=False))
        extensions.update(changes)

    @property
    def paths(self) -> UserDataPaths:
        return self._paths

    @property
    def degraded(self) -> bool:
        return self._read_failure is not None

    @property
    def last_confirmed_at(self) -> str | None:
        return self._last_confirmed_at

    def _preview_config(self) -> AppConfig | None:
        preview = self._preview.get()
        return preview.config if preview else None

    def _check_writable(self) -> None:
        if self._preview_config() is not None:
            raise ConfigRevisionConflictError()
        if self.degraded:
            raise ConfigUnavailableError()

    async def require_writable(self) -> AppConfig:
        """Preflight side effects. Persistence always verifies the revision again."""
        async with self._writable_config() as current:
            return current

    @asynccontextmanager
    async def _writable_config(self, *, expected: AppConfig | None = None) -> AsyncIterator[AppConfig]:
        """Keep validation, mutation and publication on the same locked revision."""
        async with self._lock:
            current = await self._load_locked()
            self._check_writable()
            if expected is not None:
                self._check_validated_revision(expected)
            yield current

    def _reject_read(self, reason: str) -> AppConfig:
        if self._read_failure != reason:
            logging.getLogger(__name__).warning(
                "Configuration unavailable (%s). Check or restore config.json before saving.", reason,
            )
        self._read_failure = reason
        if self._config is None:
            raise ConfigUnavailableError() from None
        return self._config

    def _confirm(self, cfg: AppConfig, stamp: _FileStamp) -> None:
        if self.degraded:
            logging.getLogger(__name__).info("Configuration validated again. Saving is available.")
        self._read_failure = None
        self._config = cfg
        self._config_stamp = stamp
        self._last_confirmed_at = datetime.now(timezone.utc).isoformat()

    async def _persist_locked(self, cfg: AppConfig) -> AppConfig:
        self._check_writable()
        pipelines_changed = self._config is None or self._config.pipelines != cfg.pipelines
        if self._pipeline_resource_guards and pipelines_changed:
            await self._protect_pipeline_resources(cfg)

        # The native write may finish after the caller disconnects. Keep the lock
        # until we know its outcome and can publish the matching resident snapshot.
        write = asyncio.create_task(asyncio.to_thread(
            _atomic_write_json, self._paths.config_path, cfg.model_dump(), expected_stamp=self._config_stamp,
        ))
        cancelled = await wait_for_completion(write)
        try:
            stamp = write.result()
        except OSError as error:
            logging.getLogger(__name__).error("Cannot save configuration (errno=%s)", error.errno)
            raise ConfigWriteError() from None
        self._confirm(cfg, stamp)
        await self._reconcile_pipeline_resources(changed=pipelines_changed)
        if cancelled:
            raise asyncio.CancelledError
        return cfg

    def _probe(self) -> _FileStamp | None:
        self._paths.config_path.parent.mkdir(parents=True, exist_ok=True)
        self._paths.files_dir.mkdir(parents=True, exist_ok=True)
        return _path_stamp(self._paths.config_path)

    async def load(self) -> AppConfig:
        if (preview := self._preview_config()) is not None:
            return preview
        async with self._lock:
            return await self._load_locked()

    async def _load_locked(self) -> AppConfig:
        path = self._paths.config_path
        try:
            current_stamp = await asyncio.to_thread(self._probe)
            if current_stamp is None:
                if self._config is not None or self.degraded or await asyncio.to_thread(_has_previous_data, self._paths):
                    return self._reject_read("missing")
                # Missing settings on an existing installation retain their historical defaults.
                return await self._persist_locked(_default_config())
            if not self.degraded and current_stamp == self._config_stamp and self._config is not None:
                await self._reconcile_pipeline_resources()
                return self._config
            raw = await asyncio.to_thread(_read_json, path)
        except OSError:
            return self._reject_read("storage")
        except (ValueError, RecursionError):
            return self._reject_read("format")

        try:
            cfg = _normalize_config(AppConfig.model_validate(raw))
        except (ValueError, TypeError, OverflowError, RecursionError):
            return self._reject_read("validation")

        # Resource errors keep their own contract. Never treat them as invalid JSON.
        await self._protect_pipeline_resources(cfg, loading=True)
        try:
            latest_stamp = await asyncio.to_thread(_path_stamp, path)
        except OSError:
            return self._reject_read("storage")
        if latest_stamp != current_stamp:
            raise ConfigRevisionConflictError()
        self._confirm(cfg, current_stamp)
        await self._reconcile_pipeline_resources(changed=True)
        return cfg

    async def get_runtime_snapshot(self) -> AppConfig:
        """Observe committed edits immediately; amortize external-file probes across runtime consumers."""
        if (preview := self._preview_config()) is not None:
            return preview
        if self._config is not None and time.monotonic() < self._runtime_next_probe:
            return self._config
        async with self._runtime_poll_lock:
            if self._config is not None and time.monotonic() < self._runtime_next_probe:
                return self._config
            current = await self.get_config()
            self._runtime_next_probe = time.monotonic() + 1.0
            return current

    async def get_config(self) -> AppConfig:
        return await self.load()

    async def save_config(self, config: AppConfig) -> AppConfig:
        snapshot = await self.require_writable()
        cfg = _normalize_config(config)
        existing = {pipeline.name: pipeline for pipeline in snapshot.pipelines}
        dependencies_changed = (
            cfg.settings != snapshot.settings or cfg.compositions != snapshot.compositions
        )
        for pipeline in cfg.pipelines:
            if dependencies_changed or pipeline != existing.get(pipeline.name):
                await self.validate_pipeline_activation(pipeline, config=cfg)
        async with self._writable_config(expected=snapshot):
            await self._persist_locked(cfg)
            return cfg

    async def save_camera_privacy(self, blocked_camera_ids: list[str], *, expected_config: AppConfig) -> AutomaticState:
        """Persist only camera restrictions without rebuilding or reviewing any activities."""
        async with self._writable_config(expected=expected_config) as config:
            original = config.settings.core.get("automatic", {})
            updated = {**original, "blocked_camera_ids": blocked_camera_ids, "revision": original.get("revision", 0) + 1}
            state = AutomaticState.model_validate(updated)
            settings = config.settings.model_copy(update={"core": {**config.settings.core, "automatic": updated}})
            await self._persist_locked(_build_config(config, settings=settings))
            return state

    async def bind_initial_automatic_owner(self, owner: str) -> None:
        if not automatic_policy.AUTOMATIC_AVAILABLE:
            return
        async with self._writable_config() as config:
            state = AutomaticState.model_validate(config.settings.core.get("automatic", {}))
            if not state.awaiting_initial_owner:
                return
            state.managed_owner_id = owner
            settings = config.settings.model_copy(update={
                "core": {**config.settings.core, "automatic": state.model_dump(mode="json")},
            })
            await self._persist_locked(_build_config(config, settings=settings))

    async def commit_automatic(
        self, state: AutomaticState, *, expected_config: AppConfig,
        derived_pipelines: list[Pipeline],
    ) -> AutomaticState:
        """Commit intent and its derived graphs together, preserving unrelated work."""
        previous = AutomaticState.model_validate(expected_config.settings.core.get("automatic", {}))
        if state.revision != previous.revision + 1:
            raise PipelineAlreadyExistsError("Automatic revision changed; review it again")
        previous_intents = {item.id: item for item in previous.intents}
        for intent in state.intents:
            old = previous_intents.get(intent.id)
            if old is None and intent.revision != 1:
                raise PipelineValidationError("New activities start at revision one")
            if old is not None:
                changed = intent.model_dump(exclude={"revision"}) != old.model_dump(exclude={"revision"})
                if intent.revision != old.revision + int(changed):
                    raise PipelineAlreadyExistsError("Activity revision changed; review it again")
        manual = [p for p in expected_config.pipelines
                  if p.graph.get("meta", {}).get("automatic", {}).get("intent_id") not in previous_intents]
        intent_revisions = {item.id: item.revision for item in state.intents}
        names = {p.name for p in manual}
        for pipeline in derived_pipelines:
            origin = pipeline.graph.get("meta", {}).get("automatic", {})
            if origin.get("intent_id") not in intent_revisions or origin.get("revision") != intent_revisions[origin["intent_id"]]:
                raise PipelineValidationError("Generated graph must reference its current activity")
            if pipeline.name in names:
                raise PipelineAlreadyExistsError("Generated graph conflicts with another pipeline")
            names.add(pipeline.name)
        settings = expected_config.settings.model_copy(update={
            "core": {**expected_config.settings.core, "automatic": state.model_dump(mode="json")}
        })
        candidate = _build_config(expected_config, settings=settings, pipelines=[*manual, *derived_pipelines])
        for pipeline in derived_pipelines:
            await self.validate_pipeline_activation(pipeline, config=candidate)
        async with self._writable_config(expected=expected_config):
            await self._persist_locked(candidate)
        return state

    async def remember_managed_sources(
        self, expected_config: AppConfig, additions: dict[str, str], *, upgrades: dict[str, str],
    ) -> None:
        """Persist initial bindings and verified format upgrades against the same configuration."""
        async with self._writable_config(expected=expected_config):
            state = AutomaticState.model_validate(expected_config.settings.core.get("automatic", {}))
            new = {key: value for key, value in upgrades.items() if key in state.managed_preparations}
            if state.enabled and state.managed_owner_id:
                new.update({key: value for key, value in additions.items() if key not in state.managed_preparations})
            if not new:
                return
            state = AutomaticState.model_validate({**state.model_dump(), "managed_preparations": {
                **state.managed_preparations, **new,
            }})
            settings = expected_config.settings.model_copy(update={
                "core": {**expected_config.settings.core, "automatic": state.model_dump(mode="json")},
            })
            await self._persist_locked(_build_config(expected_config, settings=settings))

    async def get_active_composition(self) -> Composition:
        cfg = await self.get_config()
        for c in cfg.compositions:
            if c.id == cfg.active_composition_id:
                return c
        return cfg.compositions[0]

    async def get_settings(self) -> AppSettings:
        cfg = await self.get_config()
        return cfg.settings

    async def get_extension_settings(self, extension_id: str) -> dict[str, Any]:
        settings = await self.get_settings()
        return copy.deepcopy(settings.extensions.get(extension_id, {}))

    def _with_settings(
        self, cfg: AppConfig, settings: AppSettings,
        preserve_extension_settings: Callable[[str], bool] | None,
        preserve_local_core: bool,
    ) -> AppConfig:
        extensions = {
            extension_id: self._filter_extension_patch(
                extension_id, cfg.settings.extensions.get(extension_id, {}), proposed
            )
            for extension_id, proposed in settings.extensions.items()
            if preserve_extension_settings is None or not preserve_extension_settings(extension_id)
        }
        if preserve_extension_settings is not None:
            extensions.update({extension_id: value for extension_id, value in cfg.settings.extensions.items()
                               if preserve_extension_settings(extension_id)})
        self._derive_extension_settings(cfg.settings, extensions)
        if preserve_local_core:
            core = dict(cfg.settings.core)
            if "timezone" in settings.core:
                core["timezone"] = settings.core["timezone"]
        else:
            core = {key: value for key, value in settings.core.items() if key != "automatic"}
        if "automatic" in cfg.settings.core:
            core["automatic"] = cfg.settings.core["automatic"]
        settings = AppSettings(core=core, extensions=extensions)
        return _normalize_config(_build_config(cfg, settings=settings))

    @asynccontextmanager
    async def preview_settings(
        self, settings: AppSettings | None, *,
        preserve_extension_settings: Callable[[str], bool],
        expected_config: AppConfig | None = None,
    ) -> AsyncIterator[SettingsConfirmation]:
        """Prepare operators against an isolated snapshot. Publish only on explicit commit."""
        current = await self.require_writable()
        if expected_config is not None and current is not expected_config:
            raise ConfigRevisionConflictError()
        candidate = current if settings is None else self._with_settings(
            current, settings, preserve_extension_settings, True,
        )
        preview = _SettingsPreview(candidate.model_copy(deep=True))
        token = self._preview.set(preview)

        async def confirm(*, drafts: list[Pipeline] | None = None) -> None:
            if preview.config is None or preview.config != candidate:
                raise ConfigRevisionConflictError()
            proposed = candidate
            if drafts:
                proposed = _build_config(candidate)
                for draft in drafts:
                    pipeline = Pipeline.model_validate(draft.model_dump())
                    self.validate_pipeline_draft(pipeline, proposed)
                    proposed.pipelines.append(pipeline)
            # Only the commit task can write. Tasks spawned by prepare keep their
            # read-only view until publication, then follow the live store.
            self._preview.set(None)
            async with self._writable_config() as latest:
                if latest is not current:
                    raise ConfigRevisionConflictError()
                if drafts or candidate.settings != current.settings:
                    await self._persist_locked(proposed)
                preview.config = None

        try:
            yield confirm
        finally:
            preview.config = None
            self._preview.reset(token)

    async def replace_settings(
        self,
        settings: AppSettings,
        *,
        preserve_extension_settings: Callable[[str], bool] | None = None,
        preserve_local_core: bool = False,
        expected_config: AppConfig | None = None,
    ) -> AppSettings:
        async with self._writable_config() as cfg:
            if expected_config is not None and expected_config is not cfg:
                raise ConfigRevisionConflictError()
            cfg2 = self._with_settings(cfg, settings, preserve_extension_settings, preserve_local_core)
            await self._persist_locked(cfg2)
            return cfg2.settings

    async def set_installation_timezone(self, value: InstallationTimezone) -> InstallationTimezone:
        async with self._writable_config() as cfg:
            settings = AppSettings(core={**cfg.settings.core, "timezone": value.timezone},
                                   extensions=cfg.settings.extensions)
            await self._persist_locked(_build_config(cfg, settings=settings))
        return value

    async def patch_extension_settings(
        self, extension_id: str, patch: dict[str, Any], *, expected_config: AppConfig | None = None,
    ) -> dict[str, Any]:
        async with self._writable_config() as cfg:
            if expected_config is not None and expected_config is not cfg:
                raise ConfigRevisionConflictError()
            previous = cfg.settings.extensions.get(extension_id, {})
            current = self._filter_extension_patch(extension_id, previous, {**previous, **patch})
            extensions = dict(cfg.settings.extensions)
            extensions[extension_id] = current
            self._derive_extension_settings(cfg.settings, extensions)
            settings = AppSettings(core=dict(cfg.settings.core), extensions=extensions)
            cfg2 = _build_config(cfg, settings=settings)
            cfg2 = _normalize_config(cfg2)
            await self._persist_locked(cfg2)
            return copy.deepcopy(current)

    async def update_extension_settings(
        self,
        extension_id: str,
        updater: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        expected_config: AppConfig | None = None,
    ) -> dict[str, Any]:
        """Atomically transform an extension's settings from its current value.

        The synchronous callback can compare revisions and update a nested value
        without replacing unrelated concurrent edits. It receives an isolated
        copy. Pass expected_config when asynchronous validation depends on other
        parts of that snapshot. A conflict leaves the cache and disk untouched.
        """
        async with self._writable_config() as cfg:
            if expected_config is not None and expected_config is not cfg:
                raise ConfigRevisionConflictError()
            current = copy.deepcopy(cfg.settings.extensions.get(extension_id, {}))
            updated = updater(current)
            if not isinstance(updated, dict):
                raise ValueError("extension_settings_must_be_an_object")
            # Validate before persistence and detach any references held by the caller.
            updated = json.loads(json.dumps(updated, allow_nan=False))
            extensions = dict(cfg.settings.extensions)
            extensions[extension_id] = updated
            settings = AppSettings(core=dict(cfg.settings.core), extensions=extensions)
            cfg2 = _normalize_config(_build_config(cfg, settings=settings))
            await self._persist_locked(cfg2)
            return copy.deepcopy(cfg2.settings.extensions[extension_id])

    async def set_active_composition(
        self, composition: Composition, *, expected: Composition | None = None
    ) -> Composition:
        async with self._writable_config() as cfg:
            if expected is not None and (
                cfg.active_composition_id != expected.id or expected not in cfg.compositions
            ):
                raise ValueError("composition_revision_conflict")
            compositions: list[Composition] = []
            replaced = False
            for c in cfg.compositions:
                if c.id == composition.id:
                    if "meta" not in composition.model_fields_set:
                        composition = composition.model_copy(update={"meta": c.meta})
                    composition = _preserve_default_name(composition, c)
                    compositions.append(composition)
                    replaced = True
                else:
                    compositions.append(c)
            if not replaced:
                composition = _preserve_default_name(composition, None)
                compositions.append(composition)
            cfg2 = _build_config(
                cfg, compositions=compositions, active_composition_id=composition.id
            )
            cfg2 = _normalize_config(cfg2)
            await self._persist_locked(cfg2)
            return composition

    async def import_composition_package(
        self, candidate: AppConfig, *, expected_revision: str, files: dict[str, bytes]
    ) -> None:
        from .composition_packages import digest, local_path, revision

        async with self._writable_config() as current:
            if revision(current) != expected_revision or _path_stamp(self._paths.config_path) != self._config_stamp:
                raise ValueError("package_destination_changed")
            created: list[tuple[Path, bytes]] = []
            committed = False
            try:
                with tempfile.TemporaryDirectory(prefix=".composition-import-", dir=self._paths.data_dir) as temporary:
                    for index, (name, data) in enumerate(files.items()):
                        destination = local_path(self._paths.data_dir, name)
                        if destination.exists():
                            if not destination.is_file() or digest(destination.read_bytes()) != digest(data):
                                raise ValueError("package_file_collision")
                            continue
                        staged = Path(temporary) / str(index)
                        with staged.open("xb") as handle:
                            handle.write(data)
                            handle.flush()
                            os.fsync(handle.fileno())
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        # Link exclusivo publica somente o arquivo completo; colisão nunca sobrescreve.
                        os.link(staged, destination)
                        created.append((destination, data))
                if _path_stamp(self._paths.config_path) != self._config_stamp:
                    raise ValueError("package_destination_changed")
                # Cancelar o cliente não cancela a escrita atômica já iniciada em outra thread.
                imported = candidate.model_copy(update={
                    "first_space_pending": False,
                    "profile_generation": current.profile_generation,
                })
                persistence = asyncio.create_task(self._persist_locked(imported))
                cancelled = await wait_for_completion(persistence)
                persistence.result()
                committed = True
                if cancelled:
                    raise asyncio.CancelledError
            except BaseException:
                if not committed:
                    for path, data in reversed(created):
                        if path.exists() and path.read_bytes() == data:
                            path.unlink()
                raise

    async def patch_composition_meta(
        self, composition_id: str, *, changes: dict[str, Any], expected: dict[str, Any]
    ) -> Composition:
        """Atualiza metadados sem alterar elementos ou a composição ativa."""
        async with self._writable_config() as cfg:
            composition = next((item for item in cfg.compositions if item.id == composition_id), None)
            if composition is None:
                raise KeyError(composition_id)
            if any(composition.meta.get(key) != value for key, value in expected.items()):
                raise ValueError("composition_metadata_changed")
            updated = composition.model_copy(update={"meta": {**composition.meta, **changes}})
            updated = _preserve_default_name(updated, composition)
            await self._persist_locked(_build_config(
                cfg, compositions=[updated if item.id == composition_id else item for item in cfg.compositions]
            ))
            return updated

    async def list_compositions(self) -> tuple[str, list[Composition]]:
        cfg = await self.get_config()
        return cfg.active_composition_id, list(cfg.compositions)

    async def patch_element_props(
        self,
        *,
        composition_id: str,
        element_id: str,
        changes: dict[str, Any],
        expected: dict[str, Any] | None = None,
    ) -> CompositionElement:
        """Update selected properties without replacing concurrent composition edits.

        Expected values are compared under the same lock as persistence. A missing
        property compares as None. The selected composition is never changed.
        """
        async with self._writable_config() as cfg:
            composition = next(
                (item for item in cfg.compositions if item.id == composition_id), None
            )
            if composition is None:
                raise KeyError(composition_id)
            element = next((item for item in composition.elements if item.id == element_id), None)
            if element is None:
                raise KeyError(element_id)
            if any(element.props.get(key) != value for key, value in (expected or {}).items()):
                raise ValueError("element_properties_changed")
            updated = element.model_copy(update={"props": {**element.props, **changes}})
            updated_composition = composition.model_copy(
                update={
                    "elements": [
                        updated if item.id == element_id else item for item in composition.elements
                    ]
                }
            )
            await self._persist_locked(
                _build_config(
                    cfg,
                    compositions=[
                        updated_composition if item.id == composition_id else item
                        for item in cfg.compositions
                    ],
                )
            )
            return updated

    async def activate_composition(self, composition_id: str) -> Composition:
        async with self._writable_config() as cfg:
            composition = next((c for c in cfg.compositions if c.id == composition_id), None)
            if composition is None:
                raise KeyError(composition_id)

            cfg2 = _build_config(cfg, active_composition_id=composition_id)
            cfg2 = _normalize_config(cfg2)
            await self._persist_locked(cfg2)
            return composition

    async def create_composition(
        self, *, name: str, composition_id: str | None = None
    ) -> Composition:
        async with self._writable_config() as cfg:
            existing = {c.id for c in cfg.compositions}
            cid = composition_id or _new_id(existing)
            if cid in existing:
                raise ValueError(f"Composition id already exists: {cid}")

            composition = Composition(id=cid, name=name, elements=[])
            cfg2 = _build_config(
                cfg, compositions=[*cfg.compositions, composition], active_composition_id=cid
            )
            cfg2 = _normalize_config(cfg2)
            await self._persist_locked(cfg2)
            return composition

    async def rename_composition(self, composition_id: str, *, name: str, first_space: bool = False) -> Composition:
        async with self._writable_config() as cfg:
            if first_space and (
                not cfg.first_space_pending
                or composition_id != cfg.active_composition_id
                or cfg.compositions != [_default_composition()]
            ):
                raise ValueError("first_space_changed")
            compositions: list[Composition] = []
            updated: Composition | None = None
            for c in cfg.compositions:
                if c.id == composition_id:
                    # An explicit rename owns the label even when the text is unchanged.
                    updated = _preserve_default_name(c.model_copy(update={"name": name}), None)
                    compositions.append(updated)
                else:
                    compositions.append(c)

            if updated is None:
                raise KeyError(composition_id)

            cfg2 = _build_config(cfg, compositions=compositions)
            cfg2 = _normalize_config(cfg2)
            await self._persist_locked(cfg2)
            return updated

    async def delete_composition(self, composition_id: str) -> AppConfig:
        async with self._writable_config() as cfg:
            if len(cfg.compositions) <= 1:
                raise ValueError("Cannot delete the last composition")

            compositions = [c for c in cfg.compositions if c.id != composition_id]
            if len(compositions) == len(cfg.compositions):
                raise KeyError(composition_id)

            active_id = cfg.active_composition_id
            if active_id == composition_id:
                active_id = compositions[0].id

            cfg2 = _build_config(cfg, compositions=compositions, active_composition_id=active_id)
            cfg2 = _normalize_config(cfg2)
            await self._persist_locked(cfg2)
            return cfg2

    async def list_pipelines(self) -> list[Pipeline]:
        cfg = await self.get_config()
        return list(cfg.pipelines)

    async def get_pipeline(self, pipeline_name: str) -> Pipeline | None:
        name = _normalize_pipeline_name(pipeline_name)
        cfg = await self.get_config()
        return next((p for p in cfg.pipelines if p.name == name), None)

    @staticmethod
    def _check_new_pipeline_name(pipeline: Pipeline, pipelines: list[Pipeline]) -> None:
        if any(existing.name == pipeline.name for existing in pipelines):
            raise PipelineAlreadyExistsError(f"Pipeline already exists: {pipeline.name}")
        display_name = pipeline.display_name or pipeline.name
        if any((existing.display_name or existing.name) == display_name for existing in pipelines):
            raise PipelineAlreadyExistsError(f"Pipeline already exists: {display_name}")

    def validate_pipeline_draft(self, pipeline: Pipeline, config: AppConfig) -> None:
        """Allow only new, disabled manual graphs alongside a settings change."""
        self._require_manual_pipeline(pipeline, config)
        meta = pipeline.graph.get("meta", {})
        if pipeline.enabled or pipeline.editor_mode == "python" or pipeline.python_source:
            raise PipelineValidationError("A draft must be a disabled graph")
        if meta.get("automatic") or meta.get("result_consumer"):
            raise PipelineValidationError("A draft cannot claim managed ownership")
        self._check_new_pipeline_name(pipeline, config.pipelines)

    async def create_pipeline(self, pipeline: Pipeline, *, result_binding: bool = False) -> Pipeline:
        snapshot = await self.require_writable()
        self._require_manual_pipeline(pipeline, snapshot)
        if pipeline.graph.get("meta", {}).get("result_consumer") and not result_binding:
            raise PipelineValidationError("Result consumer ownership is managed by the result API")
        await self.validate_pipeline_activation(pipeline, config=snapshot)
        async with self._writable_config(expected=snapshot) as cfg:
            self._check_new_pipeline_name(pipeline, cfg.pipelines)
            cfg2 = _build_config(cfg, pipelines=[*cfg.pipelines, pipeline])
            cfg2 = _normalize_config(cfg2)
            await self._persist_locked(cfg2)
            return pipeline

    async def replace_pipeline(
        self, pipeline_name: str, pipeline: Pipeline, *, expected_pipeline: Pipeline | None = None,
        result_binding: bool = False,
    ) -> Pipeline:
        name = _normalize_pipeline_name(pipeline_name)
        snapshot = await self.require_writable()
        self._require_manual_pipeline(pipeline, snapshot)
        for existing in snapshot.pipelines:
            if existing.name == name:
                self._require_manual_pipeline(existing, snapshot)
                if not result_binding and existing.graph.get("meta", {}).get("result_consumer") != pipeline.graph.get("meta", {}).get("result_consumer"):
                    raise PipelineValidationError("Result consumer binding requires a new review")
        await self.validate_pipeline_activation(pipeline, config=snapshot)
        async with self._writable_config(expected=snapshot) as cfg:
            idx = -1
            existing_pipeline: Pipeline | None = None
            for i, existing in enumerate(cfg.pipelines):
                if existing.name == name:
                    idx = i
                    existing_pipeline = existing
                    break
            if idx < 0:
                raise KeyError(name)
            if expected_pipeline is not None and existing_pipeline != expected_pipeline:
                raise PipelineRevisionConflictError("Pipeline changed since preview; review it again")

            if (
                existing_pipeline is not None
                and str(getattr(existing_pipeline, "editor_mode", "json")) == "python"
                and str(getattr(pipeline, "editor_mode", "json")) != "python"
            ):
                raise PipelineValidationError(
                    "Pipeline is in python mode and cannot be converted back to json/ui modes"
                )

            if pipeline.name != name and any(
                existing.name == pipeline.name for existing in cfg.pipelines
            ):
                raise PipelineAlreadyExistsError(f"Pipeline already exists: {pipeline.name}")
            if any(
                existing.name != name
                and (existing.display_name or existing.name) == (pipeline.display_name or pipeline.name)
                for existing in cfg.pipelines
            ):
                raise PipelineAlreadyExistsError(f"Pipeline already exists: {pipeline.display_name or pipeline.name}")

            pipelines = list(cfg.pipelines)
            pipelines[idx] = pipeline
            cfg2 = _build_config(cfg, pipelines=pipelines)
            cfg2 = _normalize_config(cfg2)
            await self._persist_locked(cfg2)
            return pipeline

    async def delete_pipeline(
        self, pipeline_name: str, *, expected_pipeline: Pipeline | None = None
    ) -> Pipeline:
        name = _normalize_pipeline_name(pipeline_name)
        async with self._writable_config() as cfg:
            pipelines: list[Pipeline] = []
            removed: Pipeline | None = None
            for existing in cfg.pipelines:
                if existing.name == name and removed is None:
                    removed = existing
                    continue
                pipelines.append(existing)
            if removed is None:
                raise KeyError(name)
            self._require_manual_pipeline(removed, cfg)
            if expected_pipeline is not None and removed != expected_pipeline:
                raise PipelineAlreadyExistsError("Pipeline changed since preview; review it again")

            cfg2 = _build_config(cfg, pipelines=pipelines)
            cfg2 = _normalize_config(cfg2)
            await self._persist_locked(cfg2)
            return removed

    @staticmethod
    def _require_manual_pipeline(pipeline: Pipeline, config: AppConfig) -> None:
        intent_id = pipeline.graph.get("meta", {}).get("automatic", {}).get("intent_id")
        if intent_id and not automatic_policy.AUTOMATIC_AVAILABLE:
            raise PipelineValidationError("automatic_suspended")
        if intent_id in {
            item.id for item in AutomaticState.model_validate(config.settings.core.get("automatic", {})).intents
        }:
            raise PipelineValidationError("Edit the Automatic activity instead of its generated graph")

    async def list_processing_servers(self) -> list[ProcessingServer]:
        settings = await self.get_settings()
        core = dict(settings.core)
        servers_raw = core.get(PROCESSING_SERVERS_KEY)
        servers = _normalize_processing_servers(servers_raw)
        parsed = [ProcessingServer.model_validate(item) for item in servers]
        if not any(s.id == "local" for s in parsed):
            parsed.insert(0, ProcessingServer(id="local", name="Local", kind="inprocess", url=""))
        return parsed

    async def upsert_processing_server(self, server: ProcessingServer) -> ProcessingServer:
        if server.id == "local":
            raise ValueError("Cannot modify the reserved processing server id 'local'")
        async with self._writable_config() as cfg:
            core = dict(cfg.settings.core)
            servers = _normalize_processing_servers(core.get(PROCESSING_SERVERS_KEY))
            parsed = [ProcessingServer.model_validate(item) for item in servers]

            replaced = False
            for i, existing in enumerate(parsed):
                if existing.id == server.id:
                    parsed[i] = server
                    replaced = True
                    break
            if not replaced:
                parsed.append(server)

            core[PROCESSING_SERVERS_KEY] = [s.model_dump(mode="json") for s in parsed]
            settings = AppSettings(core=core, extensions=dict(cfg.settings.extensions))
            cfg2 = _build_config(cfg, settings=settings)
            cfg2 = _normalize_config(cfg2)
            await self._persist_locked(cfg2)
            return server

    async def delete_processing_server(self, server_id: str) -> ProcessingServer:
        sid = str(server_id or "").strip().lower()
        if not sid:
            raise ValueError("processing_server_id is required")
        if sid == "local":
            raise ValueError("Cannot delete the reserved processing server id 'local'")
        if not PROCESSING_SERVER_ID_RE.match(sid):
            raise ValueError("Invalid processing_server_id")

        async with self._writable_config() as cfg:
            core = dict(cfg.settings.core)
            servers = _normalize_processing_servers(core.get(PROCESSING_SERVERS_KEY))
            parsed = [ProcessingServer.model_validate(item) for item in servers]

            kept: list[ProcessingServer] = []
            removed: ProcessingServer | None = None
            for existing in parsed:
                if existing.id == sid and removed is None:
                    removed = existing
                    continue
                kept.append(existing)
            if removed is None:
                raise KeyError(sid)

            core[PROCESSING_SERVERS_KEY] = [s.model_dump(mode="json") for s in kept]
            settings = AppSettings(core=core, extensions=dict(cfg.settings.extensions))
            cfg2 = _build_config(cfg, settings=settings)
            cfg2 = _normalize_config(cfg2)
            await self._persist_locked(cfg2)
            return removed
