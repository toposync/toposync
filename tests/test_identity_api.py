from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

from toposync.app import create_app
import toposync.extensions.manager as manager
from toposync_ext_vision.plugin import VisionExtension


class VisionEntryPoint:
    name = "vision"
    value = "toposync_ext_vision.plugin:VisionExtension"

    def load(self):
        return VisionExtension


def test_recognition_options_match_extraction_without_loading_models_or_gallery(client, monkeypatch):
    from toposync_ext_vision.identity.extraction import IdentityExtractor
    from toposync_ext_vision.identity.pipelines import IdentityEvidenceConfig
    from toposync_ext_vision.registry.manifests import build_default_model_registry

    def forbidden(*args, **kwargs):
        raise AssertionError("Model execution must not occur while choosing calibration")

    monkeypatch.setattr(IdentityExtractor, "process_specification", forbidden)
    response = client.get("/api/vision/identities/recognition-options")
    assert response.status_code == 200, response.text
    choices = response.json()["choices"]
    assert {item["species"] for item in choices} == {"person", "cat", "dog"}
    registry = build_default_model_registry()
    defaults = IdentityEvidenceConfig()
    for choice in choices:
        person = choice["species"] == "person"
        model = registry.get_manifest(defaults.person_model_id if person else defaults.pet_model_id)
        extractor = IdentityExtractor(model, face_detector=registry.get_manifest(defaults.face_detector_model_id) if person else None)
        assert choice["embedding_space"] == extractor.embedding_space
        assert set(choice) == {"species", "embedding_space", "model_name"}
    client.post("/api/auth/logout")
    assert client.get("/api/vision/identities/recognition-options").status_code == 401


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "enforced")
    monkeypatch.setattr(manager, "_iter_entry_points", lambda _: [VisionEntryPoint()])
    with TestClient(create_app()) as value:
        setup = value.post(
            "/api/auth/setup",
            json={
                "username": "owner",
                "display_name": "Owner",
                "password": "password123",
                "device_label": "test",
            },
        )
        assert setup.status_code == 200
        yield value


def test_identity_api_persists_rename_and_undo_without_exposing_biometry(client):
    assert client.get("/api/vision/identities").json()["revision"] == 0
    created = client.post(
        "/api/vision/identities/curation",
        json={
            "action": "create",
            "values": {"name": "Ágata", "species": "cat"},
            "request_key": "create",
            "expected_revision": 0,
        },
    )
    assert created.status_code == 200, created.text
    identity_id = created.json()["identity_id"]
    renamed = client.post(
        "/api/vision/identities/curation",
        json={
            "action": "rename",
            "values": {"identity_id": identity_id, "name": "Ágata da casa"},
            "request_key": "rename",
            "expected_revision": 1,
        },
    )
    assert renamed.status_code == 200
    assert (
        client.get("/api/vision/identities?search=ágata").json()["identities"][0]["name"]
        == "Ágata da casa"
    )
    undo = client.post(
        f"/api/vision/identities/history/{renamed.json()['operation_id']}/undo",
        json={"expected_revision": 2},
    )
    assert undo.status_code == 200
    assert client.get("/api/vision/identities").json()["identities"][0]["name"] == "Ágata"
    assert "vector" not in client.get("/api/vision/identities").text


def test_album_preferences_are_personal_idempotent_and_independent_of_curation(client):
    path = "/api/vision/identities"
    profile = client.post(path + "/curation", json={
        "action": "create", "values": {"name": "Nina", "species": "cat"},
        "request_key": "album-nina", "expected_revision": 0,
    }).json()["identity_id"]
    for _ in range(2):
        assert client.put(f"{path}/{profile}/favorite", json={"favorite": True}).status_code == 200
        assert client.put(path + "/preferences/order", json={"order": "favorites_first"}).status_code == 200
    album = client.get(path).json()
    assert album["revision"] == 1
    assert album["album"] == {"order": "favorites_first", "personal": True}
    assert album["identities"][0]["favorite"] is True
    assert client.put(path + "/missing/favorite", json={"favorite": False}).status_code == 404
    client.post("/api/access/users", json={"username": "other-owner", "role": "owner", "password": "password123"})
    client.post("/api/auth/logout")
    assert client.post("/api/auth/login", json={"username": "other-owner", "password": "password123"}).status_code == 200
    other = client.get(path).json()
    assert album["viewer_scope"] and other["viewer_scope"] != album["viewer_scope"]
    assert client.get(path).json()["viewer_scope"] == other["viewer_scope"]
    assert other["identities"][0]["favorite"] is False
    assert other["album"]["order"] == "name"
    client.post("/api/auth/logout")
    assert client.put(f"{path}/{profile}/favorite", json={"favorite": True}).status_code == 401


def test_album_ingress_preferences_require_stable_trusted_id(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "ingress"))
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "home_assistant_ingress")
    monkeypatch.setenv("TOPOSYNC_AUTH_INGRESS_TRUSTED_IPS", "testclient")
    monkeypatch.setattr(manager, "_iter_entry_points", lambda _: [VisionEntryPoint()])
    path = "/api/vision/identities"
    with TestClient(create_app()) as client:
        first = {"x-remote-user-id": "a", "x-remote-user-name": "shared"}
        second = {"x-remote-user-id": "b", "x-remote-user-name": "shared"}
        transient = {"x-remote-user-name": "shared"}
        assert client.put(path + "/preferences/order", headers=first, json={"order": "favorites_first"}).status_code == 200
        assert client.get(path, headers=first).json()["album"] == {"order": "favorites_first", "personal": True}
        assert client.get(path, headers=second).json()["album"] == {"order": "name", "personal": True}
        assert client.get(path, headers=transient).json()["viewer_scope"] is None
        assert client.get(path, headers=first).json()["viewer_scope"] != client.get(path, headers=second).json()["viewer_scope"]
        assert client.get(path, headers=transient).json()["album"]["personal"] is False
        assert client.put(path + "/preferences/order", headers=transient, json={"order": "name"}).status_code == 403


