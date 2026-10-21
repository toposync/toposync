"""Pacote seletivo: composição e dependências, sem autenticação ou configuração global."""
from __future__ import annotations

import hashlib
import io
import json
import re
import stat
import zipfile
from pathlib import Path, PurePosixPath
from typing import Literal
from urllib.parse import unquote, urlsplit, urlunsplit

from fastapi import HTTPException, Request, Response
from pydantic import BaseModel, Field
from toposync import __version__

from .config_store import Composition, Pipeline

MAX_BYTES = 256 * 1024 * 1024
MAX_FILES = 4096
_SECRET = re.compile(r"password|passwd|secret|token|credential|authorization|api.?key|private.?key", re.I)
_URL = re.compile(r"[a-z][a-z0-9+.-]*://[^\s\"'<>]+", re.I)


class _PackageFile(BaseModel):
    model_config = {"extra": "forbid"}
    path: str
    size: int = Field(ge=0, le=MAX_BYTES, strict=True)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class _Manifest(BaseModel):
    model_config = {"extra": "forbid"}
    format: Literal["toposync-composition"]
    version: Literal[1]
    product_version: str
    composition: Composition
    pipelines: list[Pipeline] = Field(default_factory=list)
    cameras: dict = Field(default_factory=lambda: {"sources": []})
    extensions: list[str] = Field(default_factory=list)
    files: list[_PackageFile]
    missing_files: list[str] = Field(default_factory=list)
    sanitized_files: list[str] = Field(default_factory=list)
    relocated_records: list[str] = Field(default_factory=list)
    excluded: list[str] = Field(default_factory=list)


