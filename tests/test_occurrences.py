import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import ValidationError

from toposync.runtime.notifications.occurrences import Contribution, Enrichment, OccurrenceConflict, OccurrenceStore
from toposync.runtime.notifications.runtime import NotificationsRuntime


@pytest.fixture(autouse=True)
def synthetic_clock(monkeypatch):
    monkeypatch.setattr('time.time', lambda: 1000.0)


def contribution(message='open', **changes):
    return Contribution.model_validate({
        'message_id': message, 'objective_id': 'presence-garage', 'episode_id': 'group-episode',
        'title': 'People in the garage', 'kind': 'presence',
        'scope': {'camera_ids': ['front', 'garage'], 'area_ids': ['garage-area']},
        'participant_id': 'entity-1', 'member_id': 'visit-1', 'category': 'person',
        'camera_id': 'front', 'source_id': 'front-main', 'lifecycle': 'OPEN', 'observed_at': 10.0,
        'clock_domain': 'fixture-shared-clock', 'evidence_id': message,
        'capture_instance': 'fixture-capture', 'capture_generation': 1, 'frame_sequence': 1,
        'position': [1.0, 2.0], 'coordinate_reference': 'fixture-metres', 'mapping_revision': 'fixture-map-1', **changes,
    })


def test_external_recording_references_are_durable_scoped_and_immutable(tmp_path):
    async def scenario():
        runtime = NotificationsRuntime(data_dir=tmp_path)
        reference = {'provider': 'com.example.recorder', 'connection_id': 'server',
                     'resource_id': 'wide', 'timestamp': 999.0, 'time_basis': 'source_publication'}
        original = contribution(recording_references=[reference])
        document = await runtime.record_occurrence(original, retention_seconds=60.0)
        duplicate = await runtime.record_occurrence(original, retention_seconds=60.0)
        assert duplicate['revision'] == document['revision']
        # Labels and ordinary updates do not reinterpret an already retained capture.
        await runtime.record_occurrence(contribution('update', evidence_id='open', lifecycle='UPDATE'), retention_seconds=60.0)
        await runtime.record_occurrence(contribution('remap', evidence_id='open', lifecycle='UPDATE',
            recording_references=[{**reference, 'resource_id': 'another'}]), retention_seconds=60.0)
        await runtime.record_occurrence(contribution('close', lifecycle='CLOSE', observed_at=12.0,
            camera_id='garage', source_id='zoom', recording_references=[{**reference, 'resource_id': 'zoom', 'timestamp': 1000.0}]),
            retention_seconds=60.0)
        saved = NotificationsRuntime(data_dir=tmp_path)
        readback = await saved.get_occurrence(document['id'], read_filter=lambda _: True)
        evidence = readback['evidence']
        assert evidence['open']['recording_references'] == [reference]
        assert evidence['open']['camera_id'] == 'front'
        assert evidence['close']['source_id'] == 'zoom'
        assert evidence['close']['recording_references'][0]['resource_id'] == 'zoom'
        assert await saved.get_occurrence(document['id'], read_filter=lambda _: False) is None
        await saved.erase_occurrence(document['id'], expected_revision=readback['revision'])
        assert await saved.get_occurrence(document['id'], read_filter=lambda _: True) == {
            'id': document['id'], 'status': 'deleted',
        }
    asyncio.run(scenario())


def test_external_recording_references_reject_unbounded_or_untyped_data():
    reference = {'provider': 'com.example.recorder', 'connection_id': 'server',
                 'resource_id': 'wide', 'timestamp': 999.0, 'time_basis': 'source_publication'}
    for references in ([{**reference, 'url': 'https://user:secret@recorder'}],
                       [{**reference, 'timestamp': float('nan')}],
                       [{**reference, 'time_basis': 'guessed'}], [reference] * 9):
        with pytest.raises(ValidationError):
            contribution(recording_references=references)


def enrichment(identifier, **changes):
    return Enrichment.model_validate({
        'message_id': 'late-result', 'occurrence_id': identifier,
        'evidence_id': 'open', 'observed_at': 10.0, 'participant_id': 'entity-1',
        'privacy_revision': 1, 'kind': 'context', 'text': 'A parcel is visible.', **changes,
    })


def record(store, value=None, **kwargs):
    return store.record(value or contribution(), retention_seconds=60.0, now=1000.0, **kwargs)