def test_identity_api_rejects_stale_writes_and_missing_images(client):
    body = {
        "action": "create",
        "values": {"name": "Cão", "species": "dog"},
        "request_key": "first",
        "expected_revision": 0,
    }
    assert client.post("/api/vision/identities/curation", json=body).status_code == 200
    assert (
        client.post(
            "/api/vision/identities/curation", json={**body, "request_key": "second"}
        ).status_code
        == 409
    )
    assert client.get("/api/vision/identities/observations/missing/image").status_code == 404
    assert client.get("/api/vision/identities/occurrences/missing").status_code == 404


def test_identity_api_requires_authentication_for_every_surface(client):
    client.cookies.clear()
    for path in [
        "",
        "/observations",
        "/history",
        "/observations/missing/image",
        "/occurrences/missing",
        "/missing/notifications",
    ]:
        assert client.get("/api/vision/identities" + path).status_code == 401
    assert client.post("/api/vision/identities/curation", json={}).status_code == 401
    assert client.delete("/api/vision/identities/missing").status_code == 401


def test_restricted_user_cannot_correlate_identity_across_private_camera(client):
    from toposync_ext_vision.identity.contracts import IdentityEvidence, RecognitionPolicy
    from toposync_ext_vision.identity.store import IdentityStore

    gallery = IdentityStore(
        client.app.state.config_store.paths.data_dir / "identities", scope="installation"
    )
    policy = RecognitionPolicy(
        species="person",
        embedding_space="test-space",
        acceptance_similarity=0.9,
        suggestion_similarity=0.7,
        competitor_margin=0.1,
        clustering_similarity=0.9,
        calibration_revision="synthetic-test",
        automatic_enabled=True,
    )

    def sample(occurrence, camera):
        return IdentityEvidence(
            species="person",
            occurrence_id=occurrence,
            source_id=camera,
            camera_id=camera,
            capture_id=occurrence,
            observed_at=1,
            embedding_space="test-space",
            vector=(1.0,) + (0.0,) * 15,
            quality=0.9,
            reference_eligible=True,
            region=(0, 0, 1, 1),
        )

    reference = gallery.observe(sample("reference", "secret"), policy)
    identity = gallery.curate(
        action="identify",
        values={
            "name": "Private identity",
            "species": "person",
            "observation_ids": [reference.observation_id],
            "use_as_reference": True,
        },
        actor="owner",
        request_key="enroll",
        expected_revision=0,
    )["identity_id"]
    gallery.observe(sample("public-visit", "public"), policy)
    for camera in ("public", "secret"):
        diagnostic = gallery.no_evidence(f"first-failure-{camera}", observed_at=1, species="person",
                                         camera_id=camera, status="unavailable", reason="inference_timeout")
        assert diagnostic.observation_id is None
        gallery.close_occurrence(diagnostic.occurrence_id)
    # More than a page of inaccessible recent frames must not hide the older public visit.
    for index in range(105):
        gallery.observe(sample(f"secret-{index}", "secret"), policy)
    gallery.close()
    grouped, _ = client.app.state.notifications.store.upsert(type="event", title="Public group", payload={
        "access_scope": {"complete": True, "camera_ids": ["public"], "area_ids": []},
        "data": {"camera_id": "public", "subject": {"type": "group_event", "members": [
            {"recognition_occurrence_id": "public-visit", "category": "person"}]}}})
    group_path = f"/api/vision/identities/notifications/{grouped.id}/group-summary"
    assert client.get(group_path).json()["names"] == ["Private identity"]
    user = client.post(
        "/api/access/users",
        json={
            "username": "limited",
            "display_name": "Limited",
            "role": "member",
            "password": "password123",
        },
    )
    assert user.status_code == 200, user.text
    for action, resource, include in [
        ("core:extension:use", "core:extension", ["com.toposync.vision"]),
        ("vision:identities:read", "core:extension", ["com.toposync.vision"]),
        ("core:camera:read", "core:camera", ["public"]),
    ]:
        response = client.post(
            f"/api/access/users/{user.json()['id']}/grants",
            json={"action": action, "resource_type": resource, "include": include, "exclude": []},
        )
        assert response.status_code == 200, response.text
    assert (
        client.post(
            "/api/auth/login",
            json={"username": "limited", "password": "password123", "device_label": "test"},
        ).status_code
        == 200
    )
    concealed = client.get(group_path)
    assert concealed.status_code == 404
    assert "Private identity" not in concealed.text
    assert client.put(f"/api/vision/identities/{identity}/favorite", json={"favorite": True}).status_code == 404
    assert client.get("/api/vision/identities").json()["identities"] == []
    assert client.get("/api/vision/identities").json()["permissions"] == {
        "curate": False,
        "history": False,
    }
    response = client.get("/api/vision/identities/observations")
    assert response.status_code == 200
    assert client.get("/api/vision/identities/occurrences/first-failure-secret").status_code == 403
    public = client.get("/api/vision/identities/occurrences/first-failure-public").json()
    assert public["closed"] and not public["editable"] and public["decision"]["reason"] == "inference_timeout"
    assert public["identities"] == public["observations"] == []
    assert len(response.json()["observations"]) == 1
    assert response.json()["observations"][0]["editable"] is False
    assert identity not in response.text
    assert (
        client.get(f"/api/vision/identities/observations?identity_id={identity}").status_code == 403
    )
    assert client.get("/api/vision/identities/occurrences/public-visit").status_code == 403
    assert client.get("/api/vision/identities/occurrences/public-visit/summary").status_code == 403
    assert client.get("/api/vision/identities/occurrences/first-failure-secret/summary").status_code == 403
    assert client.get("/api/vision/identities/occurrences/first-failure-public/summary").json() == {
        "closed": True, "name": None,
    }
    assert (
        client.get(
            f"/api/vision/identities/observations/{reference.observation_id}/context"
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/api/vision/identities/observations/{reference.observation_id}/image"
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/vision/identities/curation",
            json={
                "action": "create",
                "values": {"name": "No access", "species": "person"},
                "expected_revision": 1,
                "request_key": "unauthorized",
            },
        ).status_code
        == 403
    )


