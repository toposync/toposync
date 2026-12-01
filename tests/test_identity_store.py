from __future__ import annotations

import pytest

from toposync_ext_vision.identity.contracts import IdentityEvidence, RecognitionPolicy
from toposync_ext_vision.identity.store import (
    IdentityCapacityError,
    IdentityConflict,
    IdentityStore,
)


def evidence(
    event="visit-one",
    *,
    vector=None,
    species="person",
    capture=None,
    quality=True,
    observed_at=1.0,
):
    return IdentityEvidence(
        species=species,
        occurrence_id=event,
        source_id="camera:source",
        camera_id="camera",
        capture_id=capture if capture is not None else f"frame-{event}",
        observed_at=observed_at,
        embedding_space="test:weights:preprocessing:v1",
        vector=tuple(vector or [1.0] + [0.0] * 15),
        quality=0.9 if quality else 0.1,
        reference_eligible=quality,
        region=(0.1, 0.1, 0.8, 0.8),
    )


def policy(species="person", automatic=True):
    # Vetores sintéticos verificam regras; estes limites não calibram modelos reais.
    return RecognitionPolicy(
        species=species,
        embedding_space="test:weights:preprocessing:v1",
        acceptance_similarity=0.9,
        suggestion_similarity=0.7,
        competitor_margin=0.1,
        clustering_similarity=0.9,
        calibration_revision="synthetic-contract-test",
        calibrated_without_illumination_metadata=True,
        automatic_enabled=automatic,
    )


@pytest.fixture
def store(tmp_path):
    value = IdentityStore(tmp_path, scope="installation:authorized-camera")
    yield value
    value.close()


def curate(store, action, values, key=None):
    return store.curate(
        action=action,
        values=values,
        actor="test-user",
        request_key=key or f"operation:{store.revision}",
        expected_revision=store.revision,
    )


def enroll(store, *, name="Ana", event="enrollment", vector=None, species="person"):
    sample = evidence(event, vector=vector, species=species)
    decision = store.observe(sample, policy(species))
    identity_id = curate(store, "create", {"name": name, "species": species})["identity_id"]
    assigned = curate(
        store,
        "assign",
        {
            "observation_ids": [decision.observation_id],
            "identity_id": identity_id,
            "use_as_reference": True,
        },
    )
    return identity_id, sample, assigned


def test_same_capture_cannot_suggest_or_name_another_subject(store):
    first = evidence("left-dog", species="dog", capture="same", observed_at=4)
    other = first.model_copy(update={"occurrence_id": "right-dog", "region": (0.55, 0.1, 0.91, 0.8)})
    # Sibling packets from a legacy raw frame can have different local receipt times.
    other = other.model_copy(update={"observed_at": 4.01})
    source = store.observe(first, None)
    owner = curate(store, "identify", {
        "name": "Bo", "species": "dog", "observation_ids": [source.observation_id],
        "use_as_reference": True,
    })["identity_id"]
    result = store.observe(other, policy("dog"))
    assert result.status == "unknown" and not result.candidate_ids
    for change in ({"camera_id": "other-camera"}, {"source_id": "other-source"},
                   {"capture_id": "later"}):
        query = other.model_copy(update={**change, "occurrence_id": str(change)})
        assert store.observe(query, policy("dog")).identity_id == owner
    # A second retained photo from the same reference visit still supplies independent evidence.
    alternate = first.model_copy(update={"capture_id": "following", "observed_at": 6.0, "quality": 0.8})
    photo = store.observe(alternate, None)
    curate(store, "assign", {"identity_id": owner, "observation_ids": [photo.observation_id], "use_as_reference": True})
    assert store._rank(store._connection, other)[0] == [(owner, 1.0)]


def test_two_tracks_on_the_same_capture_cannot_form_a_review_group(store):
    first = evidence("left-cat", species="cat", capture="same")
    second = first.model_copy(update={"occurrence_id": "right-cat", "region": (0.7, 0.1, 0.95, 0.7)})
    later = first.model_copy(update={"occurrence_id": "later-cat", "capture_id": "later", "observed_at": 2})
    ids = [store.observe(sample, policy("cat")).observation_id for sample in (first, second, later)]
    # Previously persisted proposals must be checked too.
    with store._transaction() as connection:
        connection.execute("UPDATE observation SET cluster_id='old-group'")
    groups = store.cluster_unknowns(policy("cat"))["clusters"]
    assert sorted(len(group["observation_ids"]) for group in groups) == [1, 2]
    assert not any(set(ids[:2]).issubset(group["observation_ids"]) for group in groups)


def test_card_name_and_access_are_read_from_one_snapshot(store, tmp_path):
    visit = store.observe(evidence("card-visit"), policy())
    owner = curate(store, "identify", {
        "name": "Before", "species": "person", "observation_ids": [visit.observation_id],
    })["identity_id"]
    other = IdentityStore(tmp_path, scope=store.scope)
    checked = []

    def authorize(cameras):
        checked.append(cameras)
        if len(checked) == 1:
            curate(other, "rename", {"identity_id": owner, "name": "After"})

    try:
        assert store.occurrence_summary("card-visit", authorize_cameras=authorize)["name"] == "Before"
        assert len(checked) == 2
        assert store.occurrence_summary("card-visit", authorize_cameras=checked.append)["name"] == "After"
    finally:
        other.close()


def test_independent_visit_uses_human_reference_but_never_teaches_itself(store):
    identity_id, _, _ = enroll(store)
    decision = store.observe(evidence("new-visit"), policy())
    assert decision.status == "recognized"
    assert decision.identity_id == identity_id
    assert decision.provenance == "automatic"
    assert store.list_identities()[0]["references"] == 1
    assert not store.observations()[0]["reference"]
    assert "identity_id" not in decision.packet_summary()
    assert "candidate_ids" not in decision.packet_summary()


def test_one_identity_gallery_rejects_unknown_and_separates_insufficient_quality(store):
    enroll(store)
    unknown = store.observe(evidence("unknown", vector=[0, 1] + [0] * 14), policy())
    assert unknown.status == "unknown" and unknown.identity_id is None
    bad = store.observe(evidence("unobservable", quality=False), policy())
    assert bad.status == "unobservable"
    assert bad.identity_id is None


def test_uncalibrated_policy_only_suggests_and_ambiguous_competitors_abstain(store):
    identity_id, _, _ = enroll(store)
    proposed = store.observe(evidence("suggestion"), policy(automatic=False))
    assert proposed.status == "suggested" and proposed.identity_id is None
    assert proposed.candidate_ids == (identity_id,)
    enroll(store, name="Outra pessoa", event="enrollment-two")
    ambiguous = store.observe(evidence("ambiguous"), policy())
    assert ambiguous.status == "suggested" and len(ambiguous.candidate_ids) == 2


def test_species_spaces_and_scopes_never_mix(store, tmp_path):
    enroll(store)
    assert store.observe(evidence("cat", species="cat"), policy("cat")).status == "unknown"
    incompatible = evidence("incompatible").model_copy(update={"embedding_space": "another-space"})
    with pytest.raises(ValueError, match="incompatible"):
        store.observe(incompatible, policy())
    with_other_scope = IdentityStore(tmp_path, scope="another-installation")
    try:
        assert with_other_scope.observe(evidence("new"), policy()).status == "unknown"
    finally:
        with_other_scope.close()


def test_replay_and_parallel_branch_do_not_duplicate_observations(store):
    sample = evidence()
    first = store.observe(sample, policy())
    assert store.observe(sample, policy()) == first
    assert len(store.observations()) == 1
    assert store.revision == 0


def test_feedback_is_atomic_versioned_and_idempotent(store):
    created = curate(store, "create", {"name": "Ana", "species": "person"}, key="create-once")
    replay = store.curate(
        action="create",
        values={"name": "Ana", "species": "person"},
        actor="test-user",
        request_key="create-once",
        expected_revision=0,
    )
    assert replay == created
    with pytest.raises(IdentityConflict, match="idempotency"):
        curate(store, "create", {"name": "Bruna", "species": "person"}, key="create-once")
    with pytest.raises(IdentityConflict, match="revision"):
        store.curate(
            action="rename",
            values={"identity_id": created["identity_id"], "name": "Bruna"},
            actor="test-user",
            request_key="stale",
            expected_revision=0,
        )
    assert store.list_identities()[0]["name"] == "Ana"


def test_batch_validation_rolls_back_all_assignments(store):
    identity_id, _, _ = enroll(store)
    before = store.observations()
    with pytest.raises(IdentityConflict):
        curate(
            store,
            "assign",
            {"identity_id": identity_id, "observation_ids": [before[0]["id"], "does-not-exist"]},
        )
    assert store.observations() == before


def test_bad_image_can_be_named_without_becoming_reference(store):
    sample = store.observe(evidence(quality=False), policy())
    identity_id = curate(store, "create", {"name": "Ana", "species": "person"})["identity_id"]
    curate(
        store,
        "assign",
        {
            "identity_id": identity_id,
            "observation_ids": [sample.observation_id],
            "use_as_reference": True,
        },
    )
    assert store.decision(sample.occurrence_id).provenance == "human"
    assert store.list_identities()[0]["references"] == 0
    with pytest.raises(IdentityConflict, match="eligible"):
        curate(store, "reference", {"observation_ids": [sample.observation_id], "enabled": True})


def test_manual_correction_survives_future_frames_without_automatic_reference_promotion(store):
    first_id, sample, _ = enroll(store)
    second_id = curate(store, "create", {"name": "Bruno", "species": "person"})["identity_id"]
    correction = curate(
        store,
        "assign",
        {
            "identity_id": second_id,
            "observation_ids": [sample.observation_id(store.scope)],
            "use_as_reference": True,
        },
    )
    assert store.decision(sample.occurrence_id).identity_id == second_id
    assert (
        next(item for item in store.list_identities() if item["id"] == first_id)["references"] == 0
    )
    new_frame = sample.model_copy(update={"capture_id": "frame-two", "observed_at": 2.0})
    assert store.observe(new_frame, policy()).identity_id == second_id
    assert (
        next(item for item in store.list_identities() if item["id"] == second_id)["references"] == 1
    )
    store.undo(correction["operation_id"], expected_revision=store.revision)
    assert store.decision(sample.occurrence_id).identity_id == first_id
    assert len(store.observations()) == 2
    assert all(item["identity_id"] == first_id for item in store.observations())
    assert sum(item["reference"] for item in store.observations()) == 1


