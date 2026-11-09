"""Point editing and inventory use real persistence/geometry, without camera motion."""

from copy import deepcopy
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image
import pytest

from toposync_ext_cameras.panorama import PanoramaService
from toposync_ext_cameras.panorama_points import register_panorama_points_routes
from toposync_ext_cameras.processing.panorama_mapping import panorama_pixel_to_ray
from toposync_ext_cameras.source_panorama import _geometry_identity, _identity


BASE = "/api/cameras/cameras/camera/sources/main/panorama/points"
ARTIFACT = "a" * 32
POINT = "b" * 32
QUERY = {"artifact_id": ARTIFACT, "revision": 1}
CROP = {"u_start": 0, "u_width": 1, "v_start": 0, "v_height": 1}


def environment(tmp_path):
    app = FastAPI()
    app.state.config_store = SimpleNamespace(paths=SimpleNamespace(data_dir=tmp_path))
    source = {"id": "main", "enabled": True, "origin": {"type": "onvif_profile", "profile_token": "profile"},
              "metadata": {"panorama": {"active": {"artifact_id": ARTIFACT, "crop": CROP, "crop_revision": 1}}}}
    camera = {"id": "camera", "enabled": True, "sources": [source], "control": {"type": "onvif"}}
    requirements = []

    def authorize(request, camera_id, *, control=False, write=False):
        assert camera_id == "camera"
        actions = ["core:camera:read"] + (["core:settings:write"] if write else [])
        assert not control
        requirements.extend(actions)
        if request.headers.get("x-deny") in actions:
            raise HTTPException(403, "Denied")

    async def context(camera_id, source_id, request):
        if camera_id != camera["id"] or source_id != source["id"]:
            raise HTTPException(404, "Unknown source")
        return {}, camera, source

    app.state.camera_source_panorama = SimpleNamespace(_authorize=authorize, _context=context)
    panorama = PanoramaService(app, None, None, None, None)
    directory = panorama.root.parent / "source-panorama" / "artifacts" / ARTIFACT
    directory.mkdir(parents=True)
    identity = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
    algorithm = "automatic_rotation_brown_v3"
    model = {"algorithm_version": algorithm, "status": "estimated_for_visual_panorama_only",
             "reference_frame": "estimated_presentation_right_down_forward_SO3_then_canonical_panorama_basis",
             "presentation": {"rotation_matrix": identity}, "captures": [{"rotation_matrix": identity}]}
    artifact = {"id": ARTIFACT, "camera_id": "camera", "source_id": "main", "revision": 1,
                "algorithm_version": algorithm, "status": "ready", "width": 16, "height": 8,
                "quality": {"status": "ready", "reasons": []}, "quality_approved": True,
                "_identity": _identity(camera, source), "_geometry_identity": _geometry_identity(camera, source),
                "_files": {"model": "model.json", "panorama": "panorama.png", "coverage": "coverage.png"}}
    panorama._atomic(directory / "artifact.json", artifact)
    panorama._atomic(directory / "model.json", model)
    Image.new("RGB", (16, 8), "white").save(directory / "panorama.png")
    Image.new("L", (16, 8), 255).save(directory / "coverage.png")
    node = {"node_token": "node", "profile_tokens": ["profile", "shared"], "configuration_tokens": ["configuration"],
            "status": "consulted", "maximum_count": 2, "presets": [
                {"token": "1", "name": "Portão", "pan": None, "tilt": None, "zoom": None},
                {"token": "2", "name": "Garagem", "pan": .3, "tilt": .4, "zoom": None}]}
    catalog = {"queried_at": time.time(), "valid_until": time.time() + 300, "ptz_nodes": [node],
               "profiles": [{"token": "profile", "ptz": {"absolute_supported": True, "continuous_supported": True}}]}
    app.state.camera_onvif_capabilities = SimpleNamespace(inspect=AsyncMock(return_value=catalog))
    service = register_panorama_points_routes(app, panorama)
    return app, service, source, camera, directory, requirements