@pytest.mark.parametrize("mutation", ["reference", "unassign", "identify"])
@pytest.mark.parametrize("camera_include,camera_exclude", [(["public"], []), (["*"], ["secret"])])

def test_camera_scope_survives_unassignment_and_protects_implicit_curation(
    client, mutation, camera_include, camera_exclude
):
    from toposync_ext_vision.identity.store import IdentityStore
    from test_identity_store import evidence, policy

    gallery = IdentityStore(
        client.app.state.config_store.paths.data_dir / "identities", scope="installation"
    )
    private = gallery.observe(
        evidence("private").model_copy(update={"camera_id": "secret"}), policy()
    )
    identity = gallery.curate(
        action="identify",
        values={
            "name": "Private identity",
            "species": "person",
            "observation_ids": [private.observation_id],
            "use_as_reference": True,
        },
        actor="owner",
        request_key="private",
        expected_revision=gallery.revision,
    )["identity_id"]
    public = gallery.observe(
        evidence("public").model_copy(update={"camera_id": "public"}), policy()
    )
    gallery.curate(
        action="assign",
        values={"identity_id": identity, "observation_ids": [public.observation_id]},
        actor="owner",
        request_key="public",
        expected_revision=gallery.revision,
    )
    # Reproduce a historical association after the current decision has abstained.
    gallery.observe(
        evidence("historical").model_copy(update={"camera_id": "public"}), policy()
    )
    gallery.no_evidence(
        "historical", observed_at=2, status="unavailable", reason="model_unavailable"
    )
    orphan = gallery.observe(evidence("orphan").model_copy(update={"camera_id": "secret"}), None)
    orphan_id = gallery.curate(
        action="identify",
        values={
            "name": "Restricted orphan",
            "species": "person",
            "observation_ids": [orphan.observation_id],
        },
        actor="owner",
        request_key="orphan",
        expected_revision=gallery.revision,
    )["identity_id"]
    gallery.curate(
        action="unassign",
        values={"observation_ids": [orphan.observation_id]},
        actor="owner",
        request_key="unassign-orphan",
        expected_revision=gallery.revision,
    )
    empty_id = gallery.curate(
        action="create",
        values={"name": "Unscoped", "species": "person"},
        actor="owner",
        request_key="empty",
        expected_revision=gallery.revision,
    )["identity_id"]
    standalone_id = gallery.curate(
        action="create",
        values={"name": "Legacy unscoped", "species": "person"},
        actor="owner",
        request_key="standalone",
        expected_revision=gallery.revision,
    )["identity_id"]
    public_only = gallery.observe(
        evidence("public-only").model_copy(update={"camera_id": "public"}), None
    )
    merged_id = gallery.curate(
        action="identify",
        values={
            "name": "Public target",
            "species": "person",
            "observation_ids": [public_only.observation_id],
        },
        actor="owner",
        request_key="public-target",
        expected_revision=gallery.revision,
    )["identity_id"]
    gallery.curate(
        action="merge",
        values={"source_id": empty_id, "target_id": merged_id},
        actor="owner",
        request_key="merge-unscoped",
        expected_revision=gallery.revision,
    )
    revision = gallery.revision
    gallery.close()
    # Persisted provenance must survive a restart without mutable associations.
    gallery = IdentityStore(
        client.app.state.config_store.paths.data_dir / "identities", scope="installation"
    )
    assert gallery.camera_ids(identity_id=orphan_id) == {"secret"}
    user = client.post(
        "/api/access/users",
        json={
            "username": "curator",
            "display_name": "Curator",
            "role": "member",
            "password": "password123",
        },
    )
    assert user.status_code == 200
    for action, resource, include in [
        ("core:extension:use", "core:extension", ["com.toposync.vision"]),
        ("vision:identities:read", "core:extension", ["com.toposync.vision"]),
        ("vision:identities:write", "core:extension", ["com.toposync.vision"]),
        ("core:camera:read", "core:camera", camera_include),
    ]:
        assert (
            client.post(
                f"/api/access/users/{user.json()['id']}/grants",
                json={
                    "action": action,
                    "resource_type": resource,
                    "include": include,
                    "exclude": camera_exclude if resource == "core:camera" else [],
                },
            ).status_code
            == 200
        )
    assert (
        client.post(
            "/api/auth/login",
            json={"username": "curator", "password": "password123", "device_label": "test"},
        ).status_code
        == 200
    )
    listing = client.get("/api/vision/identities")
    assert listing.status_code == 200 and listing.json()["identities"] == []
    from toposync_ext_ai.history_answer import install_history_answer_routes
    install_history_answer_routes(client.app, client.app.state.services, object())
    for restricted in (identity, orphan_id, standalone_id, merged_id):
        assert client.put(f"/api/vision/identities/{restricted}/portrait", json={
            "observation_id": None, "previous_observation_id": None, "expected_revision": revision,
        }).status_code == 403
        denied = client.get("/api/vision/identities/history-scope", params={"identity_id": restricted})
        assert denied.status_code == 403
        assert "occurrences" not in denied.json()
        history = client.get(f"/api/vision/identities/{restricted}/notifications")
        assert history.status_code == 403
        assert "notifications" not in history.json()
        answer = client.post("/api/ai/history/answer", json={"question": "pessoa", "identity_id": restricted})
        assert answer.status_code == 403
        assert "notifications" not in answer.json()
    for restricted in (standalone_id, merged_id):
        assert (
            client.post(
                "/api/vision/identities/curation",
                json={
                    "action": "rename",
                    "values": {"identity_id": restricted, "name": "Forbidden"},
                    "request_key": "forbidden-scope",
                    "expected_revision": revision,
                },
            ).status_code
            == 403
        )
        assert (
            client.request(
                "DELETE",
                f"/api/vision/identities/{restricted}",
                json={"expected_revision": revision},
            ).status_code
            == 403
        )

    history = client.get("/api/vision/identities/occurrences/historical")
    assert history.status_code == 200 and identity not in history.text
    assert history.json()["observations"][0]["identity_id"] is None
    response = client.post(
        "/api/vision/identities/curation",
        json={
            "action": mutation,
            "values": {
                "observation_ids": [public.observation_id],
                **(
                    {"enabled": True}
                    if mutation == "reference"
                    else {"name": "Replacement", "species": "person"}
                    if mutation == "identify"
                    else {}
                ),
            },
            "request_key": "forbidden",
            "expected_revision": revision,
        },
    )
    assert response.status_code == 403
    assert gallery.revision == revision
    assert not next(item for item in gallery.observations() if item["id"] == public.observation_id)[
        "reference"
    ]
    assert (
        client.post(
            "/api/vision/identities/curation",
            json={
                "action": "rename",
                "values": {"identity_id": orphan_id, "name": "Leaked"},
                "request_key": "forbidden-rename",
                "expected_revision": revision,
            },
        ).status_code
        == 403
    )
    assert (
        client.request(
            "DELETE", f"/api/vision/identities/{orphan_id}", json={"expected_revision": revision}
        ).status_code
        == 403
    )
    gallery.close()