@pytest.mark.parametrize(("automatic", "with_peer"), [(False, False), (False, True), (True, False), (True, True)])
def test_undo_new_profile_retracts_later_predictions_and_keeps_captures(store, tmp_path, automatic, with_peer):
    peer = None
    if with_peer:
        peer, _, _ = enroll(store, name="Bo", vector=[0.8, 0.6] + [0.0] * 14, species="dog")
    correction = store.observe(evidence("corrected", species="dog"), policy("dog"))
    operation = curate(store, "identify", {
        "species": "dog", "name": "Sunny", "observation_ids": [correction.observation_id],
        "use_as_reference": True, "photos_only": True,
    })
    from io import BytesIO
    from PIL import Image

    photo = BytesIO()
    Image.new("RGB", (32, 32), (72, 80, 99)).save(photo, format="JPEG")
    sample = evidence("later-visit", species="dog")
    recognition = policy("dog", automatic=automatic)
    later = store.observe(sample, recognition, crop=photo.getvalue())
    retained = store.image(later.observation_id)
    assert retained
    store.close_occurrence("later-visit")
    removed = operation["identity_id"]
    assert later.candidate_ids[0] == removed
    assert (later.identity_id == removed) == automatic
    store.undo(operation["operation_id"], expected_revision=store.revision)
    reopened = IdentityStore(tmp_path, scope=store.scope)
    try:
        current = reopened.decision("later-visit")
        assert current.status == ("suggested" if with_peer else "unknown")
        assert current.identity_id is None and current.candidate_ids == ((peer,) if with_peer else ())
        assert current.revision > later.revision and current.observation_id == later.observation_id
        assert reopened.occurrence_summary("later-visit", authorize_cameras=lambda _: None) == {"name": None, "closed": True}
        assert reopened.image(later.observation_id) == retained
        assert reopened.observe(sample, recognition) == current
        photos = reopened.occurrence_details("later-visit")["observations"]
        assert [p["id"] for p in photos] == [later.observation_id]
        assert photos[0]["identity_id"] is None and not photos[0]["confirmed"] and not photos[0]["reference"]
        assert {p["id"] for p in reopened.list_identities()} == ({peer} if with_peer else set())
    finally:
        reopened.close()


def test_consecutive_profile_undos_change_the_revision_of_each_remaining_list(store):
    operations = []
    for name in ("Bo", "Sunny"):
        photo = store.observe(evidence(name, species="dog"), None)
        operations.append(curate(store, "identify", {
            "species": "dog", "name": name, "observation_ids": [photo.observation_id], "use_as_reference": True,
        }))
    first, second = (item["identity_id"] for item in operations)
    decision = store.observe(evidence("separate-visit", species="dog"), policy("dog", automatic=False))
    assert set(decision.candidate_ids) == {first, second}
    for op, remaining in zip(reversed(operations), [(first,), ()], strict=True):
        store.undo(op["operation_id"], expected_revision=store.revision)
        after = store.decision("separate-visit")
        assert after.candidate_ids == remaining and after.identity_id is None
        assert after.revision > decision.revision and after.gallery_revision == decision.gallery_revision
        decision = after


def test_merge_and_undo_restore_associations_after_restart(tmp_path):
    directory = tmp_path / "gallery"
    store = IdentityStore(directory, scope="scope")
    first, _, _ = enroll(store, event="first")
    second, _, _ = enroll(store, name="Bruna", event="second", vector=[0, 1] + [0] * 14)
    merged = curate(store, "merge", {"source_id": first, "target_id": second})
    assert len(store.list_identities()) == 1
    assert store.decision("first").identity_id == second
    store.close()
    store = IdentityStore(directory, scope="scope")
    try:
        store.undo(merged["operation_id"], expected_revision=store.revision)
        assert len(store.list_identities()) == 2
        assert store.decision("first").identity_id == first
        assert store.decision("second").identity_id == second
    finally:
        store.close()


def test_undo_never_overwrites_later_human_edit(store):
    identity_id, _, operation = enroll(store)
    curate(store, "rename", {"identity_id": identity_id, "name": "Nome corrigido"})
    with pytest.raises(IdentityConflict, match="later edits"):
        store.undo(operation["operation_id"], expected_revision=store.revision)
    assert store.list_identities()[0]["name"] == "Nome corrigido"


def test_delete_clears_references_decisions_history_and_invalidates_inflight_result(store):
    identity_id, _, _ = enroll(store)
    gallery_revision = store.revision
    assert store.observe(evidence("recognized-visit"), policy()).identity_id == identity_id
    store.delete_identity(identity_id, expected_revision=gallery_revision)
    assert store.list_identities() == []
    assert store.observations() == []
    assert store.decision("recognized-visit").status == "unknown"
    assert store.decision("recognized-visit").observation_id is None
    with pytest.raises(IdentityConflict, match="inference"):
        store.observe(evidence("late-result"), policy(), expected_gallery_revision=gallery_revision)
    assert store.observe(evidence("fresh"), policy()).status == "unknown"


@pytest.mark.parametrize("automatic", [False, True])
def test_deleting_secondary_candidate_preserves_visit_after_restart(tmp_path, automatic):
    store = IdentityStore(tmp_path, scope="test")
    try:
        leader, _, _ = enroll(store)
        secondary, _, _ = enroll(store, name="Bruna", event="second", vector=[0.8, 0.6] + [0] * 14)
        sample = evidence("separate-visit")
        recognition = policy(automatic=automatic)
        before = store.observe(sample, recognition)
        assert before.candidate_ids == (leader, secondary)
        store.close_occurrence(sample.occurrence_id)
        store.delete_identity(secondary, expected_revision=store.revision)
    finally:
        store.close()
    reopened = IdentityStore(tmp_path, scope="test")
    try:
        after = reopened.decision(sample.occurrence_id)
        assert after.candidate_ids == (leader,)
        assert after.identity_id == (leader if automatic else None)
        assert after.status == before.status
        assert after.observation_id == before.observation_id
        assert after.revision > before.revision
        assert reopened.observe(sample, recognition) == after
        assert reopened.observe(evidence("new-visit"), policy()).identity_id == leader
    finally:
        reopened.close()


def test_encrypted_evidence_and_missing_key_fail_closed(tmp_path):
    store = IdentityStore(tmp_path, scope="private")
    from io import BytesIO
    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (32, 32), (17, 98, 41)).save(buffer, format="JPEG")
    secret = buffer.getvalue()
    result = store.observe(evidence(), policy(), crop=secret)
    retained = store.image(result.observation_id)
    assert Image.open(BytesIO(retained)).size == (32, 32)
    second = store.observe(evidence(capture="vector-only", observed_at=2.0), policy())
    observations = store.occurrence_details("visit-one")["observations"]
    assert {item["id"]: item["has_image"] for item in observations} == {
        result.observation_id: True, second.observation_id: False,
    }
    directory = store.directory
    store.close()
    raw = (directory / "gallery.sqlite3").read_bytes()
    assert secret not in raw
    assert b'"vector"' not in raw
    (directory / "gallery.key").unlink()
    with pytest.raises(IdentityConflict, match="key is missing"):
        IdentityStore(tmp_path, scope="private")


def test_late_packets_and_closed_occurrences_never_reopen(store):
    first = store.observe(evidence(observed_at=4.0), policy())
    older = evidence(capture="older", observed_at=2.0)
    assert store.observe(older, policy()) == first
    store.close_occurrence(first.occurrence_id)
    assert store.observe(evidence(capture="late", observed_at=5.0), policy()) == first
    assert len(store.observations()) == 1


def test_capacity_is_explicit_and_preserves_previous_state(tmp_path):
    store = IdentityStore(tmp_path, scope="limited", max_observations=1)
    try:
        store.observe(evidence(), policy())
        with pytest.raises(IdentityCapacityError):
            store.observe(evidence("second"), policy())
        assert len(store.observations()) == 1
    finally:
        store.close()


def test_no_incompatible_or_nonfinite_embeddings_are_accepted():
    from pydantic import ValidationError

    for vector in ([float("nan")] * 16, [0.0] * 16, [float("inf")] * 16, [1, 2]):
        with pytest.raises(ValidationError):
            evidence(vector=vector)


def test_unknown_clusters_do_not_bridge_incompatible_endpoints(store):
    import math

    vectors = [
        [math.cos(math.radians(angle)), math.sin(math.radians(angle))] + [0] * 14
        for angle in (0, 20, 40)
    ]
    for index, vector in enumerate(vectors):
        store.observe(evidence(f"unknown-{index}", vector=vector), policy())
    clustering = policy().model_copy(update={"clustering_similarity": math.cos(math.radians(30))})
    first = store.cluster_unknowns(clustering)
    assert sorted(len(group["observation_ids"]) for group in first["clusters"]) == [1, 2]
    assert store.cluster_unknowns(clustering) == first
    assert store.list_identities() == []
    assert all(not item["reference"] for item in store.observations())


def test_human_split_is_atomic_and_undo_restores_cluster(store):
    samples = [evidence(f"unknown-{index}") for index in range(3)]
    for sample in samples:
        store.observe(sample, policy())
    cluster = store.cluster_unknowns(policy())["clusters"][0]
    moved = curate(
        store,
        "identify",
        {
            "name": "Ana",
            "species": "person",
            "observation_ids": cluster["observation_ids"][:2],
            "use_as_reference": True,
        },
    )
    identity_id = moved["identity_id"]
    assert len(store.observations(identity_id=identity_id)) == 2
    assert store.list_identities()[0]["references"] == 2
    store.undo(moved["operation_id"], expected_revision=store.revision)
    assert store.list_identities() == []
    assert {item["cluster_id"] for item in store.observations()} == {cluster["id"]}


def test_repeated_occlusion_does_not_extend_automatic_identity_forever(store):
    enroll(store)
    assert store.observe(evidence("occluded", observed_at=10), policy()).status == "recognized"
    for timestamp in (12, 16, 19):
        decision = store.observe(
            evidence(
                "occluded", capture=f"frame-{timestamp}", observed_at=timestamp, quality=False
            ),
            policy(),
        )
        assert decision.status == "recognized" and decision.provenance == "continuity"
    expired = store.observe(
        evidence("occluded", capture="frame-expired", observed_at=21, quality=False), policy()
    )
    assert expired.status == "unobservable" and expired.identity_id is None


def test_uncalibrated_evidence_is_curatable_but_never_automatically_named(store):
    sample = evidence("without-profile")
    decision = store.observe(sample, None)
    assert decision.status == "unavailable" and decision.reason == "calibration_required"
    assert decision.identity_id is None
    result = curate(
        store,
        "identify",
        {
            "name": "Ana",
            "species": "person",
            "observation_ids": [decision.observation_id],
            "use_as_reference": True,
        },
    )
    assert store.decision(sample.occurrence_id).identity_id == result["identity_id"]
    assert store.observe(evidence("independent-without-profile"), None).identity_id is None