def test_pause_preserves_episode_and_notice_without_claiming_continuous_duration(tmp_path):
    async def scenario():
        runtime = NotificationsRuntime(data_dir=tmp_path)
        value = contribution()
        key = dict(objective_id=value.objective_id, kind=value.kind, scope=value.scope)
        first = await runtime.register_occurrence_recorder(**key)
        second = await runtime.register_occurrence_recorder(**key)
        document = await runtime.record_occurrence(value, retention_seconds=60.0, request_notice=True)
        identifier = document["id"]
        def get():
            return runtime.occurrences.get(identifier, read_filter=lambda _: True)

        await runtime.unregister_occurrence_recorder(token=first)
        assert get()["observation_state"] == "observing"
        await runtime.unregister_occurrence_recorder(token=second)
        interrupted = get()
        assert interrupted["status"] == "OPEN" and interrupted["observation_state"] == "interrupted"
        assert interrupted["duration_status"] == "interrupted" and interrupted["duration_seconds"] is None
        assert interrupted["ended_at"] is None and interrupted["last_observed_at"] == 10
        assert interrupted["coverage"]["gaps"] and not interrupted["members"]["visit-1"]["closed"]
        resumed = await runtime.register_occurrence_recorder(**key)
        assert get() == interrupted
        await runtime.record_occurrence(value, retention_seconds=60.0)
        assert get() == interrupted
        await runtime.record_occurrence(contribution('replayed', lifecycle='UPDATE', observed_at=12.0, replay=True), retention_seconds=60.0)
        assert get()["observation_state"] == "interrupted"
        await runtime.record_occurrence(contribution('fresh', lifecycle='UPDATE', observed_at=15.0), retention_seconds=60.0)
        assert get()["observation_state"] == "observing" and get()["duration_seconds"] is None
        await runtime.record_occurrence(contribution('close', lifecycle='CLOSE', observed_at=16.0), retention_seconds=60.0)
        closed = get()
        assert closed["status"] == "CLOSE" and closed["ended_at"] == 16
        await runtime.unregister_occurrence_recorder(token=resumed)
        assert get() == closed
        assert len(runtime.occurrences.deliveries(identifier)) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize('terminal', ['deleted', 'expired'])
def test_interruption_preserves_terminal_privacy_and_other_scopes(tmp_path, terminal):
    store = NotificationsRuntime(data_dir=tmp_path).occurrences
    value = contribution()
    identifier = record(store).document['id']
    other = record(store, contribution('other', episode_id='other', scope={'camera_ids': ['front']})).document
    store.erase(identifier, expected_revision=1, reason=terminal)
    assert store.interrupt(value.objective_id, value.kind, value.scope) == []
    assert store.get(identifier, read_filter=lambda _: True)['status'] == terminal
    assert store.get(other['id'], read_filter=lambda _: True) == other
    with pytest.raises(OccurrenceConflict, match='occurrence_unavailable'):
        record(store, contribution('late', lifecycle='UPDATE', observed_at=15.0))


def test_failed_interruption_publication_does_not_leave_a_live_recorder(tmp_path, monkeypatch):
    async def scenario():
        runtime = NotificationsRuntime(data_dir=tmp_path)
        value = contribution()
        key = dict(objective_id=value.objective_id, kind=value.kind, scope=value.scope)
        token = await runtime.register_occurrence_recorder(**key)
        first = await runtime.record_occurrence(value, retention_seconds=60.0)
        publish = runtime._publish_occurrence
        async def fail(*args, **kwargs):
            raise RuntimeError('publication failed')
        monkeypatch.setattr(runtime, '_publish_occurrence', fail)
        with pytest.raises(RuntimeError, match='publication failed'):
            await runtime.unregister_occurrence_recorder(token=token)
        assert not runtime._occurrence_recorders
        monkeypatch.setattr(runtime, '_publish_occurrence', publish)
        token = await runtime.register_occurrence_recorder(**key)
        await runtime.record_occurrence(contribution('resume', lifecycle='UPDATE', observed_at=15.0), retention_seconds=60.0)
        await runtime.unregister_occurrence_recorder(token=token)
        result = runtime.occurrences.get(first['id'], read_filter=lambda _: True)
        assert result['observation_state'] == 'interrupted'
        assert not runtime._occurrence_recorders
    asyncio.run(scenario())