def test_photo_pagination_validation_and_stale_selection(client):
    from toposync_ext_vision.identity.store import IdentityStore
    from test_identity_store import evidence, policy

    gallery = IdentityStore(
        client.app.state.config_store.paths.data_dir / "identities", scope="installation"
    )
    identifiers = [
        gallery.observe(evidence(f"visit-{index}"), policy()).observation_id for index in range(3)
    ]
    first = client.get("/api/vision/identities/observations?limit=2").json()
    assert [item["id"] for item in first["observations"]] == list(reversed(identifiers))[0:2]
    second = client.get(
        "/api/vision/identities/observations", params={"cursor": first["next_cursor"], "limit": 2}
    )
    assert second.status_code == 200
    assert [item["id"] for item in second.json()["observations"]] == identifiers[:1]
    assert second.json()["next_cursor"] is None
    for parameters in ({"limit": 101}, {"limit": 0}, {"cursor": "tampered"}, {"species": "bird"}):
        assert (
            client.get("/api/vision/identities/observations", params=parameters).status_code == 422
        )
    gallery.curate(
        action="identify",
        values={"name": "Ana", "species": "person", "observation_ids": [identifiers[0]]},
        actor="owner",
        request_key="named",
        expected_revision=gallery.revision,
    )
    assert (
        client.get(
            "/api/vision/identities/observations", params={"cursor": first["next_cursor"]}
        ).status_code
        == 409
    )
    assert (
        len(
            client.get("/api/vision/identities/observations?unassigned=true").json()["observations"]
        )
        == 2
    )
    gallery.close()


@pytest.mark.parametrize(
    "action,values",
    [
        ("rename", {"identity_id": [], "name": "Name"}),
        ("create", {"name": 123, "species": "person"}),
        ("create", {"name": "Name", "species": "bird"}),
        ("create", {"name": "Name", "species": "person", "unexpected": True}),
        ("identify", {"observation_ids": ["sample"]}),
        ("identify", {"observation_ids": ["sample"], "identity_id": "existing", "name": "Other"}),
        (
            "assign",
            {"observation_ids": ["sample"], "identity_id": "existing", "use_as_reference": "false"},
        ),
        ("reference", {"observation_ids": ["sample"], "enabled": "false"}),
        ("reference", {"observation_ids": [], "enabled": True}),
        ("merge", {"source_id": {}, "target_id": "target"}),
    ],
)
def test_curation_validates_action_values_before_access_or_database(client, action, values):
    response = client.post(
        "/api/vision/identities/curation",
        json={"action": action, "values": values, "expected_revision": 0, "request_key": "invalid"},
    )
    assert response.status_code == 422, response.text
    assert client.get("/api/vision/identities").json()["revision"] == 0
    assert client.get("/api/vision/identities").json()["identities"] == []


def test_occurrence_names_are_bounded_to_current_identity_and_refresh_after_rename(client):
    from toposync_ext_vision.identity.store import IdentityStore
    from test_identity_store import evidence, policy, curate

    gallery = IdentityStore(
        client.app.state.config_store.paths.data_dir / "identities", scope="installation"
    )
    try:
        observed = gallery.observe(evidence("summary-visit"), policy())
        identity = curate(
            gallery,
            "identify",
            {
                "name": "Visible name",
                "species": "person",
                "observation_ids": [observed.observation_id],
            },
        )["identity_id"]
        unrelated = curate(
            gallery, "create", {"name": "Unrelated private name", "species": "person"}
        )["identity_id"]
        response = client.get("/api/vision/identities/occurrences/summary-visit")
        assert response.status_code == 200
        assert [(item["id"], item["name"]) for item in response.json()["identities"]] == [
            (identity, "Visible name")
        ]
        assert unrelated not in response.text and "Unrelated private name" not in response.text
        summary_url = "/api/vision/identities/occurrences/summary-visit/summary"
        summary = client.get(summary_url)
        assert summary.status_code == 200
        assert summary.headers["cache-control"] == "private, no-store"
        assert summary.json() == {"name": "Visible name", "closed": False}
        scope_response = client.get("/api/vision/identities/history-scope", params={"identity_id": identity})
        assert scope_response.status_code == 200
        assert scope_response.headers["cache-control"] == "private, no-store"
        scope = scope_response.json()
        assert scope["association"] == "human"
        assert [(item["occurrence_id"], item["provenance"]) for item in scope["occurrences"]] == [("summary-visit", "human")]
        assert all(key not in scope_response.text for key in ("Visible name", "Unrelated private name", "candidate_ids", "vector", "embedding", "crop"))
        assert client.get("/api/vision/identities/history-scope", params={"identity_id": identity, "association": "suggested"}).status_code == 422
        assert "vector" not in response.text
        curate(gallery, "rename", {"identity_id": identity, "name": "Updated name"})
        refreshed = client.get("/api/vision/identities/occurrences/summary-visit").json()
        assert refreshed["identities"][0]["name"] == "Updated name"
        gallery.close_occurrence("summary-visit")
        assert client.get(summary_url).json() == {"name": "Updated name", "closed": True}
        assert client.get("/api/vision/identities/occurrences/absent/summary").status_code == 404
    finally:
        gallery.close()