def test_close_before_first_evidence_is_a_persistent_tombstone(tmp_path):
    store = IdentityStore(tmp_path, scope="scope")
    store.close_occurrence("late")
    store.close()
    store = IdentityStore(tmp_path, scope="scope")
    try:
        result = store.observe(evidence("late"), policy())
        assert result.reason == "occurrence_closed"
        assert not store.observations()
        assert store.occurrence_details("late") is None
    finally:
        store.close()


@pytest.mark.parametrize(("automatic", "reject_leader"), [(False, True), (True, True), (True, False)])
def test_reject_one_candidate_preserves_other_choices_on_closed_visit(store, tmp_path, automatic, reject_leader):
    leader, _, _ = enroll(store)
    other, _, _ = enroll(store, name="Bruno", event="other-reference", vector=[.8, .6] + [0] * 14)
    initial = store.observe(evidence("visit"), policy(automatic=automatic))
    assert initial.candidate_ids == (leader, other)
    store.close_occurrence("visit")
    rejected, remaining = (leader, other) if reject_leader else (other, leader)
    operation = curate(store, "reject", {"identity_id": rejected, "observation_ids": [initial.observation_id]})
    reopened = IdentityStore(tmp_path, scope="installation:authorized-camera")
    try:
        current = reopened.decision("visit")
        assert current.candidate_ids == (remaining,)
        if automatic and not reject_leader:
            assert (current.identity_id, current.status, current.provenance) == (leader, "recognized", "automatic")
        else:
            assert current.status == "suggested" and current.identity_id is None
        assert reopened.occurrence_details("visit")["closed"]
        reopened.undo(operation["operation_id"], expected_revision=reopened.revision)
        assert reopened.decision("visit").candidate_ids == initial.candidate_ids
        assert reopened.decision("visit").identity_id == initial.identity_id
    finally:
        reopened.close()


@pytest.mark.parametrize("reject_leader", [False, True])
def test_rejection_filters_choices_without_making_the_other_dog_a_visual_match(store, reject_leader):
    first, _, _ = enroll(store, species="dog")
    second, _, _ = enroll(store, species="dog", name="Bento", event="other-dog", vector=[.96, .28] + [0] * 14)
    recognition = policy("dog")
    initial = store.observe(evidence("visit", species="dog"), recognition)
    assert initial.status == "suggested" and initial.candidate_ids == (first, second)
    rejected, remaining = (first, second) if reject_leader else (second, first)
    curate(store, "reject", {"identity_id": rejected, "observation_ids": [initial.observation_id]})

    repeated = store.observe(evidence("visit", species="dog", capture="same-view", observed_at=2), recognition)
    assert repeated.candidate_ids == (remaining,)
    assert repeated.status == "suggested" and repeated.identity_id is None

    direction = [.8, .6] if reject_leader else [.96, -.28]
    clearer = store.observe(evidence("visit", species="dog", capture="clearer", observed_at=3,
                                     vector=direction + [0] * 14), recognition)
    assert clearer.status == "recognized" and clearer.identity_id == remaining


def test_undo_rejection_keeps_expired_decision_and_original_photo_attributions(store):
    leader, _, _ = enroll(store)
    other, _, _ = enroll(store, name="Bruno", event="B", vector=[.8, .6] + [0] * 14)
    unrecognized = store.observe(evidence("visit", vector=[0, 0, 1] + [0] * 13), policy())
    initial = store.observe(evidence("visit", capture="next", observed_at=2), policy())
    assert initial.identity_id == leader and unrecognized.identity_id is None
    curate(store, "create", {"name": "Outro", "species": "person"})
    assert initial.gallery_revision < store.revision
    op = curate(store, "reject", {"observation_ids": [initial.observation_id], "identity_id": other})
    store.undo(op["operation_id"], expected_revision=store.revision)
    restored = store.decision("visit")
    assert restored.gallery_revision == initial.gallery_revision
    observations = {r["id"]: r["identity_id"] for r in store.occurrence_details("visit")["observations"]}
    assert observations == {initial.observation_id: leader, unrecognized.observation_id: None}


def test_undo_rejection_conflicts_with_new_candidate_evidence(store):
    leader, _, _ = enroll(store)
    enroll(store, name="Bruno", event="B", vector=[.8, .6] + [0] * 14)
    third, _, _ = enroll(store, name="C", event="C", vector=[0, 0, 1] + [0] * 13)
    initial = store.observe(evidence("visit"), policy(automatic=False))
    op = curate(store, "reject", {"observation_ids": [initial.observation_id], "identity_id": leader})
    latest = store.observe(evidence("visit", capture="new", observed_at=2, vector=[0, 0, 1] + [0] * 13), policy(automatic=False))
    assert latest.candidate_ids == (third,)
    with pytest.raises(IdentityConflict):
        store.undo(op["operation_id"], expected_revision=store.revision)
    assert store.decision("visit") == latest


def test_withdrawn_suggestion_requires_manual_choice(store):
    identity, _, _ = enroll(store)
    initial = store.observe(evidence("visit"), policy(automatic=False))
    assert initial.candidate_ids == (identity,)
    values = {"observation_ids": [initial.observation_id], "identity_id": identity}
    revision = store.revision
    store.no_evidence("visit", observed_at=2, status="unobservable", reason="original_frame_required")
    store.close_occurrence("visit")
    assert store.revision == revision
    with pytest.raises(IdentityConflict):
        curate(store, "identify", {**values, "require_current_suggestion": True})
    assert store.revision == revision and store.decision("visit").identity_id is None
    curate(store, "identify", values)
    assert store.decision("visit").provenance == "human"


def test_negative_candidate_feedback_allows_a_different_identity(store):
    first, _, _ = enroll(store)
    second, _, _ = enroll(store, name="Bruno", event="other-reference", vector=[0, 1] + [0] * 14)
    initial = store.observe(evidence("visit"), policy(automatic=False))
    curate(store, "reject", {"identity_id": first, "observation_ids": [initial.observation_id]})
    next_frame = store.observe(
        evidence("visit", capture="next", vector=[0, 1] + [0] * 14, observed_at=2), policy()
    )
    assert next_frame.identity_id == second and next_frame.provenance == "automatic"


@pytest.mark.parametrize("expired", [False, True])
def test_merge_and_undo_preserve_eligibility_of_automatic_decisions(store, expired):
    source, _, _ = enroll(store, name="Bo", species="dog")
    target, _, _ = enroll(store, name="Sunny", species="dog", event="other",
                          vector=[0, 1] + [0] * 14)
    recognition = policy("dog")
    store.register_policy(recognition)
    initial = store.observe(evidence("visit", species="dog"), recognition)
    assert initial.identity_id == source
    if expired:
        curate(store, "create", {"name": "Another dog", "species": "dog"})

    def assert_consumer(expected_identity):
        current = store.decision("visit")
        assert current.identity_id == expected_identity and current.provenance == "automatic"
        consumed = store.validated_decision(
            "visit", decision_revision=current.revision, observed_at=1, max_age_seconds=2
        )
        if expired:
            assert consumed is None
            assert current.gallery_revision == initial.gallery_revision
        else:
            assert consumed == current

    assert_consumer(source)
    operation = curate(store, "merge", {"source_id": source, "target_id": target})
    assert_consumer(target)
    store.undo(operation["operation_id"], expected_revision=store.revision)
    assert_consumer(source)


def test_suggestions_follow_profile_merges_and_undo_after_restart(store, tmp_path):
    source, _, _ = enroll(store, name="Bo", species="dog")
    middle, _, _ = enroll(store, name="Sunny", species="dog", event="other",
                          vector=[0.8, 0.6] + [0] * 14)
    target, _, _ = enroll(store, name="Major", species="dog", event="third",
                          vector=[0, 1] + [0] * 14)
    sample = evidence("unassigned", species="dog")
    recognition = policy("dog", automatic=False)
    initial = store.observe(sample, recognition)
    store.close_occurrence(sample.occurrence_id)
    assert initial.candidate_ids == (source, middle)
    first = curate(store, "merge", {"source_id": source, "target_id": middle})
    second = curate(store, "merge", {"source_id": middle, "target_id": target})
    reopened = IdentityStore(tmp_path, scope=store.scope)
    try:
        for expected, operation in [((target,), second), ((middle,), first), ((source, middle), None)]:
            current = reopened.decision(sample.occurrence_id)
            assert current.candidate_ids == expected
            assert current.status == "suggested" and current.identity_id is None
            assert current.gallery_revision == initial.gallery_revision
            assert reopened.observe(sample, recognition) == current
            if operation:
                reopened.undo(operation["operation_id"], expected_revision=reopened.revision)
    finally:
        reopened.close()


@pytest.mark.parametrize("reject_source", [False, True])
@pytest.mark.parametrize("automatic", [False, True])
def test_merge_honors_rejected_alias_without_promoting_another_candidate(store, reject_source, automatic):
    first, _, _ = enroll(store)
    second, _, _ = enroll(store, name="Bruno", event="B", vector=[0.8, 0.6] + [0] * 14)
    initial = store.observe(evidence("visit"), policy(automatic=automatic))
    assert initial.candidate_ids == (first, second)
    curate(store, "reject", {"identity_id": second, "observation_ids": [initial.observation_id]})
    before = store.decision("visit")
    source, target = (second, first) if reject_source else (first, second)
    merge = curate(store, "merge", {"source_id": source, "target_id": target})
    current = store.decision("visit")
    assert current.status == "unknown" and not current.candidate_ids and current.identity_id is None
    assert store.occurrence_details("visit")["observations"][0]["identity_id"] is None
    with pytest.raises(IdentityConflict, match="suggestion changed"):
        curate(store, "identify", {"identity_id": target, "observation_ids": [initial.observation_id],
                                   "require_current_suggestion": True})
    store.undo(merge["operation_id"], expected_revision=store.revision)
    restored = store.decision("visit")
    assert (restored.status, restored.candidate_ids, restored.identity_id) == (
        before.status, before.candidate_ids, before.identity_id
    )


def test_merge_preserves_automatic_provenance_and_can_be_undone(store):
    first, _, _ = enroll(store)
    second, _, _ = enroll(store, name="Bruno", event="other-reference", vector=[0, 1] + [0] * 14)
    assert store.observe(evidence("visit"), policy()).identity_id == first
    operation = curate(store, "merge", {"source_id": first, "target_id": second})
    assert store.decision("visit").identity_id == second
    assert store.decision("visit").provenance == "automatic"
    store.undo(operation["operation_id"], expected_revision=store.revision)
    assert store.decision("visit").identity_id == first