@pytest.mark.parametrize('category', ['person', 'car'])
def test_independent_participants_two_cameras_one_occurrence_and_one_simulated_notice(tmp_path, category):
    runtime = NotificationsRuntime(data_dir=tmp_path)
    async def scenario():
        async def send(value):
            return await runtime.record_occurrence(value.model_copy(update={'category': category}), retention_seconds=60.0, request_notice=True, now=1000.0)
        first = await send(contribution())
        second = await send(contribution('second', participant_id='entity-2', member_id='visit-2'))
        camera = await send(contribution('garage', camera_id='garage', source_id='garage-main',
            member_id='visit-1b', observed_at=12.0))
        assert first['id'] == second['id'] == camera['id']
        assert set(camera['participants']) == {'entity-1', 'entity-2'}
        assert all(item['category'] == category for item in camera['participants'].values())
        assert len(runtime.occurrences.deliveries(first['id'])) == 1
        assert runtime.occurrences.deliveries(first['id'])[0]['status'] == 'confirmed'
        assert runtime.occurrences.deliveries(first['id'])[0]['simulated'] is True
        for member in ['visit-1', 'visit-1b', 'visit-2']:
            closed = await send(contribution('close-' + member, member_id=member,
                participant_id='entity-2' if member == 'visit-2' else 'entity-1',
                lifecycle='CLOSE', observed_at=15.0, reason='left_scope'))
        assert closed['status'] == 'CLOSE' and closed['close_reason'] == 'left_scope'
        notifications, _ = runtime.list_sync()
        assert len(notifications) == 1 and notifications[0]['payload']['occurrence_id'] == first['id']
        assert len(list(tmp_path.rglob('*.sqlite3'))) == 1
    asyncio.run(scenario())


def test_overlapping_objectives_keep_distinct_effects_and_replay_is_idempotent(tmp_path):
    store = NotificationsRuntime(data_dir=tmp_path).occurrences
    first = record(store, request_notice=True)
    other = record(store, contribution(objective_id='person-near-pool'), request_notice=True)
    assert first.document['id'] != other.document['id']
    repeated = record(store, contribution(replay=True), request_notice=True)
    assert not repeated.changed and repeated.requested_delivery is None
    assert len(store.deliveries(first.document['id'])) == len(store.deliveries(other.document['id'])) == 1
    replay_only = record(store, contribution(episode_id='recorded-episode', replay=True), request_notice=True)
    assert store.deliveries(replay_only.document['id']) == []


def test_late_admission_is_explicit_atomic_and_cannot_bypass_expiry(tmp_path):
    store = NotificationsRuntime(data_dir=tmp_path).occurrences
    value = contribution(lifecycle='UPDATE', started_at=1.0, observed_at=10.0)
    for changes in ({}, {'admit_live_update': True, 'replay': True}):
        replay = changes.get('replay', False)
        with pytest.raises(OccurrenceConflict, match='requires_open'):
            record(store, value.model_copy(update={'replay': replay}),
                   admit_live_update=changes.get('admit_live_update', False))
    first = record(store, value, admit_live_update=True)
    assert first.document['admitted_at'] == 10
    assert not record(store, value, admit_live_update=True).changed
    with pytest.raises(OccurrenceConflict, match='message_changed'):
        record(store, value.model_copy(update={'observed_at': 11.0}), admit_live_update=True)
    with pytest.raises(OccurrenceConflict, match='unavailable'):
        store.record(value, retention_seconds=60.0, admit_live_update=True, now=1060.0)


def test_late_enrichment_after_close_preserves_observed_time_and_does_not_repeat_notice(tmp_path):
    runtime = NotificationsRuntime(data_dir=tmp_path)
    async def scenario():
        first = await runtime.record_occurrence(contribution(), retention_seconds=60.0, request_notice=True, now=1000.0)
        closed = await runtime.record_occurrence(contribution('close', lifecycle='CLOSE', observed_at=12.0),
            retention_seconds=60.0, request_notice=True, now=1002.0)
        result = await runtime.enrich_occurrence(enrichment(first['id']), now=1010.0)
        repeated = await runtime.enrich_occurrence(enrichment(first['id']), now=1011.0)
        for field in ('status', 'started_at', 'last_observed_at', 'ended_at', 'duration_seconds', 'evidence', 'expires_at'):
            assert result[field] == closed[field]
        assert result['revision'] == closed['revision'] + 1 == repeated['revision']
        assert len(runtime.occurrences.deliveries(first['id'])) == 1
        original = runtime.store.list()[0][0]
        assert original.payload['status'] == 'closed'
        assert original.payload['data']['occurrence']['enrichments'][0]['observed_at'] == 10.0
        ignored = await runtime.record_occurrence(contribution('stale-update', lifecycle='UPDATE', observed_at=99.0),
            retention_seconds=60.0, request_notice=True, now=1012.0)
        assert ignored['revision'] == result['revision']
    asyncio.run(scenario())


def test_fast_path_finishes_before_slow_enrichment(tmp_path):
    runtime = NotificationsRuntime(data_dir=tmp_path)
    async def scenario():
        release = asyncio.Event()
        identifier = OccurrenceStore.identifier('presence-garage', 'group-episode')
        async def slow():
            await release.wait()
            return await runtime.enrich_occurrence(enrichment(identifier), now=1005.0)
        task = asyncio.create_task(slow())
        first = await asyncio.wait_for(runtime.record_occurrence(contribution(),
            retention_seconds=60.0, request_notice=True, now=1000.0), timeout=1)
        assert not task.done()
        assert runtime.occurrences.deliveries(first['id'])[0]['status'] == 'confirmed'
        release.set()
        assert (await task)['revision'] == 2
    asyncio.run(scenario())