def test_private_spatial_context_api_requires_access_and_exposes_no_embedding(client):
    from test_identity_spatial import mapped
    from test_identity_store import evidence
    from toposync_ext_vision.identity.spatial import spatial_context
    from toposync_ext_vision.identity.store import IdentityStore

    store = IdentityStore(
        client.app.state.config_store.paths.data_dir / "identities", scope="installation"
    )
    decision = store.observe(
        evidence().model_copy(update={"spatial_context": spatial_context(mapped())}), None
    )
    path = f"/api/vision/identities/observations/{decision.observation_id}/context"
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json()["spatial_context"]["position"] == [1, 2]
    assert "vector" not in response.text and "identity_id" not in response.text
    store.close()
    client.cookies.clear()
    assert client.get(path).status_code == 401


def test_retention_policy_requires_explicit_boolean_current_revision_and_auth(client):
    url = "/api/vision/identities/retention"
    preview = client.get(url + "-preview").json()
    assert not preview["enabled"]
    assert client.put(url, json={"enabled": "true", "expected_revision": 0}).status_code == 422
    assert client.put(url, json={"enabled": True, "expected_revision": 0}).status_code == 200
    assert client.get(url + "-preview").json()["enabled"] is True
    assert client.put(url, json={"enabled": False, "expected_revision": 0}).status_code == 409
    assert client.put(url, json={"enabled": False, "expected_revision": 1}).status_code == 200
    client.cookies.clear()
    assert client.put(url, json={"enabled": True, "expected_revision": 2}).status_code == 401


def test_retention_cannot_erase_unauthorized_visit_after_its_photo_expired(client):
    import time
    from toposync_ext_vision.identity.store import IdentityStore
    from test_identity_store import evidence, policy
    gallery = IdentityStore(client.app.state.config_store.paths.data_dir / "identities", scope="installation")
    try:
        gallery.observe(evidence("private").model_copy(update={"camera_id": "secret"}), policy())
        gallery.configure_retention(enabled=True, expected_revision=gallery.revision)
        gallery.apply_retention(now=time.time() + 8 * 86400)
        gallery.configure_retention(enabled=False, expected_revision=gallery.revision)
        revision = gallery.revision
    finally:
        gallery.close()
    member = client.post("/api/access/users", json={"username": "curator", "display_name": "Curator", "role": "member", "password": "password123"})
    assert member.status_code == 200
    for action, resource, include in [
        ("core:extension:use", "core:extension", ["com.toposync.vision"]),
        ("vision:identities:read", "core:extension", ["com.toposync.vision"]),
        ("vision:identities:write", "core:extension", ["com.toposync.vision"]),
        ("core:camera:read", "core:camera", ["public"]),
    ]:
        assert client.post(f"/api/access/users/{member.json()['id']}/grants", json={"action": action, "resource_type": resource, "include": include, "exclude": []}).status_code == 200
    assert client.post("/api/auth/login", json={"username": "curator", "password": "password123", "device_label": "test"}).status_code == 200
    assert client.get("/api/vision/identities/occurrences/private").status_code == 403
    assert client.get("/api/vision/identities/retention-preview").status_code == 403
    assert client.put("/api/vision/identities/retention", json={"enabled": True, "expected_revision": revision}).status_code == 403


def _history_fixture(client):
    from toposync_ext_vision.identity.store import IdentityStore
    from test_identity_store import enroll
    gallery = IdentityStore(client.app.state.config_store.paths.data_dir / "identities", scope="installation")
    identity, _, _ = enroll(gallery)
    store = client.app.state.notifications.store
    single, _ = store.upsert(type="event", title="Pessoa", dedupe_key="single", payload={"data": {
        "camera_id": "camera", "recognition": {"occurrence_id": "enrollment"}}})
    group, _ = store.upsert(type="event", title="Pessoa em grupo", payload={"data": {
        "camera_id": "camera", "subject": {"type": "group_event", "members": [
            {"recognition_occurrence_id": "enrollment", "category": "person"}]}}})
    for index in range(260):
        store.upsert(type="event", title="Pessoa sem vínculo", payload={"data": {
            "camera_id": "camera", "recognition": {"occurrence_id": f"other-{index}"}}})
    store.upsert(type="event", title="Pessoa fonte incompatível", payload={"data": {
        "camera_id": "wrong-camera", "recognition": {"occurrence_id": "enrollment"}}})
    store.upsert(type="event", title="Pessoa silenciosa", payload={"priority": "silent", "data": {
        "camera_id": "camera", "recognition": {"occurrence_id": "enrollment"}}})
    for members in ["invalid json", [{"recognition_occurrence_id": "enrollment", "category": "cat"}], ["not an object"]]:
        store.upsert(type="event", title="Pessoa grupo inválido", payload={"data": {
            "camera_id": "camera", "subject": {"type": "group_event", "members": members}}})
    return gallery, identity, single, group


def test_group_summary_checks_every_member_and_returns_only_card_data(client):
    from test_identity_store import evidence, policy

    gallery, _, _, _ = _history_fixture(client)
    try:
        gallery.observe(evidence("stranger", vector=[0, 1] + [0] * 14), policy())
        gallery.close_occurrence("stranger")
        gallery.close_occurrence("enrollment")
    finally:
        gallery.close()
    member = {"recognition_occurrence_id": "enrollment", "category": "person"}
    stranger = {**member, "recognition_occurrence_id": "stranger"}
    def url(members, camera="camera", **subject_fields):
        record, _ = client.app.state.notifications.store.upsert(type="event", title="Group", payload={
            "data": {"camera_id": camera, "subject": {"type": "group_event", "members": members, **subject_fields}}})
        return f"/api/vision/identities/notifications/{record.id}/group-summary"
    path = url([member, member, stranger])
    response = client.get(path)
    assert response.status_code == 200
    assert response.json() == {"closed": True, "names": ["Ana"], "remaining": {"person": 1}}
    assert response.headers["cache-control"] == "private, no-store"
    for invalid in [url([member], "other"), url([member, {**stranger, "category": "dog"}]),
                    url([member, {"category": "person"}]), url([member], category_summary={"member_count": 3})]:
        assert client.get(invalid).status_code == 404
    client.post("/api/auth/logout")
    assert client.get(path).status_code == 401


