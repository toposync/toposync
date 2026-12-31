from functools import partial
from urllib.parse import urljoin

import pytest

from test_auth_local import _create_client, _setup_owner
from test_occurrences import contribution, enrichment


@pytest.fixture
def activity(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        result = client.portal.call(partial(client.app.state.services.call, 'occurrences.record',
            contribution=contribution(), retention_seconds=60.0, request_notice=True))
        yield client, result


def retain_image(client, document):
    from toposync.runtime.notifications.activity_media import CaptureSettings
    from test_activity_media import image_bytes
    value = contribution()
    return client.portal.call(partial(client.app.state.notifications.capture_occurrence,
        identifier=document['id'], evidence=value.model_dump(mode='json'), blob=image_bytes(),
        metadata={'kind': 'rectangle', 'width': 16, 'height': 24}, settings=CaptureSettings()))


def test_first_notice_links_authorized_projection_before_and_after_capture(activity):
    import io
    from PIL import Image

    client, simulated = activity
    query = {'objective_id': simulated['objective_id'], 'created_after': simulated['created_at'],
             'limit': 1, 'order': 'oldest', 'in_app_only': True}

    def create(episode, visible):
        return client.portal.call(partial(client.app.state.notifications.record_occurrence,
            contribution(episode_id=episode), retention_seconds=60.0, show_in_app=visible))

    create('silent', False)
    assert client.get('/api/activity', params=query).json()['occurrences'] == []
    target = create('first-in-app', True)
    create('second-in-app', True)
    page = client.get('/api/activity', params={**query, 'created_after': target['created_at']}).json()
    [item] = page['occurrences']
    assert item['id'] == target['id'] and page['next_cursor'] is None
    notifications = client.get('/api/notifications').json()['notifications']
    [notice] = [value for value in notifications if value['id'] == item['in_app_notification_id']]
    assert notice['payload']['occurrence_id'] == target['id']
    path = '/api/activity/' + target['id']
    assert client.get(path).json()['deliveries'] == []
    assert client.get(path + '/images').json()['images'] == []
    image_id = retain_image(client, target)
    [capture] = client.get(path + '/images').json()['images']
    assert capture['id'] == image_id and capture['available']
    image_path = path + '/' + capture['image_href']
    with Image.open(io.BytesIO(client.get(image_path).content)) as photo:
        photo.load()
        assert photo.format == 'WEBP' and photo.size == (16, 24)

    client.post('/api/access/users', json={'username': 'limited', 'display_name': 'Viewer',
        'role': 'member', 'password': 'password123'})
    assert client.post('/api/auth/login', json={'username': 'limited', 'password': 'password123',
        'device_label': 'test'}).status_code == 200
    assert client.get('/api/activity', params=query).json()['occurrences'] == []
    assert client.get(image_path).status_code == 404


def test_oldest_order_is_limited_to_a_bounded_first_occurrence_query(activity):
    client, simulated = activity
    query = {'objective_id': simulated['objective_id'], 'created_after': simulated['created_at'],
             'limit': 1, 'order': 'oldest'}
    for override in ({'objective_id': '*'}, {'objective_id': 'invalid id'}, {'objective_id': 'a' * 257},
                     {'limit': 2}, {'before': simulated['id']}, {'order': 'ascending'}):
        assert client.get('/api/activity', params={**query, **override}).status_code == 422
    for missing in ('objective_id', 'created_after', 'limit'):
        assert client.get('/api/activity', params={k: v for k, v in query.items() if k != missing}).status_code == 422


def test_event_images_require_scope_and_expire_with_occurrence(activity):
    client, document = activity
    identifier = retain_image(client, document)
    path = '/api/activity/' + document['id']
    page = client.get(path + '/images').json()
    assert len(page['images']) == 1 and page['images'][0]['id'] == identifier
    assert 'rel_path' not in page['images'][0]
    image_url = path + '/images/' + identifier
    assert client.get(image_url).headers['content-type'] == 'image/webp'
    assert client.get(path + '/images', params={'after': -1}).status_code == 422
    assert client.get(path + '/images', params={'limit': 121}).status_code == 422
    manager = client.app.state.pipeline_storage_manager
    rel = manager._conn.execute('SELECT rel_path FROM activity_image').fetchone()[0]
    assert client.get('/files/' + rel).status_code == 404
    assert client.request('DELETE', path, json={'expected_revision': document['revision']}).status_code == 200
    assert client.get(image_url).status_code == 410
    assert client.get(path + '/images').status_code == 410
    assert not (manager.files_dir / rel).exists()


def test_event_images_recheck_source_permissions(activity):
    client, document = activity
    identifier = retain_image(client, document)
    user = client.post('/api/access/users', json={'username': 'image-viewer', 'display_name': 'Viewer',
        'role': 'member', 'password': 'password123'}).json()
    assert client.post('/api/auth/login', json={'username': 'image-viewer', 'password': 'password123', 'device_label': 'test'}).status_code == 200
    path = '/api/activity/' + document['id']
    assert client.get(path + '/images').status_code == 404
    assert client.get(path + '/images/' + identifier).status_code == 404

    client.app.state.auth.store.upsert_grant(user_id=user['id'], action='core:camera:read',
        resource_type='core:camera', include=['front', 'garage'], exclude=[])
    assert client.get(path + '/images/' + identifier).status_code == 200
    client.app.state.auth.store.upsert_grant(user_id=user['id'], action='core:camera:read',
        resource_type='core:camera', include=['front'], exclude=[])
    assert client.get(path + '/images/' + identifier).status_code == 404


def test_event_image_expiration_is_enforced_before_the_next_maintenance_cycle(activity, monkeypatch):
    client, document = activity
    identifier = retain_image(client, document)
    path = '/api/activity/' + document['id'] + '/images/' + identifier
    assert client.get(path).status_code == 200
    monkeypatch.setattr('time.time', lambda: document['expires_at'])
    assert client.get(path).status_code == 410


def test_activity_api_exposes_persisted_history_and_controlled_relative_manifest(activity):
    client, result = activity
    response = client.get('/api/activity', params={'participant_id': 'entity-1', 'camera_id': 'front'})
    assert response.status_code == 200
    assert response.json()['occurrences'][0]['id'] == result['id']
    assert response.json()['coverage']['complete_day'] is False
    detail = client.get('/api/activity/' + result['id']).json()
    assert detail['permissions']['manage'] is True
    assert detail['revisions'][0]['kind'] == 'OPEN'
    assert detail['deliveries'][0]['status'] == 'confirmed' and detail['deliveries'][0]['simulated']
    manifest = client.get('/api/activity/' + result['id'] + '/manifest')
    assert manifest.headers['cache-control'] == 'private, no-store'
    assert manifest.json()['name'] == 'People in the garage'
    assert manifest.json()['coverage']['continuous_video'] is False
    reference = manifest.json()['evidence'][0]
    assert reference['uses'] == [result['id']] and reference['kind'] == 'observation_metadata'
    assert client.get(urljoin(str(manifest.request.url), reference['href'])).json()['id'] == 'open'
    assert urljoin('https://local.invalid/api/hassio_ingress/test/api/activity/id/manifest', reference['href']).startswith(
        'https://local.invalid/api/hassio_ingress/test/api/activity/id/evidence?')
    assert client.get('/api/activity/' + result['id'] + '/evidence', params={'evidence_id': '../../secret'}).status_code == 404


def test_retention_maintenance_failure_is_visible_without_exposing_internal_exception(activity):
    client, result = activity
    client.app.state.notifications.retention_error = 'occurrence_retention_unavailable'
    for path in ('/api/activity', '/api/activity/' + result['id'], '/api/activity/' + result['id'] + '/manifest'):
        response = client.get(path)
        assert response.status_code == 200
        assert response.json()['maintenance_error'] == 'occurrence_retention_unavailable'


def test_notification_updates_do_not_retransmit_the_activity_evidence_history(activity):
    import json
    client, document = activity
    history = client.app.state.notifications
    original = client.get('/api/notifications').json()['notifications'][0]
    for index in range(1, 31):
        client.portal.call(partial(history.record_occurrence, contribution(f'frame-{index}',
            lifecycle='UPDATE', observed_at=10 + index, frame_sequence=index + 1), retention_seconds=60.0))
    queue = history.broadcaster.subscribe()
    try:
        client.portal.call(partial(history.enrich_occurrence, enrichment(document['id'])))
        event = queue.get_nowait()
    finally:
        history.broadcaster.unsubscribe(queue)
    public = client.get('/api/notifications').json()['notifications'][0]
    for notification in (public, event['notification']):
        summary = notification['payload']['data']['occurrence']
        assert 'evidence' not in summary and 'enrichments' not in summary
        assert summary['participants'] == document['participants']
        assert summary['expires_at'] == document['expires_at']
        assert len(json.dumps(notification)) < len(json.dumps(original)) + 512
    detail = client.get('/api/activity/' + document['id']).json()['occurrence']
    assert len(detail['evidence']) == 31 and len(detail['enrichments']) == 1
    assert len(history.store.get(public['id']).payload['data']['occurrence']['evidence']) == 31


def test_renaming_labels_preserves_occurrence_evidence_links_and_delivery(activity):
    client, document = activity
    history = client.app.state.notifications
    path = '/api/activity/' + document['id']
    original = client.get(path + '/manifest').json()
    labels = {'title': 'Renamed activity', 'camera_name': 'Renamed front', 'source_name': 'Renamed source'}
    duplicate = client.portal.call(partial(history.record_occurrence, contribution(**labels), retention_seconds=60.0, request_notice=True))
    assert duplicate['id'] == document['id'] and duplicate['revision'] == document['revision']
    updated = client.portal.call(partial(history.record_occurrence, contribution('renamed', lifecycle='UPDATE',
        observed_at=11.0, frame_sequence=2, **labels), retention_seconds=60.0, request_notice=True))
    assert updated['id'] == document['id']
    manifest = client.get(path + '/manifest').json()
    assert manifest['name'] == labels['title'] and manifest['deliveries'] == original['deliveries']
    assert manifest['evidence'][0] == original['evidence'][0]
    assert 'Renamed front' in manifest['evidence'][1]['name']
    reference = original['evidence'][0]
    assert client.get(urljoin(str(client.base_url) + path + '/manifest', reference['href'])).json()['id'] == 'open'
    closed = contribution('renamed-close', evidence_id='renamed', lifecycle='CLOSE', observed_at=11.0, frame_sequence=2,
        **{**labels, 'camera_name': 'Another label'})
    final = client.portal.call(partial(history.record_occurrence, closed, retention_seconds=60.0, request_notice=True))
    assert final['status'] == 'CLOSE' and final['duration_seconds'] == 1
    assert final['evidence']['renamed']['camera_name'] == 'Renamed front'


def test_api_rechecks_all_cameras_for_counts_metadata_export_and_mutation(activity):
    client, result = activity
    user = client.post('/api/access/users', json={'username': 'limited', 'display_name': 'Limited',
        'role': 'member', 'password': 'password123'}).json()
    assert client.post(f"/api/access/users/{user['id']}/grants", json={'action': 'core:camera:read',
        'resource_type': 'core:camera', 'include': ['front'], 'exclude': []}).status_code == 200
    assert client.post('/api/auth/login', json={'username': 'limited', 'password': 'password123', 'device_label': 'test'}).status_code == 200
    assert client.get('/api/activity').json()['occurrences'] == []
    for suffix in ('', '/manifest', '/evidence?evidence_id=open'):
        assert client.get('/api/activity/' + result['id'] + suffix).status_code == 404
    assert client.get('/api/notifications/count').json()['total'] == 0
    response = client.request('DELETE', '/api/activity/' + result['id'], json={'expected_revision': 1})
    assert response.status_code == 403
    client.app.state.auth.store.upsert_grant(user_id=user['id'], action='core:camera:read',
        resource_type='core:camera', include=['front', 'garage'], exclude=[])
    visible = client.get('/api/activity/' + result['id'])
    assert visible.status_code == 200 and visible.json()['permissions']['manage'] is False
    client.app.state.auth.store.upsert_grant(user_id=user['id'], action='core:camera:read',
        resource_type='core:camera', include=['front', 'garage'], exclude=['garage'])
    assert client.get('/api/activity/' + result['id'] + '/manifest').status_code == 404


def test_delete_requires_current_revision_removes_derived_history_and_blocks_late_enrichment(activity):
    from toposync.runtime.notifications.occurrences import OccurrenceConflict
    client, result = activity
    path = '/api/activity/' + result['id']
    assert client.request('DELETE', path, json={'expected_revision': 99}).status_code == 409
    assert client.request('DELETE', path, json={'expected_revision': 1}).json()['external_messages_retracted'] is False
    assert client.get(path).status_code == 410
    assert client.get(path + '/manifest').status_code == 410
    assert client.get('/api/notifications').json()['notifications'] == []
    assert client.get('/api/activity').json()['occurrences'] == []
    with pytest.raises(OccurrenceConflict, match='unavailable'):
        client.portal.call(partial(client.app.state.services.call, 'occurrences.enrich', enrichment=enrichment(result['id'])))


def test_delete_purges_pending_delivery_and_embedding_cache(activity):
    from toposync_ext_ai.text_embeddings import TextHistorySearch
    client, result = activity
    runtime = client.app.state.notifications
    notification = runtime.list_sync()[0][0]
    search = TextHistorySearch(runtime, None)
    search.cache('synthetic-space', {notification['id']: ('hash', 'synthetic text')}, {notification['id']: [1.0, 0.0]})
    async def queue_pending():
        queue = runtime.broadcaster.subscribe()
        runtime.broadcaster.publish({'op': 'update', 'notification': notification})
        return queue
    queue = client.portal.call(queue_pending)
    assert queue.qsize() == 1
    assert client.request('DELETE', '/api/activity/' + result['id'], json={'expected_revision': 1}).status_code == 200
    assert queue.get_nowait() == {'op': 'invalidate', 'notification_id': notification['id'], 'occurrence_id': result['id']}
    assert queue.empty()
    assert runtime.store._conn.execute('SELECT count(*) FROM ai_notification_embedding').fetchone()[0] == 0
    client.portal.call(runtime.broadcaster.unsubscribe, queue)


def test_revoke_keeps_observed_facts_and_rejects_pending_enrichment(activity):
    from toposync.runtime.notifications.occurrences import OccurrenceConflict
    client, result = activity
    rich = client.portal.call(partial(client.app.state.services.call, 'occurrences.enrich', enrichment=enrichment(result['id'])))
    path = '/api/activity/' + result['id']
    response = client.post(path + '/revoke-enrichment', json={'expected_revision': rich['revision']})
    assert response.status_code == 200
    document = response.json()['occurrence']
    assert document['participants'] == result['participants'] and document['evidence'] == result['evidence']
    assert document['enrichments'] == [] and document['privacy_revision'] == 2
    with pytest.raises(OccurrenceConflict, match='privacy_changed'):
        client.portal.call(partial(client.app.state.services.call, 'occurrences.enrich',
            enrichment=enrichment(result['id'], message_id='pending')))


def test_activity_expiration_is_enforced_before_sweep(activity, monkeypatch):
    client, result = activity
    monkeypatch.setattr('time.time', lambda: result['expires_at'])
    # Notification reads cannot expose an expired projection even before a sweep runs.
    assert client.get('/api/notifications').json()['notifications'] == []
    assert client.get('/api/notifications/count').json()['total'] == 0
    assert client.get('/api/activity/' + result['id']).status_code == 410
    assert client.app.state.notifications.store._conn.execute('SELECT count(*) FROM notification').fetchone()[0] == 0


@pytest.mark.parametrize('query', [{'created_after': 10, 'created_before': 10},
    {'created_after': 'nan'}, {'camera_id': '*'}, {'limit': 0}])
def test_activity_rejects_invalid_queries(activity, query):
    client, _ = activity
    assert client.get('/api/activity', params=query).status_code == 422


def test_observed_queries_match_one_authorized_sample_not_configured_cameras_or_receipt_time(activity):
    client, result = activity
    query = {'observed_after': 10, 'observed_before': 11, 'clock_domain': 'fixture-shared-clock',
             'participant_id': 'entity-1', 'camera_id': 'front'}
    response = client.get('/api/activity', params=query)
    assert response.status_code == 200, response.text
    assert [item['id'] for item in response.json()['occurrences']] == [result['id']]
    assert response.json()['coverage']['time_filter'] == 'observed_at'
    assert response.json()['coverage']['matches'] == 'individual_observations'
    combined = client.get('/api/activity', params={**query, 'created_after': result['created_at'] - 1})
    assert combined.json()['coverage']['time_filter'] == 'recorded_and_observed_at'
    assert [item['id'] for item in combined.json()['occurrences']] == [result['id']]
    for changes in ({'observed_after': 9, 'observed_before': 10}, {'clock_domain': 'other-clock'}, {'camera_id': 'garage'}):
        assert client.get('/api/activity', params={**query, **changes}).json()['occurrences'] == []
    # Another participant's visit must not make a camera/participant/time conjunction true.
    later = contribution('second', participant_id='entity-2', member_id='visit-2',
                         camera_id='garage', source_id='garage-main', observed_at=12.0)
    client.portal.call(partial(client.app.state.notifications.record_occurrence, later, retention_seconds=60.0))
    assert client.get('/api/activity', params={**query, 'camera_id': 'garage', 'observed_before': 13}).json()['occurrences'] == []
    matched = client.get('/api/activity', params={**query, 'camera_id': 'garage', 'participant_id': 'entity-2', 'observed_before': 13})
    assert [item['id'] for item in matched.json()['occurrences']] == [result['id']]


@pytest.mark.parametrize('query', [{'observed_after': 10}, {'observed_before': 11},
    {'observed_after': 10, 'observed_before': 10, 'clock_domain': 'clock'},
    {'observed_after': 'nan', 'clock_domain': 'clock'}, {'clock_domain': '*'}])
def test_observed_interval_requires_a_comparable_clock_and_valid_bounds(activity, query):
    client, _ = activity
    assert client.get('/api/activity', params=query).status_code == 422


def test_manifest_retains_human_source_labels_under_the_same_scope_gate(activity):
    client, result = activity
    sample = contribution('labelled', camera_name='Frente', source_name='Principal')
    client.portal.call(partial(client.app.state.notifications.record_occurrence, sample, retention_seconds=60.0))
    response = client.get('/api/activity/' + result['id'] + '/manifest')
    entry = next(item for item in response.json()['evidence'] if item['id'] == 'labelled')
    assert entry['name'] == 'Frente · Principal · 10.0'
    assert entry['camera_id'] == 'front' and entry['source_id'] == 'front-main'


def test_capture_status_survives_failure_and_late_success(activity):
    client, legacy = activity
    runtime = client.app.state.notifications
    def create(episode, requested):
        return client.portal.call(partial(runtime.record_occurrence, contribution(episode_id=episode),
            retention_seconds=60, capture_requested=requested))

    def state(document):
        return client.get('/api/activity/' + document['id'] + '/images').json()['capture']['state']

    assert state(legacy) == 'unknown'
    assert state(create('text', False)) == 'text_only'
    target = create('photos', True)
    assert state(target) == 'pending'
    client.portal.call(partial(runtime.capture_failed, identifier=target['id']))
    assert state(target) == 'failed'
    value = contribution(episode_id='photos')
    from toposync.runtime.notifications.activity_media import CaptureSettings
    from test_activity_media import image_bytes
    client.portal.call(partial(runtime.capture_occurrence, identifier=target['id'],
        evidence=value.model_dump(mode='json'), blob=image_bytes(),
        metadata={'kind': 'rectangle'}, settings=CaptureSettings()))
    assert state(target) == 'available'


def test_locked_image_survives_restart_as_inaccessible_pending_cleanup(tmp_path, monkeypatch):
    from pathlib import Path

    from test_activity_media import image_bytes
    from toposync.runtime.notifications.activity_media import CaptureSettings

    data = tmp_path / "data"
    with _create_client(tmp_path, monkeypatch) as first:
        history = first.app.state.notifications
        value = contribution()
        item = history.occurrences.record(value, retention_seconds=60, now=1000).document
        image = history.activity_media.add(item, value.model_dump(mode="json"), image_bytes(),
            {"kind": "rectangle", "width": 16, "height": 24}, CaptureSettings(), now=1000)
    [file] = list(data.rglob("*.webp"))
    attempts = []
    original = Path.unlink

    def locked(path, *args, **kwargs):
        if path == file:
            attempts.append(path)
            raise PermissionError("private file path")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked)
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        runtime = client.app.state.notifications
        assert attempts == [file] and file.is_file()
        path = "/api/activity/" + item["id"]
        assert client.get(path).status_code == 410
        assert client.get(f"{path}/images/{image}").status_code == 410
        assert runtime.activity_media.read(item["id"], image, now=1001) is None
        for _ in range(2):
            response = client.get("/api/activity")
            assert response.json()["occurrences"] == []
            assert response.json()["maintenance_error"] == "occurrence_retention_unavailable"
            assert "private file path" not in response.text
        assert attempts == [file]
        monkeypatch.setattr(Path, "unlink", original)
        assert client.portal.call(runtime.expire_occurrences) == 0
        assert not file.exists()
        assert client.get("/api/activity").json()["maintenance_error"] is None