@pytest.mark.parametrize('lifecycle', ['OPEN', 'UPDATE'])
def test_in_app_notice_waits_for_publication_and_survives_concurrent_revisions(tmp_path, lifecycle):
    runtime = NotificationsRuntime(data_dir=tmp_path)
    store = runtime.occurrences
    first = record(store, contribution(lifecycle=lifecycle), show_in_app=True, admit_live_update=True)
    identifier = first.document['id']
    assert first.requested_delivery is None
    assert first.document['show_in_app'] is True
    [pending], _ = store.list(read_filter=lambda _: True, in_app_only=True)
    assert pending['id'] == identifier and pending['in_app_notification_id'] is None
    notification, operation = store.publish(identifier)
    assert operation == 'insert' and notification.priority_bucket == 'medium'
    assert notification.dedupe_key == 'occurrence:' + identifier

    def update(index):
        record(store, contribution(f'update-{index}', frame_sequence=index, lifecycle='UPDATE', observed_at=10 + index))
        return store.publish(identifier)

    with ThreadPoolExecutor(max_workers=4) as executor:
        revisions = list(executor.map(update, range(2, 10)))
    assert all(item.id == notification.id and operation in {'update', 'unchanged'}
               for item, operation in revisions)
    restored = NotificationsRuntime(data_dir=tmp_path)
    assert restored.occurrences.recover() == 1
    restored.occurrences.publish(identifier)
    [visible], _ = restored.list_sync()
    assert visible['id'] == notification.id
    assert visible['payload']['occurrence_revision'] == 10
    assert visible['payload']['status'] == 'closed'
    assert restored.occurrences.deliveries(identifier) == []
    [linked], _ = restored.occurrences.list(read_filter=lambda _: True, in_app_only=True)
    assert linked['in_app_notification_id'] == notification.id
    [restricted], _ = restored.occurrences.list(read_filter=lambda row: row.get('source') != 'occurrences')
    assert restricted['in_app_notification_id'] is None


def test_live_notice_does_not_reclassify_legacy_or_replayed_occurrences(tmp_path):
    runtime = NotificationsRuntime(data_dir=tmp_path)
    store = runtime.occurrences
    for episode in ('silent', 'simulated', 'replay'):
        first = record(store, contribution(episode_id=episode, replay=episode == 'replay'),
                       show_in_app=episode == 'replay', request_notice=episode == 'simulated')
        updated = record(store, contribution('new-frame', episode_id=episode, lifecycle='UPDATE',
                         observed_at=12.0, frame_sequence=2), show_in_app=True)
        assert 'show_in_app' not in updated.document
        notification, _ = store.publish(first.document['id'])
        assert notification.priority_bucket == ('medium' if episode == 'simulated' else 'silent')
    assert store.list(read_filter=lambda _: True, in_app_only=True) == ([], None)
    with pytest.raises(ValueError):
        record(store, show_in_app=True, request_notice=True)


def test_first_in_app_occurrence_applies_scope_and_filters_before_stable_order(tmp_path):
    store = NotificationsRuntime(data_dir=tmp_path).occurrences
    def create(episode, created, **changes):
        event = contribution(episode_id=episode, **changes)
        return store.record(event, retention_seconds=60, show_in_app=True, now=created).document['id']

    create('old', 990)
    create('other', 991, objective_id='different')
    create('restricted', 992, scope={'camera_ids': ['front', 'private']})
    expected = sorted([create('tie-one', 993), create('tie-two', 993)])
    latest = create('latest', 994)
    filters = dict(read_filter=lambda doc: 'private' not in doc['access_scope']['camera_ids'],
                   objective_id='presence-garage', in_app_only=True, limit=1, created_after=991)
    [first], cursor = store.list(**filters, order='oldest')
    assert cursor is None and first['id'] == expected[0]
    [newest], cursor = store.list(**filters)
    assert newest['id'] == cursor == latest
    [second], cursor = store.list(**filters, before=cursor)
    assert second['id'] == cursor == expected[1]
    [last], cursor = store.list(**filters, before=cursor)
    assert last['id'] == expected[0] and cursor is None


def test_concurrent_duplicate_records_request_only_one_effect(tmp_path):
    store = NotificationsRuntime(data_dir=tmp_path).occurrences
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(lambda _: record(store, request_notice=True), range(8)))
    assert sum(result.changed for result in results) == 1
    assert sum(result.requested_delivery is not None for result in results) == 1
    assert len(store.revisions(results[0].document['id'])) == 1