def draft(**changes):
    return {"artifact_id": ARTIFACT, "revision": 1, "expected_revision": 0, "crop": CROP,
            "points": [{"id": POINT, "name": "Portão", "persistence": "preset", "u": .25, "v": .5}], **changes}


def test_catalog_refresh_is_explicit_preserves_full_capacity_and_never_promotes_positions(tmp_path):
    app, service, *_ = environment(tmp_path)
    with TestClient(app) as client:
        cached = client.get(BASE, params=QUERY).json()
        assert cached["revision"] == 0 and cached["inventory"]["status"] == "not_queried"
        app.state.camera_onvif_capabilities.inspect.assert_not_awaited()
        refreshed = client.get(BASE, params={**QUERY, "refresh": True})
        assert refreshed.status_code == 200, refreshed.json()
        catalog = refreshed.json()
        assert len(catalog["points"]) == 2
        assert all(point["u"] is None and point["v"] is None and point["status"] == "unlocated" for point in catalog["points"])
        assert all(point["ownership"] == "external" and point["origin"] == "camera_existing" for point in catalog["points"])
        assert catalog["inventory"]["nodes"][0]["available_count"] == 0
        assert catalog["capabilities"]["status"] == "announced"
        assert catalog["capabilities"]["advertised"]["absolute_supported"] is True
        assert catalog["capabilities"]["physical_validation"] == "not_performed"
        revision = catalog["revision"]
        for _ in range(2):
            assert client.get(BASE, params=QUERY).json()["revision"] == revision
        app.state.camera_onvif_capabilities.inspect.assert_awaited_once_with("camera", refresh=True)
        assert service.store.snapshot("camera")["jobs"] == {}


def test_failed_refresh_keeps_presets_and_marks_previous_inventory_stale_without_leaking_error(tmp_path):
    app, service, *_ = environment(tmp_path)
    with TestClient(app) as client:
        first = client.get(BASE, params={**QUERY, "refresh": True}).json()
        app.state.camera_onvif_capabilities.inspect.side_effect = RuntimeError("rtsp://user:secret@camera/live")
        failure = client.get(BASE, params={**QUERY, "refresh": True})
        assert failure.status_code == 200
        assert failure.json()["inventory"]["status"] == "unknown"
        assert [point["id"] for point in failure.json()["points"]] == [point["id"] for point in first["points"]]
        assert all(point["resource_present"] is True for point in failure.json()["points"])
        assert "secret" not in failure.text
        assert client.get(BASE, params=QUERY).json()["inventory"]["status"] == "stale"
        assert service.store.snapshot("camera")["jobs"] == {}


def test_draft_is_persisted_in_canonical_rays_without_movement_or_crop_activation(tmp_path):
    app, service, source, *_ = environment(tmp_path)
    crop = {"u_start": .9, "u_width": .3, "v_start": .2, "v_height": .6}
    body = draft(crop=crop, points=[{"id": POINT, "name": "  Entrada  ", "persistence": "absolute", "u": .05, "v": .5}])
    with TestClient(app) as client:
        response = client.put(BASE, json=body, headers={"x-deny": "core:camera:control"})
        assert response.status_code == 200, response.json()
        row = response.json()["points"][0]
        assert row["status"] == "draft" and row["name"] == "Entrada" and row["eligible"] is True
        state = service.store.snapshot("camera")
        assert state["drafts"]["main"]["points"][0]["ray"] == pytest.approx(panorama_pixel_to_ray(.05, .5))
        assert state["drafts"]["main"]["crop"] == crop
        assert source["metadata"]["panorama"]["active"]["crop"] == CROP
        assert not state["jobs"] and state["points"][POINT]["ownership"] == "none"
        app.state.camera_onvif_capabilities.inspect.assert_not_awaited()
        assert client.get(BASE, params=QUERY).json()["draft"] == response.json()["draft"]
        conflict = client.put(BASE, json=body)
        assert conflict.status_code == 409 and conflict.json()["detail"]["code"] == "point_revision_conflict"