def test_activity_storage_failure_is_distinct_and_recovers_only_after_maintenance(activity, monkeypatch):
    import sqlite3

    client, item = activity
    history = client.app.state.notifications

    def corrupt(**kwargs):
        raise sqlite3.DatabaseError("private database details")

    with monkeypatch.context() as patch:
        patch.setattr(history.occurrences, "expire", corrupt)
        for path in ("/api/activity", "/api/activity/" + item["id"]):
            response = client.get(path)
            assert response.status_code == 503
            assert "occurrence_storage_unavailable" in response.text
            assert "private database details" not in response.text
    assert client.get("/api/activity").status_code == 503
    client.portal.call(history.expire_occurrences)
    assert client.get("/api/activity").json()["maintenance_error"] is None


def test_evidence_map_requires_same_composition_revision_and_current_access(activity, monkeypatch):
    from fastapi import HTTPException
    from toposync.runtime.config_store import composition_revision

    client, _ = activity
    state = client.app.state
    composition = client.portal.call(partial(state.config_store.create_composition, name="Courtyard"))
    revision = composition_revision(composition)
    observation = contribution("point", episode_id="mapped", coordinate_reference=composition.id,
                               mapping_revision=revision)
    document = client.portal.call(partial(state.notifications.record_occurrence, observation, retention_seconds=60))
    path = f"/api/activity/{document['id']}/evidence"
    assert client.get(path + "/other/map").status_code == 404
    mapped = client.get(path + "/point/map")
    assert mapped.status_code == 200, mapped.text
    assert mapped.headers["cache-control"] == "private, no-store"
    assert mapped.json() == {"composition_id": composition.id, "map_revision": revision, "elements": [],
                             "position": [1.0, 2.0]}
    original = state.auth.authorize
    checks = 0

    def revoke(**kwargs):
        nonlocal checks
        if kwargs["action"] == "core:compositions:read":
            checks += 1
            if checks == 2:
                raise HTTPException(403, "Access revoked")
        return original(**kwargs)

    with monkeypatch.context() as restriction:
        restriction.setattr(state.auth, "authorize", revoke)
        assert client.get(path + "/point/map").status_code == 403
    client.portal.call(partial(state.config_store.rename_composition, composition.id, name="Changed"))
    assert client.get(path + "/point/map").status_code == 409
    client.portal.call(state.config_store.delete_composition, composition.id)
    assert client.get(path + "/point/map").status_code == 404