def test_restart_retains_identifiers_closes_at_last_observation_and_does_not_retry_unknown_delivery(tmp_path):
    runtime = NotificationsRuntime(data_dir=tmp_path)
    first = record(runtime.occurrences, request_notice=True)
    restored = NotificationsRuntime(data_dir=tmp_path).occurrences
    assert restored.recover(now=1010.0) == 1
    document = restored.get(first.document['id'], read_filter=lambda _: True, now=1010.0)
    assert document['status'] == 'CLOSE' and document['ended_at'] == 10.0
    assert document['duration_seconds'] == 0 and document['close_reason'] == 'runtime_restart'
    assert restored.deliveries(document['id'])[0]['status'] == 'unknown'
    assert not record(restored, request_notice=True).changed
    with pytest.raises(OccurrenceConflict, match='already_resolved'):
        restored.finish_delivery(first.requested_delivery, 'confirmed')


@pytest.mark.parametrize('status', ['confirmed', 'failed', 'unknown'])
def test_delivery_resolution_is_final_and_idempotent(tmp_path, status):
    store = NotificationsRuntime(data_dir=tmp_path).occurrences
    first = record(store, request_notice=True)
    receipt = store.finish_delivery(first.requested_delivery, status, reason='synthetic', now=1001.0)
    assert receipt == store.finish_delivery(first.requested_delivery, status, reason='synthetic', now=1002.0)
    with pytest.raises(OccurrenceConflict, match='already_resolved'):
        store.finish_delivery(first.requested_delivery, 'failed' if status == 'confirmed' else 'confirmed')


def test_enrichment_revocation_and_event_expiry_remove_projection_and_block_late_results(tmp_path):
    runtime = NotificationsRuntime(data_dir=tmp_path)
    store = runtime.occurrences
    first = record(store)
    rich = store.enrich(enrichment(first.document['id']), now=1002.0)
    store.publish(first.document['id'], now=1002.0)
    revoked = store.revoke_enrichment(first.document['id'], expected_revision=rich.document['revision'], now=1003.0)
    assert revoked.document['enrichments'] == [] and revoked.document['privacy_revision'] == 2
    assert runtime.store.list()[0] == []
    with pytest.raises(OccurrenceConflict, match='privacy_changed'):
        store.enrich(enrichment(first.document['id'], message_id='late-queued'), now=1004.0)
    store.publish(first.document['id'], now=1004.0)
    assert store.get(first.document['id'], read_filter=lambda _: True, now=1060.0)['status'] == 'expired'
    assert len(store.expire(now=1060.0)) == 1
    assert runtime.store.list()[0] == []
    tombstone = json.loads(runtime.store._conn.execute('SELECT document_json FROM occurrence').fetchone()[0])
    assert 'participants' not in tombstone and 'enrichments' not in tombstone and 'evidence' not in tombstone
    assert tombstone['created_at'] == tombstone['expires_at'] == 1060.0
    assert store.publish(first.document['id'], now=1061.0) is None
    with pytest.raises(OccurrenceConflict, match='unavailable'):
        record(store)


def test_read_scope_precedes_limit_and_queries_by_place_participant_and_time(tmp_path):
    store = NotificationsRuntime(data_dir=tmp_path).occurrences
    permitted = record(store).document
    record(store, contribution(objective_id='private', scope={'camera_ids': ['back']}, camera_id='back'))
    def read(document):
        return 'back' not in document['access_scope']['camera_ids']

    documents, cursor = store.list(read_filter=read, limit=1, now=1001.0, camera_id='front', participant_id='entity-1', created_after=999.0, created_before=1001.0)
    assert [item['id'] for item in documents] == [permitted['id']] and cursor is None
    assert store.list(read_filter=read, area_id='elsewhere', now=1001.0)[0] == []


def test_transaction_rolls_back_event_receipt_and_revision_on_full_disk(tmp_path):
    runtime = NotificationsRuntime(data_dir=tmp_path)
    runtime.store._conn.execute("CREATE TRIGGER synthetic_full_disk BEFORE INSERT ON occurrence_revision BEGIN SELECT RAISE(ABORT, 'database or disk is full'); END")
    with pytest.raises(sqlite3.DatabaseError, match='disk is full'):
        record(runtime.occurrences, request_notice=True)
    for table in ('occurrence', 'occurrence_revision', 'occurrence_delivery', 'occurrence_message', 'notification'):
        assert runtime.store._conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0


@pytest.mark.parametrize('change', [{'camera_id': 'outside'}, {'observed_at': float('nan')},
    {'position': [float('inf'), 0]}, {'position': [1, 2], 'coordinate_reference': None}])