@pytest.mark.parametrize("case", ["outside_crop", "coverage", "forged_ray", "forged_owner", "missing_coordinate", "foreign_source", "foreign_artifact", "geometry_changed"])
def test_invalid_draft_never_persists_or_acts(tmp_path, case):
    app, service, source, camera, directory, _ = environment(tmp_path)
    body = draft()
    url = BASE
    if case == "outside_crop":
        body["crop"] = {"u_start": .6, "u_width": .2, "v_start": 0, "v_height": 1}
    elif case == "coverage":
        Image.new("L", (16, 8), 0).save(directory / "coverage.png")
    elif case == "forged_ray":
        body["points"][0]["ray"] = [0, 0, 1]
    elif case == "forged_owner":
        body["points"][0]["ownership"] = "toposync"
    elif case == "missing_coordinate":
        body["points"][0]["v"] = None
    elif case == "foreign_source":
        url = BASE.replace("/main/", "/foreign/")
    elif case == "foreign_artifact":
        artifact = service.panorama._read(directory / "artifact.json")
        artifact["camera_id"] = "other"
        service.panorama._atomic(directory / "artifact.json", artifact)
    elif case == "geometry_changed":
        source["origin"]["profile_token"] = "changed"
    with TestClient(app) as client:
        assert client.put(url, json=body).status_code in {404, 409, 422}
        assert service.store.snapshot("camera")["revision"] == 0
        app.state.camera_onvif_capabilities.inspect.assert_not_awaited()


def test_existing_unlocated_preset_can_be_renamed_locally_but_not_repositioned(tmp_path):
    app, service, *_ = environment(tmp_path)
    with TestClient(app) as client:
        catalog = client.get(BASE, params={**QUERY, "refresh": True}).json()
        point_id = catalog["points"][0]["id"]
        resource = deepcopy(service.store.snapshot("camera")["points"][point_id]["resource"])
        renamed = client.put(BASE, json=draft(expected_revision=catalog["revision"], points=[
            {"id": point_id, "name": "Entrada principal", "persistence": "preset", "u": None, "v": None}]))
        assert renamed.status_code == 200, renamed.json()
        assert renamed.json()["points"][0]["name"] == "Entrada principal"
        assert service.store.snapshot("camera")["points"][point_id]["resource"] == resource
        assert service.store.snapshot("camera")["points"][point_id]["ownership"] == "external"
        forbidden = client.put(BASE, json=draft(expected_revision=renamed.json()["revision"], points=[
            {"id": point_id, "name": "Entrada principal", "persistence": "preset", "u": .25, "v": .5}]))
        assert forbidden.status_code == 409
        assert forbidden.json()["detail"]["code"] == "point_preset_position_immutable"
        assert app.state.camera_onvif_capabilities.inspect.await_count == 1