def test_identity_notification_retrieval_scopes_before_limit_and_optional_ai_fallback(client):
    gallery, identity, single, group = _history_fixture(client)
    try:
        path = f"/api/vision/identities/{identity}/notifications"
        response = client.get(path, params={"query": "pessoa", "limit": 1})
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "private, no-store"
        result = response.json()
        assert [item["id"] for item in result["notifications"]] == [group.id]
        page = client.get(path, params={"before": result["next_cursor"], "limit": 1}).json()
        assert [item["id"] for item in page["notifications"]] == [single.id]
        for mode in ("text", "visual"):
            result = client.get(path, params={"query": "pessoa", "mode": mode}).json()
            assert {item["id"] for item in result["notifications"]} == {single.id, group.id}
            assert result["search"]["status"] == "degraded"
        assert client.get(path, params={"data_filter": '{"camera_id":"other"}'}).json()["notifications"] == []
        assert client.get(path, params={"data_filter": '{"camera_id":7}'}).status_code == 422
        assert identity not in client.get("/api/notifications").text
        assert client.app.state.notifications.store.list(notification_ids=[])[0] == []
        from test_identity_store import curate
        empty_identity = curate(gallery, "create", {"name": "Sem associação", "species": "cat"})["identity_id"]
        empty = client.get(f"/api/vision/identities/{empty_identity}/notifications", params={"query": "pessoa", "mode": "visual"})
        assert empty.status_code == 200
        assert empty.json()["notifications"] == []
        assert empty.json()["search"]["reason"] == "no_associated_notifications"
    finally:
        gallery.close()


@pytest.mark.parametrize("change", ["association", "notification_reference"])
def test_identity_retrieval_rechecks_association_and_notification_after_search(client, change):
    from test_identity_store import curate
    gallery, identity, single, group = _history_fixture(client)
    try:
        async def mutate(**parameters):
            assert set(parameters["notification_ids"]) == {single.id, group.id}
            result, _ = await client.app.state.notifications.list(**parameters)
            if change == "association":
                observation = next(item for item in gallery.observations() if item["occurrence_id"] == "enrollment")
                curate(gallery, "unassign", {"observation_ids": [observation["id"]]})
            else:
                client.app.state.notifications.store.upsert(type="event", title="Pessoa", dedupe_key="single",
                    payload={"data": {"camera_id": "camera", "recognition": {"occurrence_id": "different"}}})
            return {"notifications": result, "search": {"mode": "semantic_visual", "status": "ready"}}
        client.app.state.services.register("ai.search_visual_notifications", mutate)
        response = client.get(f"/api/vision/identities/{identity}/notifications", params={"query": "pessoa", "mode": "visual"})
        assert response.status_code == 409, response.text
        assert "notifications" not in response.json()
    finally:
        gallery.close()


@pytest.mark.parametrize("change", [None, "association", "notification_reference", "camera_filter"])
def test_assistant_identity_sources_are_revalidated_after_answer(client, change):
    import json
    from toposync_ext_ai.history_answer import install_history_answer_routes
    from toposync_ext_ai.text_embeddings import install_text_history_routes
    from test_identity_store import curate
    gallery, identity, single, group = _history_fixture(client)
    calls = []
    class Router:
        async def generate_local_json(self, **values):
            content = values["messages"][1]["content"]
            assert identity not in content
            assert "enrollment" not in content
            records = json.loads(content)["records"]
            assert set(records) == {single.id, group.id}
            calls.append(records)
            if change == "association":
                observation = next(item for item in gallery.observations() if item["occurrence_id"] == "enrollment")
                curate(gallery, "unassign", {"observation_ids": [observation["id"]]})
            elif change in {"notification_reference", "camera_filter"}:
                client.app.state.notifications.store.upsert(type="event", title="Pessoa", dedupe_key="single", payload={"data": {
                    "camera_id": "camera" if change == "notification_reference" else "other",
                    "recognition": {"occurrence_id": "different" if change == "notification_reference" else "enrollment"}}})
            return {"citations": [{"notification_id": single.id, "field": "title", "excerpt": records[single.id]["title"]}]}
    try:
        install_text_history_routes(client.app, client.app.state.services)
        install_history_answer_routes(client.app, client.app.state.services, Router())
        response = client.post("/api/ai/history/answer", json={"question": "pessoa", "identity_id": identity, "data_filter": {"camera_id": "camera"}})
        assert len(calls) == 1
        if change in {"association", "notification_reference"}:
            assert response.status_code == 409, response.text
            assert "notifications" not in response.json()
        else:
            assert response.status_code == 200, response.text
            result = response.json()
            assert response.headers["cache-control"] == "private, no-store"
            if change == "camera_filter":
                assert result["answer"] == {"status": "unavailable", "citations": []}
                assert [item["id"] for item in result["notifications"]] == [group.id]
            else:
                assert result["answer"]["status"] == "extractive"
                assert {item["id"] for item in result["notifications"]} == {single.id, group.id}
    finally:
        gallery.close()


def test_assistant_empty_identity_never_calls_embedding_or_answer_model(client):
    from toposync_ext_ai.history_answer import install_history_answer_routes
    from toposync_ext_vision.identity.store import IdentityStore
    from test_identity_store import curate
    gallery = IdentityStore(client.app.state.config_store.paths.data_dir / "identities", scope="installation")
    try:
        identity = curate(gallery, "create", {"name": "Sem visitas", "species": "cat"})["identity_id"]
        # No AI retrieval services or model methods exist in this installation.
        install_history_answer_routes(client.app, client.app.state.services, object())
        response = client.post("/api/ai/history/answer", json={"question": "gato", "identity_id": identity})
        assert response.status_code == 200, response.text
        assert response.json()["notifications"] == []
        assert response.json()["search"]["reason"] == "no_associated_notifications"
    finally:
        gallery.close()