def test_photo_free_diagnostic_is_bounded_and_recoverable(tmp_path):
    store = IdentityStore(tmp_path, scope="test", max_observations=1)
    failure = dict(species="person", camera_id="camera", status="unavailable", reason="inference_timeout")
    try:
        initial = store.no_evidence("visit", observed_at=2, **failure)
        assert initial.status == "unavailable" and initial.observation_id is None
        assert store.no_evidence("visit", observed_at=2, **failure) == initial
        assert store.no_evidence("visit", observed_at=3, status="pending", reason="sampling") == initial
        assert store.observe(evidence("visit", observed_at=1), policy()) == initial
        with pytest.raises(IdentityConflict, match="provenance"):
            store.close_occurrence("visit", species="person", camera_id="other")
        with pytest.raises(IdentityCapacityError):
            store.no_evidence("second", observed_at=1, **failure)
        assert not store.observations() and not store.occurrence_details("visit")["closed"]
        actual = store.observe(evidence("visit", observed_at=4), policy())
        assert actual.status == "unknown" and actual.observation_id
        assert store.no_evidence("second", observed_at=5, **failure).status == "unavailable"
        store.close_occurrence("second")
        store.backup_to(tmp_path / "backup")
        restored = IdentityStore.restore_backup(tmp_path / "backup", tmp_path / "restore", scope="test")
        try:
            detail = restored.occurrence_details("second")
            assert detail["closed"] and detail["observations"] == [] and detail["decision"]["reason"] == "inference_timeout"
            assert restored.observe(evidence("second", observed_at=6), policy()).observation_id is None
            assert len(restored.observations()) == 1
        finally:
            restored.close()
    finally:
        store.close()


def test_expired_empty_visit_cannot_be_reopened_by_delayed_packets(store):
    values = dict(species="person", camera_id="camera", status="unobservable", reason="insufficient_resolution")
    initial = store.no_evidence("visit", observed_at=1, **values)
    assert initial.status == "unobservable"
    store.configure_retention(enabled=True, expected_revision=store.revision)
    store._connection.execute("UPDATE occurrence_retention SET received_at=0 WHERE id='visit'")
    assert store.occurrence_details("visit") is None
    assert store.no_evidence("visit", observed_at=2, **values) is None
    assert store.observe(evidence("visit", observed_at=3), policy()).reason == "evidence_expired"
    assert store.apply_retention()["occurrences"] == 1
    assert store.no_evidence("visit", observed_at=4, **values) is None
    assert store.observe(evidence("visit", observed_at=5), policy()).reason == "occurrence_closed"
    assert not store.observations()


def test_missing_evidence_expires_and_model_failure_is_not_recognition(store):
    enroll(store)
    store.observe(evidence("visit"), policy())
    assert (
        store.no_evidence("visit", observed_at=2, status="pending", reason="sampling").provenance
        == "continuity"
    )
    expired = store.no_evidence("visit", observed_at=100, status="pending", reason="sampling")
    assert expired.identity_id is None
    store.observe(evidence("second-visit"), policy())
    failed = store.no_evidence(
        "second-visit", observed_at=2, status="unavailable", reason="model_not_installed"
    )
    assert failed.status == "unavailable" and failed.identity_id is None


@pytest.mark.parametrize("with_observation", [True, False])
@pytest.mark.parametrize(("status", "reason"), [
    ("unavailable", "model_load_failed"),
    ("unobservable", "ambiguous_face_association"),
    ("unobservable", "original_frame_required"),
    ("unobservable", "face_not_visible"),
])
def test_continuity_respects_the_extraction_result_at_close(store, with_observation, status, reason):
    identity, _, _ = enroll(store)
    for visit in ("automatic-visit", "curated-visit"):
        first = store.observe(evidence(visit), policy())
        assert first.identity_id == identity and first.provenance == "automatic"
        if visit == "curated-visit":
            curate(store, "assign", {"observation_ids": [first.observation_id], "identity_id": identity})
        if with_observation:
            sample = evidence(visit, capture="second", observed_at=2).model_copy(update={
                "status": status, "reason": reason, "vector": None, "reference_eligible": False,
            })
            store.observe(sample, policy())
        else:
            store.no_evidence(visit, observed_at=2, status=status, reason=reason)
        store.close_occurrence(visit)
        closed = store.decision(visit)
        if visit == "curated-visit":
            assert (closed.identity_id, closed.provenance) == (identity, "human")
        elif reason == "face_not_visible":
            assert (closed.identity_id, closed.provenance, closed.evidence_at) == (identity, "continuity", 1)
        else:
            assert (closed.status, closed.reason) == (status, reason)
            assert closed.identity_id is None and not closed.candidate_ids


@pytest.mark.parametrize(("similarity", "expected_status"), [(0.0, "unknown"), (0.8, "suggested")])
def test_fresh_comparison_replaces_an_automatic_name(store, similarity, expected_status):
    identity, _, _ = enroll(store)
    first = store.observe(evidence("visit"), policy())
    assert first.identity_id == identity
    vector = [similarity, (1 - similarity ** 2) ** 0.5] + [0] * 14
    later = store.observe(evidence("visit", capture="next", observed_at=2, vector=vector), policy())
    assert later.status == expected_status and later.identity_id is None
    assert later.candidate_ids == ((identity,) if expected_status == "suggested" else ())
    store.no_evidence("visit", observed_at=3, status="pending", reason="sampling")
    store.close_occurrence("visit")
    assert store.decision("visit").identity_id is None


def test_abstention_can_be_named_without_inventing_reference(store):
    sample = evidence("blurry").model_copy(
        update={
            "vector": None,
            "status": "unobservable",
            "reason": "blur",
            "reference_eligible": False,
            "quality": 0,
        }
    )
    decision = store.observe(sample, None)
    assert decision.status == "unobservable" and decision.reason == "blur"
    result = curate(
        store,
        "identify",
        {
            "name": "Ana",
            "species": "person",
            "observation_ids": [decision.observation_id],
            "use_as_reference": True,
        },
    )
    assert store.decision("blurry").identity_id == result["identity_id"]
    assert store.list_identities()[0]["references"] == 0


def test_invalid_retained_image_is_rejected_before_persistence(store):
    with pytest.raises(ValueError, match="invalid retained crop"):
        store.observe(evidence(), None, crop=b"not-an-image")
    assert not store.observations()


def test_remote_crop_metadata_is_removed_and_orientation_preserved(store):
    from io import BytesIO
    from PIL import Image

    source = Image.new("RGB", (60, 40), (90, 120, 200))
    metadata = Image.Exif()
    metadata[274] = 6
    metadata[315] = "private-camera-owner"
    metadata[270] = "private-location-description"
    buffer = BytesIO()
    source.save(buffer, format="JPEG", exif=metadata, comment=b"private-camera-comment")
    result = store.observe(evidence(), None, crop=buffer.getvalue())
    retained = store.image(result.observation_id)
    assert b"private-" not in retained
    with Image.open(BytesIO(retained)) as decoded:
        assert decoded.size == (40, 60)
        assert not decoded.getexif()
        assert "comment" not in decoded.info
        assert "icc_profile" not in decoded.info


def test_retention_preview_does_not_mutate_observations_references_or_history(store):
    import time

    identity_id, _, _ = enroll(store)
    store.observe(evidence("transient"), policy())
    before_observations = store.observations()
    before_history = store.history()
    before_revision = store.revision
    preview = store.retention_preview(now=time.time() + 366 * 86400)
    assert preview["enabled"] is False
    assert preview["eligible_observations"] == 1
    assert preview["eligible_references"] == 1
    assert preview["eligible_history"] == len(before_history)
    assert preview["encrypted_bytes"] > 0
    assert store.observations() == before_observations
    assert store.history() == before_history
    assert store.revision == before_revision
    assert store.list_identities()[0]["id"] == identity_id


def test_migration_preserves_unknown_scope_through_legacy_merge(tmp_path):
    directory = tmp_path / "gallery"
    gallery = IdentityStore(directory, scope="scope")
    source = curate(gallery, "create", {"name": "Unknown origin", "species": "person"})[
        "identity_id"
    ]
    target, _, _ = enroll(gallery)
    curate(gallery, "merge", {"source_id": source, "target_id": target})
    # Reproduce schema before provenance existed; normal startup must backfill safely.
    gallery._connection.execute("DELETE FROM identity_camera")
    gallery.close()
    gallery = IdentityStore(directory, scope="scope")
    try:
        assert "*" in gallery.camera_ids(identity_id=source)
        assert "*" in gallery.camera_ids(identity_id=target)
        checked = []
        gallery.delete_identity(
            target, expected_revision=gallery.revision, authorize_cameras=checked.append
        )
        assert checked and all("*" in cameras for cameras in checked)
    finally:
        gallery.close()


def test_undo_allows_background_clustering_and_sequential_human_undo(store):
    identity, _, _ = enroll(store)
    first = curate(store, "rename", {"identity_id": identity, "name": "First correction"})
    second = curate(store, "rename", {"identity_id": identity, "name": "Second correction"})
    store.observe(evidence("unrelated", vector=[0, 1] + [0] * 14), policy())
    store.cluster_unknowns(policy())
    store.undo(second["operation_id"], expected_revision=store.revision)
    assert store.list_identities()[0]["name"] == "First correction"
    store.undo(first["operation_id"], expected_revision=store.revision)
    assert store.list_identities()[0]["name"] == "Ana"


def test_cluster_batches_reach_old_observations_and_extend_groups_after_restart(tmp_path):
    store = IdentityStore(tmp_path, scope="batch-test")
    for index in range(140):
        store.observe(evidence(f"old-{index}"), policy())
    first = store.cluster_unknowns(policy(), batch_size=128)
    assert first["limited"]
    assert sum(bool(item["cluster_id"]) for item in store.observations(limit=500)) == 128
    store.close()
    store = IdentityStore(tmp_path, scope="batch-test")
    try:
        latest = store.observe(evidence("new-arrival"), policy())
        second = store.cluster_unknowns(policy(), batch_size=128)
        assert not second["limited"]
        assert len(store.observations(limit=500)) == 141
        assert all(item["cluster_id"] for item in store.observations(limit=500))
        containing = next(
            group
            for group in second["clusters"]
            if latest.observation_id in group["observation_ids"]
        )
        assert len(containing["observation_ids"]) > 1
        assert all(len(group["observation_ids"]) <= 32 for group in second["clusters"])
        assert store.cluster_unknowns(policy()) == second
    finally:
        store.close()