@pytest.mark.parametrize("failure", [None, "coverage", "geometry", "optics", "unqualified", "resource_missing"])
def test_native_estimates_are_display_only_and_never_become_prepared_references(tmp_path, failure):
    from test_camera_panorama_native_coordinates import projection_observations
    from test_camera_navigation_points import evidence

    app, service, source, camera, directory, _ = environment(tmp_path)
    with TestClient(app) as client:
        initial = client.get(BASE, params={**QUERY, "refresh": True}).json()
        identifier = initial["points"][0]["id"]
        artifact, _ = service.panorama._source_artifact(camera, source, ARTIFACT, 1, require_active=False)
        context = service.point_binding(source, artifact)
        state = service.store.snapshot("camera")
        target = state["points"][identifier]
        target["resource"]["position"].update(pan=0., tilt=0., pan_tilt_space="native", zoom_space="")
        if failure == "resource_missing": target["resource"]["present"] = False
        original_resource = deepcopy(target["resource"])
        for index, observation in enumerate(projection_observations()):
            point_id = f"{index + 100:032x}"
            point = deepcopy(target)
            measured = evidence(native_pose_image_observation=observation, observed_lens=observation["lens"])
            if failure == "unqualified": measured["native_pose_image_observation"]["qualified"] = False
            if failure == "optics": measured["observed_lens"] = {**observation["lens"], "fx": index + 100}
            linked = {**context, "u": .5, "v": .5, "ray": [0, 0, 1], "status": "ready", "evidence": measured}
            if failure == "geometry": linked["artifact_revision"] = 2
            point.update(id=point_id, status="ready", resource=None, ownership="none", origin="local_position",
                         bindings={"main": {context["artifact_id"]: linked}}, destination={"kind": "absolute", "pan": observation["pan"],
                         "tilt": observation["tilt"], "space": "native", "preserve_zoom": True})
            state["points"][point_id] = point
        service.store._write(state)
        if failure == "coverage": Image.new("L", (16, 8), 0).save(directory / "coverage.png")
        response = client.get(BASE, params=QUERY)
        assert response.status_code == 200, response.json()
        catalog = response.json()
        item = next(value for value in catalog["points"] if value["id"] == identifier)
        assert not item["eligible"]
        assert item["estimated"] == (failure is None)
        assert (item["u"] is not None) == (failure is None)
        assert service.store.snapshot("camera")["points"][identifier]["resource"] == original_resource
        assert identifier not in {reference["id"] for reference in service.store.prepared_references("camera", "main", context)}
        assert client.get(BASE, params=QUERY).json()["revision"] == catalog["revision"]
        if failure is None:
            assert item["status"] == "needs_revalidation"
            invalidated = service.store.snapshot("camera")
            invalidated["points"][identifier]["bindings"]["main"][context["artifact_id"]]["status"] = "needs_revalidation"
            visible = next(value for value in service.public(invalidated, source, artifact)["points"] if value["id"] == identifier)
            assert visible["estimated"] and not visible["eligible"]
            renamed = client.put(BASE, json=draft(expected_revision=catalog["revision"], points=[
                {"id": identifier, "name": "Estimado", "persistence": "preset", "u": item["u"], "v": item["v"]}]))
            assert renamed.status_code == 200, renamed.json()
            assert renamed.json()["draft"]["points"] == []
            saved = next(value for value in renamed.json()["points"] if value["id"] == identifier)
            assert saved["estimated"] and saved["status"] == "needs_revalidation" and not saved["eligible"]
            # Losing calibration removes only the derived hint, never the external preset or its name.
            state = service.store.snapshot("camera")
            for value in state["points"].values():
                if value["id"] != identifier: value["bindings"] = {}
            service.store._write(state)
            response = client.get(BASE, params=QUERY).json()
            saved = next(value for value in response["points"] if value["id"] == identifier)
            assert saved["u"] is None and not saved["estimated"] and saved["name"] == "Estimado"
        assert app.state.camera_onvif_capabilities.inspect.await_count == 1


def test_crop_change_preserves_existing_draft_location_but_marks_it_ineligible(tmp_path):
    app, service, *_ = environment(tmp_path)
    with TestClient(app) as client:
        first = client.put(BASE, json=draft()).json()
        changed = client.put(BASE, json=draft(expected_revision=first["revision"],
            crop={"u_start": .6, "u_width": .2, "v_start": 0, "v_height": 1}))
        assert changed.status_code == 200, changed.json()
        point = changed.json()["points"][0]
        assert (point["u"], point["v"]) == (.25, .5)
        assert point["eligible"] is False and point["reason"] == "point_outside_useful_area"


@pytest.mark.parametrize("method,denied", [("get", "core:camera:read"), ("put", "core:camera:read"), ("put", "core:settings:write")])
def test_permission_rejection_precedes_inventory_or_persistence(tmp_path, method, denied):
    app, service, *_ = environment(tmp_path)
    with TestClient(app) as client:
        response = (client.get(BASE, params={**QUERY, "refresh": True}, headers={"x-deny": denied}) if method == "get"
                    else client.put(BASE, json=draft(), headers={"x-deny": denied}))
        assert response.status_code == 403
        app.state.camera_onvif_capabilities.inspect.assert_not_awaited()
        assert service.store.snapshot("camera")["revision"] == 0


def test_point_routes_register_before_source_service_during_plugin_startup(tmp_path):
    app = FastAPI()
    app.state.config_store = SimpleNamespace(paths=SimpleNamespace(data_dir=tmp_path))
    panorama = PanoramaService(app, None, None, None, None)
    service = register_panorama_points_routes(app, panorama)
    assert app.state.camera_panorama_points is service
    assert app.state.camera_point_configuration.store is service.store