def test_invalid_provenance_is_rejected(change):
    with pytest.raises(ValidationError):
        contribution(**change)


def test_evidence_changes_and_incompatible_clocks_do_not_invent_duration(tmp_path):
    store = NotificationsRuntime(data_dir=tmp_path).occurrences
    first = record(store)
    with pytest.raises(OccurrenceConflict, match='message_changed'):
        record(store, contribution(observed_at=20.0))
    with pytest.raises(OccurrenceConflict, match='evidence_changed'):
        record(store, contribution('other', evidence_id='open', observed_at=20.0))
    changed = record(store, contribution('clock', lifecycle='UPDATE', clock_domain='unrelated-clock', observed_at=999.0))
    assert changed.document['duration_seconds'] is None
    assert changed.document['duration_status'] == 'incomparable_clocks'
    assert len(store.revisions(first.document['id'])) == 2


def test_recognition_arrival_is_revisioned_without_copying_private_names(tmp_path):
    store = NotificationsRuntime(data_dir=tmp_path).occurrences
    first = record(store)
    with pytest.raises(ValidationError, match='names are not copied'):
        enrichment(first.document['id'], kind='recognition', text='Private name')
    reviewed = store.enrich(enrichment(first.document['id'], kind='recognition', text=None), now=1005.0)
    assert reviewed.document['revision'] == 2
    assert reviewed.document['enrichments'][0]['kind'] == 'recognition'
    assert reviewed.document['enrichments'][0]['text'] is None
    assert reviewed.document['participants']['entity-1']['recognition_status'] == 'unknown'


def test_record_only_is_activity_without_notification_or_delivery(tmp_path):
    runtime = NotificationsRuntime(data_dir=tmp_path)
    async def scenario():
        queue = runtime.broadcaster.subscribe()
        document = await runtime.record_occurrence(contribution(), retention_seconds=60.0, now=1000.0)
        assert runtime.list_sync()[0] == []
        assert runtime.occurrences.deliveries(document['id']) == []
        assert runtime.occurrences.list(read_filter=lambda _: True, now=1001.0)[0][0]['id'] == document['id']
        assert queue.empty()
        runtime.broadcaster.unsubscribe(queue)
    asyncio.run(scenario())


def test_periodic_retention_expires_without_read_and_awaits_pending_purge_on_stop(tmp_path, monkeypatch):
    runtime = NotificationsRuntime(data_dir=tmp_path)
    async def scenario():
        first = await runtime.record_occurrence(contribution(), retention_seconds=60, request_notice=True, now=1000)
        started, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def purge(identifier):
            calls.append(identifier)
            started.set()
            await release.wait()
        runtime.invalidate_occurrence_derivatives = purge
        original_sleep = asyncio.sleep
        delays = []
        async def advance(seconds):
            delays.append(seconds)
            assert seconds == 60
            await original_sleep(0)
        monkeypatch.setattr(asyncio, 'sleep', advance)
        monkeypatch.setattr('time.time', lambda: 1061)
        task = asyncio.create_task(runtime.maintain_occurrences())
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        await original_sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert calls == [first['id']] and delays == [60]
        assert runtime.store.list()[0] == []
        assert runtime.occurrences.get(first['id'], read_filter=lambda _: True)['status'] == 'expired'
    asyncio.run(scenario())


def test_retention_failure_waits_for_next_interval_instead_of_retrying_in_a_loop(tmp_path, monkeypatch):
    runtime = NotificationsRuntime(data_dir=tmp_path)
    async def scenario():
        waiting = asyncio.Event()
        delays, calls = [], []
        original_sleep = asyncio.sleep
        async def advance(seconds):
            delays.append(seconds)
            if len(delays) == 2:
                waiting.set()
                await asyncio.Event().wait()
            await original_sleep(0)
        async def fail():
            calls.append(1)
            raise OSError('synthetic storage failure')
        monkeypatch.setattr(asyncio, 'sleep', advance)
        monkeypatch.setattr(runtime, 'expire_occurrences', fail)
        task = asyncio.create_task(runtime.maintain_occurrences())
        await asyncio.wait_for(waiting.wait(), 1)
        assert delays == [60, 60] and calls == [1]
        assert runtime.retention_error == 'occurrence_retention_unavailable'
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scenario())