def test_strict_cluster_threshold_processes_later_visits_after_restart(store, tmp_path):
    strict = policy("dog").model_copy(update={"clustering_similarity": 1.0})
    observations = [
        store.observe(evidence(visit, species="dog", vector=vector + [0] * 14), strict).observation_id
        for visit, vector in [("first", [1, 1]), ("other", [1, -1]), ("repeat", [1, 1])]
    ]
    first = store.cluster_unknowns(strict, batch_size=1)
    assert first["limited"] and len(first["clusters"]) == 1
    reopened = IdentityStore(tmp_path, scope="installation:authorized-camera")
    try:
        second = reopened.cluster_unknowns(strict, batch_size=1)
        assert second["limited"] and len(second["clusters"]) == 2
        final = reopened.cluster_unknowns(strict, batch_size=1)
        assert not final["limited"]
        assert sorted(sorted(group["observation_ids"]) for group in final["clusters"]) == sorted(
            [sorted([observations[0], observations[2]]), [observations[1]]]
        )
        assert reopened.cluster_unknowns(strict, batch_size=1) == final
    finally:
        reopened.close()


def test_strict_clustering_distinguishes_vectors_even_if_the_dot_product_rounds_to_one(store):
    for visit, vector in [("reference", [1, 0]), ("nearby", [1, 1e-10])]:
        store.observe(evidence(visit, vector=vector + [0] * 14), policy())
    strict = policy().model_copy(update={"clustering_similarity": 1.0})
    assert len(store.cluster_unknowns(strict)["clusters"]) == 2


def test_cluster_bridge_across_batches_never_merges_incompatible_endpoints(store):
    import math

    def angled(angle):
        return [math.cos(math.radians(angle)), math.sin(math.radians(angle))] + [0] * 14

    first = store.observe(evidence("left", vector=angled(0)), policy())
    last = store.observe(evidence("right", vector=angled(40)), policy())
    profile = policy().model_copy(update={"clustering_similarity": math.cos(math.radians(30))})
    store.cluster_unknowns(profile)
    bridge = store.observe(evidence("bridge", vector=angled(20)), policy())
    result = store.cluster_unknowns(profile)
    assert all(
        not {first.observation_id, last.observation_id} <= set(group["observation_ids"])
        for group in result["clusters"]
    )
    assert any(
        bridge.observation_id in group["observation_ids"] and len(group["observation_ids"]) == 2
        for group in result["clusters"]
    )
    assert store.cluster_unknowns(profile) == result