def sanitize(value):
    if isinstance(value, dict):
        return {key: sanitize(item) for key, item in value.items() if not _SECRET.search(key)}
    if isinstance(value, list):
        return [sanitize(item) for item in value]
    if isinstance(value, str):
        def scrub(match):
            parsed = urlsplit(match.group())
            return urlunsplit((parsed.scheme, parsed.netloc.rsplit('@', 1)[-1], parsed.path, '', ''))
        return _URL.sub(scrub, value)
    return value


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def json_bytes(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()


def revision(config) -> str:
    return digest(json_bytes(config.model_dump()))


def safe_path(name: str) -> str:
    path = PurePosixPath(name)
    if not name or '\\' in name or '\x00' in name or path.is_absolute() or any(part in {'', '.', '..'} for part in name.split('/')):
        raise ValueError('invalid_package_path')
    if path.parts[0] != 'files' and not name.startswith(('runtime/cameras/panorama/', 'runtime/cameras/source-panorama/')):
        raise ValueError('unsupported_package_path')
    return name


def local_path(root: Path, name: str) -> Path:
    path = root / safe_path(name)
    if any(parent.is_symlink() for parent in [path, *path.parents] if parent.is_relative_to(root)):
        raise ValueError('symbolic_link_not_allowed')
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError('invalid_package_path')
    return path


def file_references(value):
    if isinstance(value, dict):
        if isinstance(value.get('dir'), str) and isinstance(value.get('file'), str) and value['file']:
            yield safe_path(f"files/{value['dir']}/{value['file']}")
        for item in value.values():
            yield from file_references(item)
    elif isinstance(value, list):
        for item in value:
            yield from file_references(item)
    elif isinstance(value, str) and value.startswith('/files/'):
        yield safe_path(unquote(urlsplit(value).path.lstrip('/')))


def read_package(raw: bytes):
    if len(raw) > MAX_BYTES:
        raise ValueError('package_too_large')
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            names = [entry.filename for entry in entries]
            if len(entries) > MAX_FILES or len(set(names)) != len(names) or sum(entry.file_size for entry in entries) > MAX_BYTES:
                raise ValueError('package_limits_exceeded')
            for entry in entries:
                mode = entry.external_attr >> 16
                if entry.is_dir() or stat.S_ISLNK(mode) or stat.S_IFMT(mode) not in (0, stat.S_IFREG) or entry.flag_bits & 1:
                    raise ValueError('unsupported_archive_entry')
                if entry.filename != 'manifest.json':
                    safe_path(entry.filename)
            manifest = json.loads(archive.read('manifest.json'))
            if not isinstance(manifest, dict):
                raise ValueError('invalid_composition_package')
            _Manifest.model_validate(manifest)
            if manifest.get('format') != 'toposync-composition' or manifest.get('version') != 1:
                raise ValueError('unsupported_package_version')
            files = manifest['files']
            if not isinstance(files, list) or {item['path'] for item in files} != set(names) - {'manifest.json'} or len(files) != len(names) - 1:
                raise ValueError('package_file_inventory_mismatch')
            payloads = {}
            for item in files:
                payload = archive.read(item['path'])
                if len(payload) != item['size'] or digest(payload) != item['sha256']:
                    raise ValueError('package_file_integrity_failure')
                if item['path'].startswith('runtime/'):
                    if PurePosixPath(item['path']).suffix.lower() not in {'.json', '.png', '.jpg', '.jpeg', '.npz', '.npy'}:
                        raise ValueError('unsupported_panorama_file')
                    if item['path'].endswith('.json'):
                        record = json.loads(payload)
                        if sanitize(record) != record:
                            raise ValueError('package_contains_credentials')
                        if item['path'].endswith('/job.json') and record.get('status') in {'running', 'queued', 'capturing', 'processing', 'stopping'}:
                            raise ValueError('panorama_capture_must_finish_before_export')
                payloads[item['path']] = payload
            composition = Composition.model_validate(manifest['composition'])
            dependencies = manifest.get('cameras', {}).get('sources', [])
            if not isinstance(dependencies, list) or any(
                not isinstance(item, dict) or any(not isinstance(item.get(key), str)
                    for key in ('camera_id', 'source_id', 'identity', 'geometry_identity'))
                or not isinstance(item.get('panorama', {}), dict) for item in dependencies
            ):
                raise ValueError('invalid_camera_dependencies')
            camera_ids = {element.props.get('camera_id') for element in composition.elements} - {None, ''}
            if camera_ids - {item['camera_id'] for item in dependencies}:
                raise ValueError('package_camera_dependency_missing')
            for pipeline in manifest.get('pipelines', []):
                parsed = Pipeline.model_validate(pipeline)
                if parsed.enabled or parsed.python_source or parsed.editor_mode == 'python':
                    raise ValueError('package_pipeline_must_be_disabled_json')
            if sanitize(manifest) != manifest:
                raise ValueError('package_contains_credentials')
            return manifest, payloads
    except (zipfile.BadZipFile, KeyError, TypeError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError('invalid_composition_package') from exc


async def export_package(request, composition_id, pipeline_names):
    store = request.app.state.config_store
    config = await store.load()
    composition = next((item for item in config.compositions if item.id == composition_id), None)
    if composition is None:
        raise ValueError('unknown_composition')
    pipelines = [item.model_dump() for item in config.pipelines if item.name in pipeline_names]
    if len(pipelines) != len(set(pipeline_names)):
        raise ValueError('unknown_pipeline')
    if any(item['python_source'] or item['editor_mode'] == 'python' for item in pipelines):
        raise ValueError('python_pipelines_require_private_backup')
    for pipeline in pipelines:
        pipeline['enabled'] = False
    pipelines = sanitize(pipelines)
    composition_data = sanitize(composition.model_dump())
    files = set(file_references([composition_data, pipelines]))
    adapter = getattr(request.app.state, 'composition_package_cameras', None)
    camera_data = {'sources': []}
    if adapter:
        camera_data, camera_files = adapter.export(request, config, composition)
        files.update(camera_files)
    elif any(element.props.get('camera_id') for element in composition.elements):
        raise ValueError('cameras_extension_required')
    manifest = {
        'format': 'toposync-composition', 'version': 1, 'product_version': __version__,
        'composition': composition_data, 'pipelines': pipelines, 'cameras': sanitize(camera_data),
        'extensions': sorted({element.type.rsplit('.', 1)[0] for element in composition.elements if element.type.startswith('com.toposync.')}),
        'files': [], 'missing_files': [], 'sanitized_files': [], 'relocated_records': [],
        'excluded': ['authentication', 'credentials', 'global_settings', 'pipeline_activation'],
    }
    payloads, total = {}, 0
    for name in sorted(files):
        path = local_path(store.paths.data_dir, name)
        if not path.is_file():
            manifest['missing_files'].append(name)
            continue
        authorize_file = getattr(request.app.state, 'composition_package_file_authorize', None)
        if name.startswith('files/') and authorize_file:
            await authorize_file(request, name[len('files/'):])
        if path.stat().st_size + total > MAX_BYTES or len(payloads) >= MAX_FILES - 1:
            raise ValueError('package_limits_exceeded')
        data = path.read_bytes()
        if name.endswith('.json'):
            original = json.loads(data)
            cleaned = sanitize(original)
            if cleaned != original:
                manifest['sanitized_files'].append(name)
            if adapter:
                portable = adapter.portable_record(name, cleaned)
                if portable != cleaned:
                    manifest['relocated_records'].append(name)
                cleaned = portable
            data = json_bytes(cleaned)
        total += len(data)
        payloads[name] = data
        manifest['files'].append({'path': name, 'size': len(data), 'sha256': digest(data)})
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('manifest.json', json_bytes(manifest))
        for name, data in payloads.items():
            archive.writestr(name, data)
    return output.getvalue()


async def plan_import(request, raw, mapping):
    manifest, payloads = read_package(raw)
    store = request.app.state.config_store
    config = await store.load()
    composition = Composition.model_validate(manifest['composition'])
    pending = [f'missing_source_file:{name}' for name in manifest.get('missing_files', [])]
    pending.extend(f'sanitized_record_review:{name}' for name in manifest.get('sanitized_files', []))
    if manifest.get('pipelines'):
        pending.append('disabled_pipeline_bindings_require_review')
    conflicts = []
    adapter = getattr(request.app.state, 'composition_package_cameras', None)
    candidate = config.model_copy(deep=True)
    if adapter:
        pending.extend(adapter.validate(manifest.get('cameras', {'sources': []}), composition, payloads, manifest.get('missing_files', [])))
    if manifest.get('cameras', {}).get('sources'):
        if not adapter:
            conflicts.append('cameras_extension_required')
        else:
            try:
                pending.extend(adapter.prepare(request, manifest['cameras'], mapping, composition, candidate))
            except ValueError as exc:
                conflicts.append(str(exc))
    manager = getattr(request.app.state, 'extensions', None)
    required_extensions = set(manifest.get('extensions', []))
    required_extensions.update(element.type.rsplit('.', 1)[0] for element in composition.elements if element.type.startswith('com.toposync.'))
    for extension in required_extensions:
        if manager and manager.get(extension) is None:
            conflicts.append(f'extension_required:{extension}')
    previous = next((item for item in candidate.compositions if item.id == composition.id), None)
    if previous is not None and previous != composition:
        conflicts.append(f'composition_collision:{composition.id}')
    elif previous is None:
        candidate.compositions.append(composition)
    for item in manifest.get('pipelines', []):
        pipeline = Pipeline.model_validate(item)
        existing = next((entry for entry in candidate.pipelines if entry.name == pipeline.name), None)
        if existing is not None and existing != pipeline:
            conflicts.append(f'pipeline_collision:{pipeline.name}')
        elif existing is None:
            candidate.pipelines.append(pipeline)
    created, reused = [], []
    for name, data in payloads.items():
        if name.startswith('runtime/') and not adapter:
            conflicts.append('cameras_extension_required')
        destination = local_path(store.paths.data_dir, name)
        if destination.exists():
            authorize_file = getattr(request.app.state, 'composition_package_file_authorize', None)
            if name.startswith('files/') and authorize_file:
                await authorize_file(request, name[len('files/'):])
            if destination.is_file() and digest(destination.read_bytes()) == digest(data):
                reused.append(name)
            else:
                conflicts.append(f'file_collision:{name}')
        else:
            created.append(name)
    result = {
        'composition_id': composition.id, 'composition_action': 'reuse' if previous else 'create',
        'package_sha256': digest(raw), 'destination_revision': revision(config),
        'create_files': created, 'reuse_files': reused, 'conflicts': sorted(set(conflicts)),
        'pending': sorted(set(pending)), 'sources': manifest.get('cameras', {}).get('sources', []),
        'restart_required': any(name.startswith('runtime/') for name in payloads),
        'pipeline_names': [item['name'] for item in manifest.get('pipelines', [])],
    }
    return result, candidate, payloads


def install_composition_package_routes(app, authorize, *, authorize_file=None):
    app.state.composition_package_file_authorize = authorize_file
    @app.get('/api/compositions/package/sources')
    async def sources(request: Request):
        authorize(request, action='core:compositions:manage')
        adapter = getattr(request.app.state, 'composition_package_cameras', None)
        return adapter.choices(request, await request.app.state.config_store.load()) if adapter else []

    @app.get('/api/compositions/{composition_id}/package')
    async def export(request: Request, composition_id: str, pipelines: str = ''):
        authorize(request, action='core:compositions:manage')
        names = [name for name in pipelines.split(',') if name]
        if names:
            authorize(request, action='core:pipelines:read')
        try:
            data = await export_package(request, composition_id, names)
            return Response(data, media_type='application/zip', headers={'Content-Disposition': 'attachment; filename="composition.zip"'})
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    async def parse_request(request):
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_BYTES:
                raise HTTPException(413, 'package_too_large')
            chunks.append(chunk)
        try:
            mapping = json.loads(request.headers.get('x-composition-mapping', '{}'))
            if not isinstance(mapping, dict):
                raise ValueError('invalid_source_mapping')
            return b''.join(chunks), mapping
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, 'invalid_source_mapping') from exc

    @app.post('/api/compositions/package/preview')
    async def preview(request: Request):
        authorize(request, action='core:compositions:manage')
        raw, mapping = await parse_request(request)
        try:
            result, _, _ = await plan_import(request, raw, mapping)
            return result
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post('/api/compositions/package/import')
    async def apply(request: Request):
        authorize(request, action='core:compositions:manage')
        raw, mapping = await parse_request(request)
        try:
            result, candidate, files = await plan_import(request, raw, mapping)
            if any(name.startswith('files/') for name in files):
                authorize(request, action='core:files:write')
            if result['pipeline_names']:
                authorize(request, action='core:pipelines:write')
            if result['conflicts']:
                raise HTTPException(409, result)
            if (request.headers.get('x-package-sha256') != result['package_sha256'] or
                    request.headers.get('x-destination-revision') != result['destination_revision']):
                raise HTTPException(409, 'package_preview_changed')
            await request.app.state.config_store.import_composition_package(
                candidate, expected_revision=result['destination_revision'], files=files)
            return {**result, 'applied': True}
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