def test_revocation_scrubs_projection_without_new_notification_time_unread_or_notice(tmp_path, monkeypatch):
    from toposync_ext_ai.text_embeddings import TextHistorySearch
    runtime = NotificationsRuntime(data_dir=tmp_path)
    async def scenario():
        first = await runtime.record_occurrence(contribution(), retention_seconds=60.0, request_notice=True, now=1000.0)
        rich = await runtime.enrich_occurrence(enrichment(first['id']), now=1005.0)
        original = runtime.list_sync()[0][0]
        await runtime.mark_all_viewed()
        search = TextHistorySearch(runtime, None)
        search.cache('synthetic', {original['id']: ('hash', 'private context')}, {original['id']: [1.0, 0.0]})
        queue = runtime.broadcaster.subscribe()
        runtime.broadcaster.publish({'op': 'update', 'notification': original})
        monkeypatch.setattr('time.time', lambda: 1006.0)
        await runtime.revoke_occurrence_enrichment(first['id'], expected_revision=rich['revision'])
        current = runtime.list_sync()[0][0]
        assert current['id'] == original['id'] and current['createdAt'] == original['createdAt']
        assert current['updatedAt'] != original['updatedAt']
        assert current['payload']['event'] == original['payload']['event']
        assert 'enrichments' not in current['payload']['data']['occurrence']
        assert runtime.occurrences.get(first['id'], read_filter=lambda _: True)['enrichments'] == []
        assert runtime.count_summary_sync()['unread_total'] == 0
        assert len(runtime.occurrences.deliveries(first['id'])) == 1
        assert runtime.store._conn.execute('SELECT count(*) FROM ai_notification_embedding').fetchone()[0] == 0
        assert queue.get_nowait() == {'op': 'invalidate', 'notification_id': original['id'], 'occurrence_id': first['id']}
        event = queue.get_nowait()
        assert queue.empty() and event['op'] == 'update' and event['notification']['id'] == original['id']
        assert 'enrichments' not in event['notification']['payload']['data']['occurrence']
        runtime.broadcaster.unsubscribe(queue)
    asyncio.run(scenario())


def test_upgraded_recorder_finishes_legacy_scope_without_retroactive_place_proof(tmp_path):
    runtime = NotificationsRuntime(data_dir=tmp_path)
    first = contribution()
    occurrence = runtime.occurrences.record(first, retention_seconds=60).document
    upgraded = first.scope.model_copy(update={"place_fingerprint": "a" * 64})
    replay = first.model_copy(update={"scope": upgraded})
    assert runtime.occurrences.record(replay, retention_seconds=60).document == occurrence
    assert runtime.occurrences.interrupt(first.objective_id, first.kind, upgraded) == [occurrence["id"]]
    close = contribution("closed", scope=upgraded, lifecycle="CLOSE", observed_at=12)
    finished = runtime.occurrences.record(close, retention_seconds=60).document
    assert finished["status"] == "CLOSE" and "place_fingerprint" not in finished["scope"]


def _near_capacity(store, *, evidence=1, messages=1):
    document = store.record(contribution(), retention_seconds=60, request_notice=True).document
    identifier = document["id"]
    with store._transaction() as connection:
        # Avoid thousands of cumulative rewrites of the same large JSON document.
        document["evidence"].update({f"sample-{i}": document["evidence"]["open"] for i in range(1, evidence)})
        connection.execute("UPDATE occurrence SET document_json=? WHERE id=?", (json.dumps(document), identifier))
        connection.executemany("INSERT INTO occurrence_message VALUES (?, ?, ?)",
                               ((f"receipt-{i}", identifier, "digest") for i in range(1, messages)))
    return identifier


def _receipts(store, identifier):
    return store.notifications._conn.execute(
        "SELECT count(*) FROM occurrence_message WHERE occurrence_id = ?", (identifier,)).fetchone()[0]


def test_evidence_limit_keeps_references_and_allows_last_member_to_close(tmp_path):
    store = NotificationsRuntime(data_dir=tmp_path).occurrences
    identifier = _near_capacity(store, evidence=2047)

    def send(key, **kwargs):
        return store.record(contribution(key, **kwargs), retention_seconds=60, request_notice=True)

    more = dict(member_id="second", participant_id="person-2")
    full = send("last", **more)
    assert len(full.document["evidence"]) == 2048
    assert not full.document["coverage"]["gaps"]
    missing = send("extra", lifecycle="UPDATE", observed_at=12)
    assert missing.changed and not missing.sample_admitted
    assert missing.document["coverage"]["samples_truncated"] and missing.document["coverage"]["gaps"]
    assert missing.document["duration_seconds"] is None
    assert not send("extra-2", lifecycle="UPDATE", observed_at=13).changed
    assert not send("extra", lifecycle="UPDATE", observed_at=12).changed
    with pytest.raises(OccurrenceConflict, match="message_changed"):
        send("extra", lifecycle="UPDATE", observed_at=13)
    partial = send("close1", lifecycle="CLOSE", observed_at=14)
    assert partial.document["status"] == "UPDATE" and partial.document["members"]["visit-1"]["closed"]
    final = send("close2", lifecycle="CLOSE", observed_at=16, reason="left", **more)
    assert final.document["status"] == "CLOSE" and final.document["ended_at"] == 16
    assert final.document["duration_seconds"] is None and final.document["close_reason"] == "left"
    assert final.document["evidence"] == full.document["evidence"]
    assert len(store.deliveries(identifier)) == 1
    assert store.notifications._conn.execute(
        "SELECT count(*) FROM occurrence_revision WHERE evidence_id IS NOT NULL AND revision > ?",
        (full.document["revision"],)).fetchone()[0] == 0
    assert store.recover() == 0
    assert store.get(identifier, read_filter=lambda _: True) == final.document