def test_clustering_releases_transaction_and_rejects_concurrent_curation(store, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    decision = store.observe(evidence("concurrent"), policy())
    ready, resume = threading.Event(), threading.Event()
    original = store._cluster_plan

    def delayed(*args):
        ready.set()
        assert resume.wait(5)
        return original(*args)

    monkeypatch.setattr(store, "_cluster_plan", delayed)
    with ThreadPoolExecutor(max_workers=2) as executor:
        clustering = executor.submit(store.cluster_unknowns, policy())
        assert ready.wait(5)
        try:
            human = executor.submit(
                curate,
                store,
                "identify",
                {
                    "name": "Human correction",
                    "species": "person",
                    "observation_ids": [decision.observation_id],
                    "use_as_reference": True,
                },
            )
            identified = human.result(timeout=2)
        finally:
            resume.set()
        with pytest.raises(IdentityConflict, match="while clustering"):
            clustering.result(timeout=5)
    assert store.decision("concurrent").identity_id == identified["identity_id"]
    assert store.observations()[0]["reference"]


def test_observation_pages_filter_before_limit_and_keep_stable_snapshot(store):
    expected = []
    for index in range(125):
        sample = evidence(f"visible-{index}", species="cat").model_copy(
            update={"camera_id": "allowed"}
        )
        expected.append(store.observe(sample, policy("cat")).observation_id)
    for index in range(105):
        sample = evidence(f"hidden-{index}").model_copy(update={"camera_id": "denied"})
        store.observe(sample, policy())
    calls = []

    def access(camera):
        calls.append(camera)
        return camera == "allowed"

    arguments = dict(principal="reader", can_read_camera=access)
    first = store.observation_page(**arguments)
    assert [item["id"] for item in first["observations"]] == list(reversed(expected))[:100]
    assert sorted(calls) == ["allowed", "denied"]
    assert first["next_cursor"] and "visible" not in first["next_cursor"]
    late = store.observe(
        evidence("late", species="cat").model_copy(update={"camera_id": "allowed"}), policy("cat")
    )
    second = store.observation_page(cursor=first["next_cursor"], **arguments)
    assert [item["id"] for item in second["observations"]] == list(reversed(expected))[100:]
    assert second["next_cursor"] is None
    assert store.observation_page(**arguments)["observations"][0]["id"] == late.observation_id
    # Revoked camera access is evaluated again even with a valid old cursor.
    assert (
        store.observation_page(
            cursor=first["next_cursor"], principal="reader", can_read_camera=lambda _: False
        )["observations"]
        == []
    )
    for changed in ({"principal": "other"}, {"species": "cat"}, {"unassigned": True}):
        with pytest.raises(ValueError, match="cursor"):
            store.observation_page(cursor=first["next_cursor"], **(arguments | changed))
    with pytest.raises(ValueError, match="cursor"):
        store.observation_page(cursor="tampered", **arguments)
    curate(store, "identify", {"name": "Gata", "species": "cat", "observation_ids": [expected[-1]]})
    with pytest.raises(IdentityConflict, match="changed"):
        store.observation_page(cursor=first["next_cursor"], **arguments)
    page = store.observation_page(species="cat", unassigned=True, **arguments)
    assert all(
        item["species"] == "cat" and item["identity_id"] is None for item in page["observations"]
    )


def test_consistent_backup_restores_feedback_references_and_identity_in_fresh_directory(
    store, tmp_path
):
    identity, sample, assignment = enroll(store)
    baseline = store.list_identities()
    destination = tmp_path / "backup"
    manifest = store.backup_to(destination)
    assert manifest["gallery_revision"] == store.revision
    assert (destination.stat().st_mode & 0o777) == 0o700
    assert all((path.stat().st_mode & 0o777) == 0o600 for path in destination.iterdir())
    curate(store, "rename", {"identity_id": identity, "name": "Changed after snapshot"})
    restored = IdentityStore.restore_backup(destination, tmp_path / "restored", scope=store.scope)
    try:
        assert restored.list_identities() == baseline
        assert restored.decision(sample.occurrence_id).identity_id == identity
        assert restored.history()[-1]["action"] == "create"
        restored.undo(assignment["operation_id"], expected_revision=restored.revision)
        assert restored.list_identities()[0]["references"] == 0
        assert store.list_identities()[0]["references"] == 1
        assert store.list_identities()[0]["name"] == "Changed after snapshot"
        with pytest.raises(FileExistsError):
            IdentityStore.restore_backup(destination, tmp_path / "restored", scope=store.scope)
        with pytest.raises(FileExistsError):
            store.backup_to(destination)
    finally:
        restored.close()


def test_album_preferences_survive_restore_merge_and_undo_and_prune_only_obsolete_owners(store, tmp_path):
    first = curate(store, "create", {"name": "Nina", "species": "cat"})["identity_id"]
    second = curate(store, "create", {"name": "Lua", "species": "cat"})["identity_id"]
    accounts = ["site:local:active", "site:ingress:individual", "site:local:removed", "old:local:active"]
    for account in accounts:
        store.set_album_order(account, "favorites_first")
        store.set_favorite(account, first, True, authorize_cameras=lambda cameras: None)
    backup = tmp_path / "album-backup"
    store.backup_to(backup)
    restored = IdentityStore.restore_backup(backup, tmp_path / "restored-album", scope=store.scope)
    try:
        merged = curate(restored, "merge", {"source_id": first, "target_id": second})
        assert first not in {item["id"] for item in restored.list_identities()}
        assert second not in restored.album_preferences(accounts[0])[1]
        restored.undo(merged["operation_id"], expected_revision=restored.revision)
        assert first in {item["id"] for item in restored.list_identities()}
        restored.prune_album_preferences("site", lambda uid: uid == "active")
        for account in accounts[:2]:
            assert restored.album_preferences(account) == ("favorites_first", {first})
        for account in accounts[2:]:
            assert restored.album_preferences(account) == ("name", set())
    finally:
        restored.close()


def test_backup_rejects_partial_wrong_scope_and_corrupt_encrypted_content(store, tmp_path):
    import hashlib
    import json
    import sqlite3

    enroll(store)
    backup = tmp_path / "backup"
    store.backup_to(backup)
    target = tmp_path / "recovery"
    with pytest.raises(IdentityConflict, match="backup"):
        IdentityStore.restore_backup(backup, target, scope="another-installation")
    assert not target.exists()
    with sqlite3.connect(backup / "gallery.sqlite3") as connection:
        connection.execute("UPDATE identity SET name=?", (b"damaged-ciphertext",))
    with pytest.raises(IdentityConflict, match="backup"):
        IdentityStore.restore_backup(backup, target, scope=store.scope)
    # Even a refreshed file checksum cannot turn damaged ciphertext into a usable backup.
    manifest = json.loads((backup / "manifest.json").read_text())
    manifest["sha256"]["gallery.sqlite3"] = hashlib.sha256(
        (backup / "gallery.sqlite3").read_bytes()
    ).hexdigest()
    (backup / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(IdentityConflict, match="backup"):
        IdentityStore.restore_backup(backup, target, scope=store.scope)
    assert not target.exists()
    (backup / "manifest.json").unlink()
    with pytest.raises(IdentityConflict, match="backup"):
        IdentityStore.restore_backup(backup, target, scope=store.scope)
    assert not target.exists()


def test_sampling_does_not_invent_low_quality_or_erase_valid_suggestions(store):
    uncalibrated = store.observe(evidence("uncalibrated"), None)
    assert uncalibrated.reason == "calibration_required"
    skipped = store.no_evidence(
        "uncalibrated", observed_at=2, status="pending", reason="sampling", continuity_seconds=0
    )
    assert skipped == uncalibrated
    enroll(store)
    suggested = store.observe(evidence("suggested"), policy(automatic=False))
    assert suggested.status == "suggested" and suggested.candidate_ids
    assert (
        store.no_evidence("suggested", observed_at=2, status="pending", reason="sampling")
        == suggested
    )
    expired = store.no_evidence("suggested", observed_at=12, status="pending", reason="sampling")
    assert expired.status == "unobservable" and not expired.candidate_ids
    failed = store.no_evidence(
        "uncalibrated", observed_at=3, status="unavailable", reason="inference_timeout"
    )
    assert failed.status == "unavailable" and failed.reason == "inference_timeout"


@pytest.mark.parametrize(("source", "status_after_skip"), [
    ("known", "unobservable"), ("candidate", "unobservable"),
    ("stranger", "unknown"), ("failure", "unavailable"),
])
def test_sampling_interval_protects_anonymous_outcome_only(store, source, status_after_skip):
    enroll(store)
    vector = [0, 1] + [0] * 14 if source == "stranger" else None
    decision = store.observe(evidence("visit", vector=vector), policy(automatic=source != "candidate"))
    if source == "failure":
        decision = store.no_evidence("visit", observed_at=1.05, status="unavailable", reason="inference_timeout")
    for when in (1.125, 1.25):
        skipped = store.no_evidence(
            "visit", observed_at=when, status="pending", reason="sampling",
            continuity_seconds=0, sampling_interval_seconds=0.25,
        )
        assert skipped.status == status_after_skip
        assert not skipped.identity_id and not skipped.candidate_ids
        if source in ("stranger", "failure"):
            assert skipped == decision
    if source == "stranger":
        expired = store.no_evidence(
            "visit", observed_at=1.251, status="pending", reason="sampling",
            continuity_seconds=0, sampling_interval_seconds=0.25,
        )
        assert expired.status == "unobservable"
    if source == "failure":
        recovered = store.observe(evidence("visit", observed_at=2, capture="next"), policy())
        assert recovered.status == "recognized"


def test_policy_change_invalidates_previous_acceptance_without_extending_continuity(store):
    import math

    enroll(store)
    initial = policy()
    store.register_policy(initial)
    vector = [0.95, math.sqrt(1 - 0.95**2)] + [0] * 14
    decision = store.observe(evidence("changing-policy", vector=vector), initial)
    assert decision.status == "recognized"
    stricter = initial.model_copy(
        update={"acceptance_similarity": 0.99, "calibration_revision": "recalibrated"}
    )
    store.register_policy(stricter)
    assert (
        store.validated_decision(
            "changing-policy",
            decision_revision=decision.revision,
            observed_at=2,
            max_age_seconds=10,
        )
        is None
    )
    followup = store.observe(
        evidence("changing-policy", vector=vector, capture="new", observed_at=2), stricter
    )
    assert followup.status == "suggested" and not followup.identity_id
    # Even a policy edit that reuses its human-readable revision must invalidate.
    store.register_policy(initial)
    fresh = store.observe(evidence("another", vector=vector), initial)
    strict_same_name = initial.model_copy(update={"acceptance_similarity": 0.99})
    store.register_policy(strict_same_name)
    assert (
        store.validated_decision(
            "another", decision_revision=fresh.revision, observed_at=2, max_age_seconds=10
        )
        is None
    )
    skipped = store.no_evidence(
        "another",
        observed_at=2,
        status="pending",
        reason="sampling",
        expected_policy_fingerprint=strict_same_name.fingerprint(),
    )
    assert skipped.identity_id is None


def test_policy_fingerprint_is_stable_across_json_and_equivalent_defaults():
    original = policy()
    restored = RecognitionPolicy.model_validate(original.model_dump())
    explicit = RecognitionPolicy.model_validate(
        {**original.model_dump(), "continuity_seconds": 10.0}
    )
    decoded = RecognitionPolicy.model_validate_json(original.model_dump_json())
    assert len({item.fingerprint() for item in [original, restored, explicit, decoded]}) == 1


@pytest.mark.parametrize("species", ["person", "cat", "dog"])
def test_history_scope_uses_current_decisions_and_distinguishes_human_provenance(store, species):
    identity, sample, _ = enroll(store, species=species)
    automatic = store.observe(evidence("automatic-visit", species=species), policy(species))
    assert automatic.status == "recognized" and automatic.provenance == "automatic"
    suggested = store.observe(evidence("suggested-visit", species=species), policy(species, automatic=False))
    assert suggested.status == "suggested"
    checked = []
    def authorize(cameras):
        assert store._connection.in_transaction
        checked.append(set(cameras))
    def read(association="human", identifier=identity):
        return store.history_scope(identifier, association=association, authorize_cameras=authorize)
    assert [item["occurrence_id"] for item in read()["occurrences"]] == ["enrollment"]
    recognized = read("recognized")
    assert {item["occurrence_id"]: item["provenance"] for item in recognized["occurrences"]} == {
        "enrollment": "human", "automatic-visit": "automatic"}
    assigned = curate(store, "assign", {"identity_id": identity, "observation_ids": [automatic.observation_id]})
    assert len(read()["occurrences"]) == 2
    store.undo(assigned["operation_id"], expected_revision=store.revision)
    assert len(read()["occurrences"]) == 1
    target = curate(store, "create", {"species": species, "name": "Target"})["identity_id"]
    merged = curate(store, "merge", {"source_id": identity, "target_id": target})
    with pytest.raises(IdentityConflict):
        read()
    assert len(read("recognized", target)["occurrences"]) == 2
    store.undo(merged["operation_id"], expected_revision=store.revision)
    assert len(read("recognized")["occurrences"]) == 2
    observation = next(item for item in store.observations() if item["occurrence_id"] == sample.occurrence_id)
    curate(store, "unassign", {"observation_ids": [observation["id"]]})
    assert read()["occurrences"] == []
    assert checked and all("camera" in cameras for cameras in checked)
    assert {"camera", "*"} in checked  # Merging an unscoped profile conservatively retains owner-only access.
    revision = store.revision
    store.no_evidence("automatic-visit", observed_at=1000, status="unobservable", reason="lost", continuity_seconds=0)
    assert read("recognized")["occurrences"] == []
    assert store.revision == revision  # Consumers must recheck decisions, not only gallery revision.
    store.delete_identity(identity, expected_revision=store.revision)
    with pytest.raises(IdentityConflict):
        read()


def test_curation_camera_scope_serializes_all_shared_connection_reads(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    store = IdentityStore(tmp_path / "gallery", scope="test")
    try:
        observation = store.observe(evidence(), policy()).observation_id
        unlocked_reads = []

        def another_thread_can_enter():
            if not store._lock.acquire(blocking=False):
                return False
            store._lock.release()
            return True

        with ThreadPoolExecutor(max_workers=1) as observer:
            def check_access(statement):
                if observer.submit(another_thread_can_enter).result():
                    unlocked_reads.append(statement)

            store._connection.set_trace_callback(check_access)
            try:
                assert store.curation_camera_ids({"observation_ids": [observation]}) == {"camera"}
            finally:
                store._connection.set_trace_callback(None)
        assert not unlocked_reads
    finally:
        store.close()


def test_replaying_a_manually_named_visit_preserves_the_human_decision(store):
    identity, enrolled_sample, _ = enroll(store)
    changed = policy().model_copy(update={"calibration_revision": "new-profile"})
    replay = store.observe(enrolled_sample, changed)
    assert replay.provenance == "human" and replay.identity_id == identity


@pytest.mark.parametrize("unassigned", [False, True])
def test_new_frame_after_human_review_does_not_depend_on_gallery_search(store, tmp_path, monkeypatch, unassigned):
    identity, first, _ = enroll(store)
    if unassigned:
        curate(store, "unassign", {"observation_ids": [first.observation_id(store.scope)]})
    original = store.decision(first.occurrence_id)

    def gallery_at_capacity(connection, sample):
        raise IdentityCapacityError("reference gallery exceeds the configured search budget")

    monkeypatch.setattr(store, "_rank", gallery_at_capacity)
    later = evidence(first.occurrence_id, capture="later", observed_at=2)
    reviewed = store.observe(later, policy())
    assert reviewed.identity_id == (None if unassigned else identity)
    assert (reviewed.status, reviewed.reason, reviewed.provenance) == (original.status, original.reason, "human")
    assert reviewed.candidate_ids == ()
    assert reviewed.observation_id == later.observation_id(store.scope)
    assert store.observe(later, policy()) == reviewed
    with pytest.raises(IdentityCapacityError):
        store.observe(evidence("independent-visit"), policy())

    reopened = IdentityStore(tmp_path, scope=store.scope)
    try:
        assert reopened.decision(first.occurrence_id) == reviewed
        photos = reopened.occurrence_details(first.occurrence_id)["observations"]
        assert len(photos) == 2
        assert sum(photo["reference"] for photo in photos) == (0 if unassigned else 1)
    finally:
        reopened.close()


def test_human_decision_excludes_machine_candidates_in_new_and_legacy_records(store):
    import json
    from toposync_ext_vision.identity.contracts import RecognitionDecision

    identity, sample, _ = enroll(store)
    other, _, _ = enroll(store, name="Bento", event="different-visit", vector=[0, 1] + [0] * 14)
    conflicting_sample = evidence(sample.occurrence_id, vector=[0, 1] + [0] * 14, capture="later", observed_at=2)
    confirmed = store.observe(conflicting_sample, policy())
    assert confirmed.identity_id == identity and confirmed.candidate_ids == ()
    legacy = {**confirmed.model_dump(), "candidate_ids": [other]}
    assert RecognitionDecision.model_validate_json(json.dumps(legacy)).candidate_ids == ()


def test_live_clustering_uses_only_evidence_from_the_active_calibration(store):
    calibrated = policy()
    first, second = object(), object()
    store.register_policy(calibrated, owner=first)
    store.register_policy(calibrated, owner=second)
    store.unregister_policies(first)
    for index, selected in enumerate([None, None, calibrated, calibrated]):
        store.observe(evidence(f"visit-{index}"), selected)
    assert store.cluster_pending()["processed"] == 2
    rows = {row["occurrence_id"]: row["cluster_id"] for row in store.observations()}
    assert rows["visit-0"] is None and rows["visit-1"] is None
    assert rows["visit-2"] and rows["visit-2"] == rows["visit-3"]
    store.register_policy(calibrated.model_copy(update={"calibration_revision": "different"}), owner=first)
    assert store.cluster_pending()["profiles"] == 0
    store.unregister_policies(first)
    assert store.cluster_pending()["profiles"] == 1
    store.unregister_policies(second)
    assert store.cluster_pending()["profiles"] == 0


def test_legacy_calibration_fingerprint_survives_restore_and_needs_explicit_opt_in(tmp_path):
    import hashlib
    import json
    from pydantic import ValidationError

    legacy = policy().model_dump(exclude={"calibrated_without_illumination_metadata"})
    prior_hash = hashlib.sha256(json.dumps(legacy, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    candidate = RecognitionPolicy.model_validate(legacy)
    assert candidate.fingerprint() == prior_hash and prior_hash != policy().fingerprint()
    with pytest.raises(ValidationError):
        RecognitionPolicy.model_validate({**legacy, "calibrated_without_illumination_metadata": "true"})
    gallery = IdentityStore(tmp_path, scope="restore")
    try:
        identity, _, _ = enroll(gallery)
        archived = gallery.observe(evidence("past"), candidate)
        assert archived.identity_id == identity
    finally:
        gallery.close()
    gallery = IdentityStore(tmp_path, scope="restore")
    try:
        assert gallery.occurrence_details("past")["decision"]["identity_id"] == identity
        gallery.register_policy(candidate)
        assert gallery.cluster_pending()["profiles"] == 0
        for selected in (candidate, policy()):
            gallery.register_policy(selected)
            assert gallery.validated_decision("past", decision_revision=archived.revision,
                observed_at=archived.evidence_at, max_age_seconds=10) is None
    finally:
        gallery.close()


def test_exact_match_tie_only_suggests_and_orders_by_reference(store, monkeypatch):
    from itertools import count
    import uuid

    sequence = count(1)
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(sequence)))
    zero_margin = policy().model_copy(update={"competitor_margin": 0})
    events = sorted(("enroll-A", "enroll-B", "enroll-C", "enroll-D"),
                    key=lambda event: evidence(event).observation_id(store.scope))
    identities = {}
    for event in reversed(events):
        identities[event], _, _ = enroll(store, name=event, event=event)
    tied = store.observe(evidence("tie"), zero_margin)
    assert tied.status == "suggested" and tied.identity_id is None
    assert tied.candidate_ids == tuple(identities[event] for event in events[:3])


def test_new_tie_with_previous_winner_does_not_lock_visit_in_conflict(store):
    zero_margin = policy().model_copy(update={"competitor_margin": 0})
    subjects = []
    for index, (y, z) in enumerate(((0.28, 0), (-0.28, 0), (0, 0.28), (0, -0.28))):
        vector = [0.96, y, z] + [0] * 13
        identity, _, _ = enroll(store, name=str(index), event=f"ref-{index}", vector=vector)
        subjects.append((identity, vector))
    hidden_winners = []
    for index, (identity, vector) in enumerate(subjects):
        visit = f"visit-{index}"
        assert store.observe(evidence(visit, vector=vector), zero_margin).identity_id == identity
        tied = store.observe(evidence(visit, capture="tie", observed_at=2), zero_margin)
        assert tied.status == "suggested" and tied.identity_id is None
        assert len(tied.candidate_ids) == 3
        if identity not in tied.candidate_ids:
            hidden_winners.append(identity)
        assert store.observe(evidence(visit, vector=vector, capture="clear", observed_at=3), zero_margin).identity_id == identity
    assert len(hidden_winners) == 1


@pytest.mark.parametrize("gap", ["no_match", "unavailable", "tie"])
def test_conflicting_names_on_either_side_of_a_gap_require_review(store, gap):
    first, _, _ = enroll(store, name="First", event="first")
    other = [0.0, 1.0] + [0.0] * 14
    second, _, _ = enroll(store, name="Second", event="second", vector=other)
    test_policy = policy()
    assert store.observe(evidence(), test_policy).identity_id == first
    if gap == "unavailable":
        middle = store.no_evidence("visit-one", observed_at=2, status="unavailable", reason="model_unavailable")
    else:
        vector = [0.0, 0.0, 1.0] + [0.0] * 13 if gap == "no_match" else [0.5**0.5] * 2 + [0.0] * 14
        middle = store.observe(evidence(capture="middle", vector=vector, observed_at=2), test_policy)
    assert middle.identity_id is None
    last = evidence(capture="last", vector=other, observed_at=3)
    result = store.observe(last, test_policy)
    assert (result.identity_id, result.reason) == (None, "identity_conflict")
    assert store.observe(last, test_policy) == result
    corrected = curate(store, "identify", {"observation_ids": [result.observation_id], "identity_id": second})
    assert corrected["identity_id"] == second
    decided = store.observe(evidence(capture="after-review", observed_at=4), test_policy)
    assert (decided.identity_id, decided.provenance) == (second, "human")



@pytest.mark.parametrize("change", ["same_identity", "new_policy", "new_gallery", "expired", "revoked"])
@pytest.mark.parametrize("interrupted", [False, True])
def test_prior_automatic_capture_respects_identity_scope_after_gap(store, change, monkeypatch, interrupted):
    first, _, _ = enroll(store, name="First", event="first")
    other = [0.0, 1.0] + [0.0] * 14
    second, _, _ = enroll(store, name="Second", event="second", vector=other)
    chosen = policy()
    source = {"occurrence_id": "notice", "evidence_id": "first-capture"}
    monkeypatch.setattr(store, "activity_authorized", lambda reference: True)
    start = store.observe(evidence(), chosen, activity_reference=source)
    assert start.identity_id == first
    if interrupted:
        store.no_evidence("visit-one", observed_at=2, status="unavailable", reason="model_unavailable")
    if change == "new_policy":
        chosen = chosen.model_copy(update={"calibration_revision": "new"})
    elif change == "new_gallery":
        curate(store, "rename", {"identity_id": first, "name": "Renamed"})
    elif change == "expired":
        store._connection.execute("UPDATE retention_policy SET enabled=1")
        store._connection.execute("UPDATE observation SET created_at=0 WHERE id=?", (start.observation_id,))
    elif change == "revoked":
        monkeypatch.setattr(store, "activity_authorized", lambda reference: False)
    vector = [1.0] + [0.0] * 15 if change == "same_identity" else other
    result = store.observe(evidence(capture="fresh", vector=vector, observed_at=3), chosen)
    assert (result.identity_id, result.provenance) == (first if change == "same_identity" else second, "automatic")



def test_temporarily_changing_policy_starts_new_comparison_history(store):
    enroll(store)
    other = [0.0, 1.0] + [0.0] * 14
    second, _, _ = enroll(store, name="Second", event="second", vector=other)
    original = policy()
    changed = original.model_copy(update={"calibration_revision": "different"})
    assert store.observe(evidence(), original).identity_id
    for number, active in enumerate((changed, original), 2):
        sample = evidence(capture=f"gap-{number}", observed_at=number, vector=[0.0, 0.0, 1.0] + [0.0] * 13)
        assert store.observe(sample, active).status == "unknown"
    assert store.observe(evidence(capture="last", observed_at=4, vector=other), original).identity_id == second


def test_long_gap_before_a_different_name_preserves_review_and_references(store):
    enroll(store)
    other = [0.0, 1.0] + [0.0] * 14
    second, _, _ = enroll(store, name="Second", event="second", vector=other)
    chosen = policy()
    assert store.observe(evidence(), chosen).identity_id
    for number in range(2, 35):
        sample = evidence(capture=f"gap-{number}", observed_at=number, vector=[0.0, 0.0, 1.0] + [0.0] * 13)
        assert store.observe(sample, chosen).status == "unknown"
    result = store.observe(evidence(capture="last", observed_at=35, vector=other), chosen)
    assert (result.status, result.identity_id, result.candidate_ids) == ("suggested", None, (second,))
    assert sum(i["references"] for i in store.list_identities()) == 2


def test_conflict_after_service_restart_survives_close_and_late_capture(tmp_path):
    chosen = policy()
    other = [0.0, 1.0] + [0.0] * 14
    visit = "open-across-restart"
    gallery = IdentityStore(tmp_path, scope="restart")
    try:
        first, _, _ = enroll(gallery)
        enroll(gallery, name="Second", event="another-enrollment", vector=other)
        assert gallery.observe(evidence(visit), chosen).identity_id == first
        gallery.no_evidence(visit, observed_at=2, status="unavailable", reason="model_unavailable")
    finally:
        gallery.close()
    gallery = IdentityStore(tmp_path, scope="restart")
    try:
        conflicting = gallery.observe(evidence(visit, vector=other, capture="conflict", observed_at=3), chosen)
        assert conflicting.reason == "identity_conflict"
        gallery.close_occurrence(visit)
    finally:
        gallery.close()
    gallery = IdentityStore(tmp_path, scope="restart")
    try:
        closed = gallery.occurrence_details(visit)
        assert closed["closed"] and closed["decision"]["reason"] == "identity_conflict"
        assert gallery.observe(evidence(visit, capture="late", observed_at=4), chosen) == gallery.decision(visit)
        assert len(gallery.occurrence_details(visit)["observations"]) == 2
    finally:
        gallery.close()

def test_continuity_photo_cannot_stand_in_for_a_revoked_match(store, monkeypatch):
    first, _, _ = enroll(store)
    other = [0.0, 1.0] + [0.0] * 14
    second, _, _ = enroll(store, name="Second", event="second", vector=other)
    chosen = policy().model_copy(update={"continuity_seconds": 10.0})
    source = {"occurrence_id": "notice", "evidence_id": "authorized-capture"}
    monkeypatch.setattr(store, "activity_authorized", lambda reference: True)
    assert store.observe(evidence(), chosen, activity_reference=source).identity_id == first
    weak = evidence(capture="blur", quality=False, observed_at=2)
    carried = store.observe(weak, chosen)
    assert carried.provenance == "continuity" and carried.identity_id == first
    monkeypatch.setattr(store, "activity_authorized", lambda reference: False)
    assert store.decision("visit-one").identity_id is None
    assert store.observe(weak, chosen).identity_id is None
    fresh = store.observe(evidence(capture="fresh", vector=other, observed_at=3), chosen)
    assert fresh.provenance == "automatic" and fresh.identity_id == second


def test_missing_legacy_capture_decision_keeps_new_candidate_for_review(store):
    first, _, _ = enroll(store)
    other = [0.0, 1.0] + [0.0] * 14
    second, _, _ = enroll(store, name="Second", event="second", vector=other)
    chosen = policy()
    start = store.observe(evidence(), chosen)
    assert start.identity_id == first
    store._connection.execute("DELETE FROM observation_decision WHERE id=?", (start.observation_id,))
    store.no_evidence("visit-one", observed_at=2, status="unavailable", reason="model_unavailable")
    result = store.observe(evidence(capture="last", vector=other, observed_at=3), chosen)
    assert (result.status, result.identity_id, result.candidate_ids) == ("suggested", None, (second,))


@pytest.mark.parametrize("one_identity", [True, False])
def test_review_selected_photos_keeps_other_capture_in_review_and_undo_restores_it(store, tmp_path, one_identity):
    first, _, _ = enroll(store, name="Socks", event="reference-one")
    other_vector = [0.0, 1.0] + [0.0] * 14
    second, _, _ = enroll(store, name="Larry", event="reference-two", vector=other_vector)
    initial = store.observe(evidence(), policy())
    last = store.observe(evidence(capture="other", vector=other_vector, observed_at=2), policy())
    assert last.reason == "identity_conflict"
    store.close_occurrence("visit-one")
    before = store.occurrence_details("visit-one")["observations"]
    saved = curate(store, "identify", {"observation_ids": [last.observation_id], "identity_id": second, "photos_only": True})
    partial = store.occurrence_details("visit-one")
    assert (partial["decision"]["identity_id"], partial["decision"]["reason"]) == (None, "partially_reviewed")
    rows = {o["id"]: o for o in partial["observations"]}
    assert rows[last.observation_id]["confirmed"] and rows[last.observation_id]["identity_id"] == second
    assert not rows[initial.observation_id]["confirmed"] and rows[initial.observation_id]["identity_id"] is None
    assert sum(p["references"] for p in store.list_identities()) == 2
    with_reopen = IdentityStore(tmp_path, scope=store.scope)
    try:
        assert with_reopen.occurrence_details("visit-one") == partial
    finally:
        with_reopen.close()
    completed = curate(store, "identify", {"observation_ids": [initial.observation_id],
                       "identity_id": second if one_identity else first, "photos_only": True})
    decision = store.decision("visit-one")
    assert (decision.identity_id, decision.reason) == ((second, "confirmed") if one_identity else (None, "multiple_identities"))
    store.undo(completed["operation_id"], expected_revision=store.revision)
    assert store.occurrence_details("visit-one")["observations"] == partial["observations"]
    store.undo(saved["operation_id"], expected_revision=store.revision)
    assert store.occurrence_details("visit-one")["observations"] == before
    assert store.decision("visit-one").reason == "identity_conflict"


def test_new_capture_never_inherits_a_name_reviewed_only_for_existing_photos(store):
    initial = store.observe(evidence(), policy())
    result = curate(store, "identify", {"observation_ids": [initial.observation_id],
                                        "name": "Socks", "species": "person", "photos_only": True})
    assert store.decision("visit-one").reason == "confirmed_photos"
    assert store.observe(evidence(), policy()).identity_id == result["identity_id"]
    later = store.observe(evidence(capture="later", observed_at=2), policy())
    assert (later.identity_id, later.reason) == (None, "partially_reviewed")
    store.undo(result["operation_id"], expected_revision=store.revision)
    assert all(item["identity_id"] is None for item in store.occurrence_details("visit-one")["observations"])


def test_undo_after_revocation_reuses_row_number_without_losing_new_captures(store, monkeypatch):
    initial = store.observe(evidence(), policy())
    monkeypatch.setattr(store, "activity_authorized", lambda reference: True)
    removable = store.observe(evidence("other-visit"), policy(), activity_reference={
        "occurrence_id": "temporary-activity", "evidence_id": "public-test",
    })
    def row_number(identifier):
        return store._connection.execute("SELECT rowid FROM observation WHERE id=?", (identifier,)).fetchone()[0]
    reused = row_number(removable.observation_id)
    operation = curate(store, "identify", {"name": "Initial", "species": "person", "observation_ids": [initial.observation_id]})
    store.revoke_activity("temporary-activity")
    later = store.observe(evidence(capture="later", observed_at=2), policy())
    assert row_number(later.observation_id) == reused and later.identity_id == operation["identity_id"]
    store.undo(operation["operation_id"], expected_revision=store.revision)
    assert all(photo["identity_id"] is None for photo in store.occurrence_details("visit-one")["observations"])


def test_deleting_one_of_three_named_subjects_keeps_mixed_visit_after_restart(tmp_path):
    directory = tmp_path / "gallery"
    store = IdentityStore(directory, scope="scope")
    try:
        from io import BytesIO
        from PIL import Image

        crop = BytesIO()
        Image.new("RGB", (32, 32), (20, 80, 35)).save(crop, format="JPEG")
        photos = [store.observe(evidence(capture=str(i), observed_at=i), policy(), crop=crop.getvalue())
                  for i in (1, 2, 3)]
        store.close_occurrence("visit-one")
        profiles = [
            curate(store, "identify", {"observation_ids": [photo.observation_id], "name": name,
                                       "species": "person", "photos_only": True})["identity_id"]
            for photo, name in zip(photos, ("First", "Second", "Third"), strict=True)
        ]
        assert store.decision("visit-one").reason == "multiple_identities"
        store.delete_identity(profiles[-1], expected_revision=store.revision)
    finally:
        store.close()
    reopened = IdentityStore(directory, scope="scope")
    try:
        detail = reopened.occurrence_details("visit-one")
        assert detail["decision"]["reason"] == "multiple_identities"
        assert detail["decision"]["identity_id"] is None
        assert detail["decision"]["observation_id"] in {photo.observation_id for photo in photos[:2]}
        assert reopened.image(detail["decision"]["observation_id"])
        with pytest.raises(KeyError):
            reopened.image(photos[-1].observation_id)
        assert {photo["identity_id"] for photo in detail["observations"]} == set(profiles[:2])
        reopened.delete_identity(profiles[0], expected_revision=reopened.revision)
        assert reopened.decision("visit-one").reason == "partially_reviewed"
        assert reopened.decision("visit-one").identity_id is None
    finally:
        reopened.close()


def test_merging_and_removing_profiles_preserves_the_other_photos_of_a_mixed_visit(store):
    one = store.observe(evidence(), policy())
    two = store.observe(evidence(capture="other", observed_at=2), policy())
    store.close_occurrence("visit-one")
    first, second = [
        curate(store, "identify", {"observation_ids": [sample.observation_id], "name": name,
                                   "species": "person", "photos_only": True})["identity_id"]
        for sample, name in ((one, "First"), (two, "Second"))
    ]
    merged = curate(store, "merge", {"source_id": first, "target_id": second})
    assert store.decision("visit-one").identity_id == second
    store.undo(merged["operation_id"], expected_revision=store.revision)
    assert store.decision("visit-one").reason == "multiple_identities"
    store.delete_identity(second, expected_revision=store.revision)
    detail = store.occurrence_details("visit-one")
    assert detail["decision"]["identity_id"] is None
    assert [(o["id"], o["identity_id"]) for o in detail["observations"]] == [(one.observation_id, first)]

@pytest.mark.parametrize("status,reason", [("unavailable", "model_unavailable"), ("unobservable", "original_frame_required")])
def test_missing_frame_after_photo_review_withholds_name_and_preserves_diagnostic(store, status, reason):
    first = store.observe(evidence(), policy())
    result = curate(store, "identify", {"observation_ids": [first.observation_id], "name": "Socks",
                                        "species": "person", "photos_only": True})
    assert store.no_evidence("visit-one", observed_at=1, status=status, reason=reason).identity_id == result["identity_id"]
    diagnostic = store.no_evidence("visit-one", observed_at=2, status=status, reason=reason)
    assert (diagnostic.status, diagnostic.reason, diagnostic.identity_id) == (status, reason, None)
    assert store.no_evidence("visit-one", observed_at=2, status=status, reason=reason) == diagnostic
    stored = store.occurrence_details("visit-one")
    assert stored["decision"]["identity_id"] is None and stored["observations"][0]["identity_id"] == result["identity_id"]
    assert store.observe(evidence(capture="new", observed_at=3), policy()).identity_id is None


def test_frame_replay_keys_survive_restart_and_erasure(tmp_path):
    from toposync_ext_vision.identity.contracts import IdentitySpatialContext

    def frame(sequence, token):
        spatial = IdentitySpatialContext(status="unavailable", reason="physical_bounds_unavailable",
            capture_instance="decoder", capture_sequence=sequence, capture_generation=1)
        return evidence(capture=token).model_copy(update={"spatial_context": spatial})

    gallery = IdentityStore(tmp_path, scope="test")
    first = frame(10, "same-timestamp")
    legacy = first.observation_id("test", legacy=True)
    # Persist a pre-upgrade record under its original ID.
    with pytest.MonkeyPatch.context() as patch:
        original = type(first).observation_id
        patch.setattr(type(first), "observation_id", lambda self, scope, **_: original(self, scope, legacy=True))
        assert gallery.observe(first, None).observation_id == legacy
    gallery._connection.execute("DROP TABLE observation_capture")
    gallery.close()
    gallery = IdentityStore(tmp_path, scope="test")
    try:
        assert gallery.observe(frame(10, "alternate-parent"), None).observation_id == legacy
        newer = gallery.observe(frame(11, "same-timestamp"), None)
        assert newer.observation_id != legacy and len(gallery.observations()) == 2
        identity = curate(gallery, "identify", {"observation_ids": [legacy], "name": "Test", "species": "person"})
        gallery.delete_identity(identity["identity_id"], expected_revision=gallery.revision)
        gallery.observe(frame(10, "another-token"), None)
        assert [item["id"] for item in gallery.observations()] == [newer.observation_id]
    finally:
        gallery.close()


def test_idle_clustering_skips_embeddings_and_notices_expiry(store, monkeypatch):
    from unittest.mock import Mock

    p = policy("cat")
    store.configure_retention(enabled=True, expected_revision=store.revision)
    store.register_policy(p)
    sample = store.observe(evidence("one", species="cat"), p)
    assert store.cluster_pending()["processed"] == 1
    plan = Mock(wraps=store._cluster_plan)
    monkeypatch.setattr(store, "_cluster_plan", plan)
    assert store.cluster_pending()["processed"] == 0
    plan.assert_not_called()
    store.observe(evidence("two", species="cat"), p)
    assert store.cluster_pending()["processed"] == 2
    store._connection.execute("UPDATE observation SET created_at=0 WHERE id=?", (sample.observation_id,))
    assert store.cluster_pending()["processed"] == 1
    assert plan.call_count == 2


def test_restore_interrupted_copy_can_retry(tmp_path, store, monkeypatch):
    import os
    enroll(store)
    backup, destination = tmp_path / "backup", tmp_path / "destination"
    store.backup_to(backup)
    def fail(_):
        raise OSError("injected write failure")
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail)
        with pytest.raises(OSError, match="injected write"):
            IdentityStore.restore_backup(backup, destination, scope=store.scope)
    assert list(destination.iterdir()) == []
    restored = IdentityStore.restore_backup(backup, destination, scope=store.scope)
    try:
        assert restored.list_identities() == store.list_identities()
    finally:
        restored.close()


def test_restore_rejects_unreadable_activity_reference(tmp_path, store):
    store.activity_authorized = lambda _: True
    store.observe(evidence(), None, activity_reference={"occurrence_id": "activity"})
    store._connection.execute("UPDATE activity_reference SET reference=?", (b"broken-record",))
    backup, destination = tmp_path / "backup", tmp_path / "destination"
    store.backup_to(backup)
    with pytest.raises(IdentityConflict, match="backup"):
        IdentityStore.restore_backup(backup, destination, scope=store.scope)
    assert not destination.exists()