def test_reidentifying_visit_preserves_only_references_already_approved_for_that_profile(client):
    from test_identity_store import evidence, policy

    gallery = client.portal.call(client.app.state.services.call, "vision.identity.store")
    original = gallery.observe(evidence("curated", species="cat"), None)
    identity_url = "/api/vision/identities"
    def identify(selection, **choice):
        response = client.post(identity_url + "/curation", json={
            "action": "identify", "expected_revision": gallery.revision, "request_key": f"edit-{gallery.revision}",
            "values": {"observation_ids": selection, **choice},
        })
        assert response.status_code == 200, response.text
        return response.json()

    identity = identify([original.observation_id], name="Amora", species="cat", use_as_reference=True)["identity_id"]
    reused = gallery.observe(evidence("curated", species="cat", capture="another", observed_at=2), None)
    selected = [original.observation_id, reused.observation_id]
    identify(selected, identity_id=identity, use_as_reference=False)
    items = client.get(identity_url + "/occurrences/curated").json()["observations"]
    assert {row["id"] for row in items if row["reference"]} == {original.observation_id}
    assert gallery.observe(evidence("return", species="cat"), policy("cat")).identity_id == identity
    moved = identify(selected, name="Lua", species="cat")
    assert not any(row["reference"] for row in client.get(identity_url + "/occurrences/curated").json()["observations"])
    assert gallery.observe(evidence("after-correction", species="cat"), policy("cat")).identity_id is None
    response = client.post(identity_url + "/history/" + moved["operation_id"] + "/undo",
                           json={"expected_revision": gallery.revision})
    assert response.status_code == 200, response.text
    assert gallery.observe(evidence("after-undo", species="cat"), policy("cat")).identity_id == identity


def test_identify_selects_individual_references_atomically(client):
    from io import BytesIO
    from PIL import Image
    from test_identity_store import evidence, policy

    store = client.portal.call(client.app.state.services.call, "vision.identity.store")
    image = BytesIO()
    Image.new("RGB", (32, 32)).save(image, format="JPEG")
    good = store.observe(evidence("visit", species="cat"), None, crop=image.getvalue()).observation_id
    other_vector = [0, 1] + [0] * 14
    partial = store.observe(evidence("visit", species="cat", capture="partial", vector=other_vector), None, crop=image.getvalue()).observation_id
    poor = store.observe(evidence("visit", species="cat", capture="poor", quality=False), None, crop=image.getvalue()).observation_id
    missing = store.observe(evidence("visit", species="cat", capture="missing"), None).observation_id
    assert good and partial and poor and missing
    base = "/api/vision/identities"
    revision = store.revision
    request = {"action": "identify", "request_key": "select-photos", "expected_revision": revision,
               "values": {"name": "Tama", "species": "cat", "observation_ids": [partial, good, poor, missing]}}
    def submit(**choices):
        return client.post(base + "/curation", json={**request, "values": {**request["values"], **choices}})

    for choices in ({"reference_observation_ids": [missing]}, {"reference_observation_ids": ["outside"]}, {"reference_observation_ids": [good, poor]},
                    {"reference_observation_ids": [good], "use_as_reference": True}):
        assert submit(**choices).status_code in {409, 422}
        assert store.revision == revision and not store.list_identities()

    saved = submit(reference_observation_ids=[good])
    assert saved.status_code == 200, saved.text
    assert submit(reference_observation_ids=[good]).json() == saved.json()
    identity = saved.json()["identity_id"]
    photos = client.get(base + "/occurrences/visit").json()["observations"]
    assert len(photos) == 4 and all(row["identity_id"] == identity for row in photos)
    assert {row["id"] for row in photos if row["reference"]} == {good}
    undo = client.post(base + "/history/" + saved.json()["operation_id"] + "/undo", json={"expected_revision": store.revision})
    assert undo.status_code == 200, undo.text
    assert not store.list_identities()
    request.update(request_key="after-undo", expected_revision=store.revision)
    identity = submit(reference_observation_ids=[good]).json()["identity_id"]
    assert store.observe(evidence("next", species="cat"), policy("cat")).identity_id == identity
    assert store.observe(evidence("different", species="cat", vector=other_vector), policy("cat")).status == "unknown"


def test_profile_portrait_requires_a_confirmed_photo_and_keeps_recognition_independent(client):
    from io import BytesIO
    from PIL import Image
    from test_identity_store import curate, enroll, evidence, policy

    gallery = client.portal.call(client.app.state.services.call, "vision.identity.store")
    identity, legacy, _ = enroll(gallery)
    jpg = BytesIO()
    Image.new("RGB", (32, 32)).save(jpg, format="JPEG")
    automatic = gallery.observe(evidence("unreviewed"), policy(), crop=jpg.getvalue())
    assert automatic.identity_id == identity
    base = "/api/vision/identities"
    def profile():
        return next(p for p in client.get(base).json()["identities"] if p["id"] == identity)

    def choose(photo, previous=None):
        return client.put(f"{base}/{identity}/portrait", json={
            "observation_id": photo, "previous_observation_id": previous,
            "expected_revision": gallery.revision,
        })

    assert profile()["representative_id"] is None
    assert choose(automatic.observation_id).status_code == 409
    assert choose(legacy.observation_id(gallery.scope)).status_code == 409
    photos = []
    for index in range(2):
        item = gallery.observe(evidence(f"reviewed-{index}"), None, crop=jpg.getvalue())
        curate(gallery, "assign", {"identity_id": identity, "observation_ids": [item.observation_id]})
        photos.append(item.observation_id)
    default, other = sorted(photos)
    assert profile()["representative_id"] == default and not profile()["portrait_selected"]
    revision = gallery.revision
    assert choose(other).status_code == 200
    assert choose(other).status_code == 200
    assert choose(default).status_code == 409
    assert profile()["representative_id"] == other and profile()["portrait_selected"]
    assert gallery.revision == revision and profile()["references"] == 1
    moved = curate(gallery, "unassign", {"observation_ids": [other]})
    assert profile()["representative_id"] == default and not profile()["portrait_selected"]
    stale_reset = client.put(f"{base}/{identity}/portrait", json={
        "observation_id": None, "previous_observation_id": other, "expected_revision": revision,
    })
    assert stale_reset.status_code == 409
    gallery.undo(moved["operation_id"], expected_revision=gallery.revision)
    assert profile()["representative_id"] == other and profile()["portrait_selected"]
    assert choose(None, other).status_code == 200
    assert profile()["representative_id"] == default and not profile()["portrait_selected"]
    assert choose(other).status_code == 200
    gallery.configure_retention(enabled=True, expected_revision=gallery.revision)
    gallery._connection.execute("UPDATE observation SET created_at=0 WHERE id=?", (other,))
    assert profile()["representative_id"] == default and not profile()["portrait_selected"]
    assert choose(other).status_code == 409
    gallery.apply_retention()
    assert gallery._connection.execute("SELECT 1 FROM profile_portrait").fetchone() is None
    client.post("/api/auth/logout")
    assert choose(default).status_code == 401