@pytest.mark.parametrize("draft_state", ["observed", "edited", "other_geometry"])
@pytest.mark.parametrize("other_panorama", [None, "observed", "resource_changed", "newer"])
def test_recognizing_preset_updates_only_its_observed_draft_position(tmp_path, draft_state, other_panorama):
    from test_camera_navigation_points import evidence

    app, service, source, camera, *_ = environment(tmp_path)
    store = service.store
    with TestClient(app) as client:
        catalog = client.get(BASE, params={**QUERY, "refresh": True}).json()
        point_id = catalog["points"][0]["id"]
        artifact, _ = service.panorama._source_artifact(camera, source, ARTIFACT, 1, require_active=False)
        binding = service.point_binding(source, artifact)
        destination = {"kind": "preset", "preset_token": "1", "preset_name": "Portão"}

        def recognize(key, u, v, context=None):
            job = store.create_job("camera", "main", expected_revision=store.snapshot("camera")["revision"],
                idempotency_key=key, kind="recognize", binding=context or binding, point_ids=[point_id])
            job = store.update_job("camera", job["id"], expected_revision=job["revision"],
                status="running", phase="locating", physical_state="stopped")
            job = store.update_item("camera", job["id"], point_id, expected_revision=job["revision"],
                status="running", phase="locating")
            job = store.confirm_binding("camera", job["id"], point_id, expected_revision=job["revision"],
                position={"u": u, "v": v, "ray": panorama_pixel_to_ray(u, v)},
                destination=destination, evidence=evidence())
            store.update_job("camera", job["id"], expected_revision=job["revision"],
                status="completed", phase="complete", physical_state="stopped")

        recognize("first", .25, .5)
        saved = client.put(BASE, json=draft(expected_revision=store.snapshot("camera")["revision"],
            points=[{"id": point_id, "name": "Entrada", "persistence": "preset", "u": .25, "v": .5}]))
        assert saved.status_code == 200, saved.json()
        state = store.snapshot("camera")
        if draft_state == "edited":
            state["drafts"]["main"]["points"][0].update(u=.4, ray=list(panorama_pixel_to_ray(.4, .5)))
        elif draft_state == "other_geometry":
            state["drafts"]["main"]["binding"]["geometry"]["model_digest"] = "other"
        before = deepcopy(state["drafts"]["main"])
        previous_observation = state["points"][point_id]["bindings"]["main"][binding["artifact_id"]]
        if other_panorama == "resource_changed":
            previous_observation.update(status="needs_revalidation", reason="preset_changed")
        elif other_panorama == "newer":
            previous_observation["observed_at"] = before["updated_at"] + 1
        store._write(state)
        if other_panorama:
            recognize("candidate", .35, .6, {**binding, "artifact_id": "c" * 32})
            assert store.snapshot("camera")["drafts"]["main"] == before
            if draft_state == "observed" and other_panorama == "observed":
                row = next(point for point in client.get(BASE, params=QUERY).json()["points"] if point["id"] == point_id)
                assert (row["status"], row["u"], row["v"]) == ("ready", .25, .5)
        recognize("reobserve", .251, .502)
        after = store.snapshot("camera")["drafts"]["main"]
        if draft_state == "observed" and other_panorama in {None, "observed"}:
            assert after["points"][0] == {**before["points"][0], "u": .251, "v": .502,
                "ray": list(panorama_pixel_to_ray(.251, .502))}
            assert after["revision"] == before["revision"]
            assert after["crop"] == before["crop"]
            row = next(point for point in client.get(BASE, params={**QUERY, "refresh": True}).json()["points"]
                       if point["id"] == point_id)
            assert (row["status"], row["u"], row["v"], row["name"]) == ("ready", .251, .502, "Entrada")
            assert client.put(BASE, json=draft(expected_revision=store.snapshot("camera")["revision"],
                points=[{key: value for key, value in point.items() if key != "ray"}
                        for point in after["points"]])).status_code == 200
        else:
            assert after == before