def test_receipt_limit_reserves_only_first_admission_and_valid_close(tmp_path):
    store = NotificationsRuntime(data_dir=tmp_path).occurrences
    identifier = _near_capacity(store, messages=4095)

    def send(key, **kwargs):
        return store.record(contribution(key, **kwargs), retention_seconds=60)

    assert send("last", lifecycle="UPDATE").changed
    assert _receipts(store, identifier) == 4096
    assert send("extra", lifecycle="UPDATE").document["coverage"]["samples_truncated"]
    assert _receipts(store, identifier) == 4096
    with pytest.raises(OccurrenceConflict, match="scope_changed"):
        send("invalid", lifecycle="CLOSE", scope={"camera_ids": ["front"]})
    with pytest.raises(OccurrenceConflict, match="member_missing"):
        send("other", lifecycle="CLOSE", member_id="second")
    assert _receipts(store, identifier) == 4096
    assert send("second", member_id="second").changed
    assert _receipts(store, identifier) == 4097
    assert not send("second", member_id="second").changed
    assert not send("second-open", member_id="second").changed
    assert send("close", lifecycle="CLOSE").changed
    assert not send("late", lifecycle="UPDATE").changed
    assert _receipts(store, identifier) == 4098
    with ThreadPoolExecutor(4) as pool:
        changes = list(pool.map(lambda _: send("end", lifecycle="CLOSE", member_id="second",
            clock_domain="other", reason="done"), range(8)))
    assert sum(change.changed for change in changes) == 1
    document = changes[0].document
    assert document["status"] == "CLOSE" and document["close_reason"] == "done"
    assert document["duration_status"] == "incomparable_clocks" and document["ended_at"] is None
    assert _receipts(store, identifier) == 4099
    with pytest.raises(OccurrenceConflict, match="message_changed"):
        send("end", lifecycle="CLOSE", member_id="second", clock_domain="other", reason="different")
    assert not send("later", lifecycle="CLOSE").changed
    assert _receipts(store, identifier) == 4099


def test_receipt_reserve_is_bounded_and_enrichments_cannot_take_close_slots(tmp_path):
    store = NotificationsRuntime(data_dir=tmp_path).occurrences
    identifier = _near_capacity(store, messages=4096)
    assert not store.enrich(enrichment(identifier)).changed
    assert _receipts(store, identifier) == 4096
    for index in range(1, 512):
        record(store, contribution(f"join-{index}", member_id=f"visit-{index + 1}"))
    with pytest.raises(OccurrenceConflict, match="member_capacity"):
        record(store, contribution("overflow", member_id="overflow"))
    for index in range(512):
        final = record(store, contribution(f"close-{index}", member_id=f"visit-{index + 1}", lifecycle="CLOSE"))
    assert final.document["status"] == "CLOSE"
    # The first member was already admitted within the regular budget.
    assert _receipts(store, identifier) == 4096 + 511 + 512
    assert not record(store, contribution("late", lifecycle="CLOSE")).changed
    assert _receipts(store, identifier) < 5120


def test_truncation_preserves_interruptions_and_divergent_evidence_conflicts(tmp_path):
    store = NotificationsRuntime(data_dir=tmp_path).occurrences
    store.maximum_evidence = 1
    first = record(store)
    value = contribution()
    store.interrupt(value.objective_id, value.kind, value.scope)
    with pytest.raises(OccurrenceConflict, match="evidence_changed"):
        record(store, contribution("conflict", lifecycle="UPDATE", evidence_id="open", observed_at=20))
    closed = record(store, contribution("end", lifecycle="CLOSE", observed_at=21))
    assert closed.document["status"] == "CLOSE" and closed.document["ended_at"] == 21
    assert closed.document["duration_status"] == "interrupted"
    assert closed.document["duration_seconds"] is None
    assert closed.document["coverage"]["samples_truncated"] and closed.document["evidence"] == first.document["evidence"]