def test_profile_only_adds_retained_photos_as_references(client):
    from io import BytesIO
    from PIL import Image
    from test_identity_store import evidence, enroll

    gallery = client.portal.call(client.app.state.services.call, "vision.identity.store")
    identity, legacy, _ = enroll(gallery)
    legacy_id = legacy.observation_id(gallery.scope)
    jpeg = BytesIO()
    Image.new("RGB", (32, 32)).save(jpeg, format="JPEG")
    photo = gallery.observe(evidence("with-photo"), None, crop=jpeg.getvalue()).observation_id
    missing = gallery.observe(evidence("vector-only"), None).observation_id
    gallery.curate(action="assign", values={"identity_id": identity, "observation_ids": [photo, missing]},
                   actor="owner", request_key="associate", expected_revision=gallery.revision)
    base = "/api/vision/identities"
    def set_references(ids, enabled, key):
        return client.post(base + "/curation", json={
            "action": "reference", "request_key": key, "expected_revision": gallery.revision,
            "values": {"observation_ids": ids, "enabled": enabled},
        })
    revision = gallery.revision
    assert set_references([photo, missing], True, "mixed").status_code == 409
    assert gallery.revision == revision
    page = client.get(base + "/observations", params={"identity_id": identity}).json()["observations"]
    assert {item["id"]: item["has_image"] for item in page} == {legacy_id: False, photo: True, missing: False}
    assert {item["id"] for item in page if item["reference"]} == {legacy_id}
    assert set_references([photo], True, "add").status_code == 200
    assert set_references([legacy_id], False, "remove-legacy").status_code == 200
    assert set_references([legacy_id], True, "restore-without-photo").status_code == 409
    assert {item["id"] for item in gallery.observations(identity_id=identity) if item["reference"]} == {photo}


def test_closed_notification_can_confirm_a_merged_suggestion_and_undo_in_order(client):
    from test_identity_store import enroll, evidence, policy
    from toposync_ext_vision.identity.store import IdentityStore

    base = "/api/vision/identities"
    gallery = IdentityStore(client.app.state.config_store.paths.data_dir / "identities", scope="installation")
    try:
        source, _, _ = enroll(gallery)
        target, _, _ = enroll(gallery, name="Ana Maria", event="other", vector=[0, 1] + [0] * 14)
        visit = gallery.observe(evidence("visit"), policy(automatic=False))
        gallery.close_occurrence("visit")

        def edit(action, values):
            response = client.post(base + "/curation", json={
                "action": action, "values": values, "expected_revision": gallery.revision,
                "request_key": f"{action}-{gallery.revision}",
            })
            assert response.status_code == 200, response.text
            return response.json()["operation_id"]

        def undo(operation):
            return client.post(f"{base}/history/{operation}/undo", json={"expected_revision": gallery.revision})

        merge = edit("merge", {"source_id": source, "target_id": target})
        detail = client.get(base + "/occurrences/visit").json()
        assert detail["closed"] and detail["decision"]["candidate_ids"] == [target]
        assert [item["id"] for item in detail["identities"]] == [target]
        confirm = edit("identify", {"identity_id": target, "observation_ids": [visit.observation_id],
                                  "require_current_suggestion": True})
        assert undo(merge).status_code == 409
        assert client.get(base + "/occurrences/visit/summary").json()["name"] == "Ana Maria"
        assert undo(confirm).status_code == 200
        assert undo(merge).status_code == 200
        detail = client.get(base + "/occurrences/visit").json()
        assert detail["closed"] and detail["decision"]["candidate_ids"] == [source]
        assert detail["decision"]["identity_id"] is None
    finally:
        gallery.close()


def test_dismissing_a_withdrawn_suggestion_does_not_suppress_later_evidence(client):
    from test_identity_store import enroll, evidence, policy
    from toposync_ext_vision.identity.store import IdentityStore

    gallery = IdentityStore(client.app.state.config_store.paths.data_dir / "identities", scope="installation")
    try:
        identity, _, _ = enroll(gallery)
        review_policy = policy(automatic=False)
        first = gallery.observe(evidence("visit"), review_policy)
        assert first.candidate_ids == (identity,)
        revision = gallery.revision
        gallery.no_evidence("visit", observed_at=2, status="unobservable", reason="original_frame_required")
        body = {
            "action": "reject",
            "expected_revision": revision,
            "request_key": "dismiss-visible-suggestion",
            "values": {"observation_ids": [first.observation_id], "identity_id": identity,
                       "require_current_suggestion": True},
        }
        route = "/api/vision/identities/curation"
        assert client.post(route, json=body).status_code == 409
        assert gallery.revision == revision
        next_frame = gallery.observe(evidence("visit", capture="next", observed_at=3), review_policy)
        assert next_frame.candidate_ids == (identity,)
        body["values"]["observation_ids"] = [next_frame.observation_id]
        body["request_key"] = "dismiss-current-suggestion"
        assert client.post(route, json=body).status_code == 200
        assert not gallery.decision("visit").candidate_ids
    finally:
        gallery.close()
