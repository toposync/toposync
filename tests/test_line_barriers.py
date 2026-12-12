import json
from pathlib import Path

import pytest

from toposync.runtime.config_store import Composition
from toposync_ext_cameras.line_barriers import BOUNDARY_TYPE, WALL_TYPE, Barrier, resolve_barriers


def test_profile_keeps_renamed_elements_and_rejects_recalibration():
    from test_automatic_observations import configuration
    from toposync.runtime.config_store import CompositionElement
    from toposync_ext_cameras.pipelines.postprocess import _parse_mapping_control_point_sets_from_props
    from toposync_ext_cameras.processing.composition_revision import calibration_revision
    from toposync_ext_cameras.unusual_passage import current_profile_scope

    config = configuration()
    scene = config.compositions[0]
    camera = next(element for element in scene.elements if element.id == "a")
    fence = CompositionElement.model_validate(wall(openings=[opening(4, 2)]))
    scene.elements.append(fence)
    (view,) = _parse_mapping_control_point_sets_from_props(camera.props)
    (barrier,) = resolve_barriers(scene)[0]
    physical = (fence.id, barrier.revision, calibration_revision(view), "a", view.id)

    def accepted():
        return current_profile_scope(config, "a", scene.id)(*physical)

    assert accepted()
    fence.name = "Lateral"
    fence.props["openings"][0]["name"] = "Portão de pedestres"
    camera.props["control_point_sets"][0]["label"] = "Vista da entrada"
    scene.elements.append(CompositionElement.model_validate(wall("other")))
    assert accepted()
    camera.props["control_point_sets"][0]["control_points"][0]["world"]["x"] += 1
    assert not accepted()


def site(*elements):
    return Composition(id="garden", name="Garden", elements=list(elements))


def wall(identifier="wall", openings=(), **properties):
    return {
        "id": identifier,
        "type": WALL_TYPE,
        "name": "North wall",
        "props": {
            "a": {"x": 1, "z": 10},
            "b": {"x": 13, "z": 10},
            "openings": list(openings),
            **properties,
        },
    }


def opening(center, width, kind="door", identifier="access", **properties):
    return {"id": identifier, "kind": kind, "center_m": center, "width_m": width, **properties}


def test_openings_are_relative_to_the_host_and_include_two_sources_of_uncertainty():
    composition = site(
        wall(
            openings=[
                opening(3, 2, passage_kind="gate", name="Side gate"),
                opening(7, 2, "window"),
                opening(10, 1, "opening"),
            ]
        )
    )
    barriers, diagnostics = resolve_barriers(composition)
    assert not diagnostics
    barrier = barriers[0]
    assert barrier.openings[0].kind == "gate"
    assert barrier.classify(0, 3, 0.45) == {
        "policy": "permitted",
        "opening_id": "access",
        "opening_name": "Side gate",
        "near_opening_id": None,
        "access_id": "wall",
        "location_bin": "opening:access",
    }
    uncertain = barrier.classify(0, 4.35, 0.45)
    assert uncertain["policy"] == "ambiguous"
    assert uncertain["opening_id"] is None and uncertain["near_opening_id"] == "access"
    assert barrier.classify(0, 4.8, 0.45)["policy"] == "restricted"
    assert barrier.classify(0, 7, 0.45)["policy"] == "restricted"
    assert barrier.classify(0, 10, 0.45)["policy"] == "restricted"
    assert barrier.classify(0, 0.3, 0.45) is None


def test_overlapping_doors_release_a_single_span_without_assigning_a_false_name():
    (barrier,) = resolve_barriers(
        site(
            wall(
                openings=[opening(4, 4, identifier="A"), opening(6, 4, identifier="B")],
                drawing_tolerance_m=0,
            )
        )
    )[0]
    crossing = barrier.classify(0, 5, 1.1)
    assert crossing["policy"] == "permitted" and crossing["opening_id"] is None
    assert barrier.classify(0, 2, 0)["policy"] == "ambiguous"


def test_opening_override_only_changes_the_drawing_component_of_the_uncertainty():
    (barrier,) = resolve_barriers(site(wall(openings=[opening(3, 2, drawing_tolerance_m=0.6)])))[0]
    assert barrier.classify(0, 4.7, 0.45)["policy"] == "ambiguous"
    assert barrier.classify(0, 5.1, 0.45)["policy"] == "restricted"


def test_empty_reference_set_and_missing_explicit_selection_do_not_alias():
    only_manual = wall("manual", crossing_automatic=False)
    composition = site(wall(), only_manual)
    assert [item.id for item in resolve_barriers(composition)[0]] == ["wall"]
    selected, diagnostics = resolve_barriers(composition, ["manual", "gone"])
    assert [item.id for item in selected] == ["manual"]
    assert diagnostics == ["missing_barrier:gone"]
    assert resolve_barriers(composition, ["gone"]) == ([], ["missing_barrier:gone"])


@pytest.mark.parametrize(
    "bad", [opening(2, 0), opening("2", 1), opening(2, float("nan")), opening(2, 1, kind=[]), None]
)
def test_invalid_wall_isolated_from_other_barriers(bad):
    selected, diagnostics = resolve_barriers(site(wall(openings=[bad]), wall("valid")))
    assert [item.id for item in selected] == ["valid"]
    assert diagnostics == ["invalid_barrier:wall"]


def test_revision_tracks_geometry_not_labels_and_validates_serialized_snapshot():
    (a,) = resolve_barriers(site(wall(openings=[opening(3, 2, name="Original")])))[0]
    (renamed,) = resolve_barriers(site(wall(openings=[opening(3, 2, name="New")])))[0]
    assert renamed.revision == a.revision
    (moved,) = resolve_barriers(site(wall(openings=[opening(4, 2)])))[0]
    assert moved.revision != a.revision
    snapshot = a.model_dump(mode="json")
    assert Barrier.model_validate(snapshot) == a
    snapshot["vertices"][0]["x"] += 1
    with pytest.raises(ValueError, match="revision"):
        Barrier.model_validate(snapshot)


def test_polyline_allows_explicit_closure_and_rearm_at_finite_open_ends():
    points = [{"x": x, "z": z} for x, z in [(0, 0), (2, 0), (2, 0), (2, 2)]]

    def boundary(vertices):
        return resolve_barriers(
            site({"id": "line", "type": BOUNDARY_TYPE, "props": {"vertices": vertices}})
        )[0][0]

    line = boundary(points)
    assert len(line.lengths) == 2 and line.classify(0, 0, 0.25) is None
    assert line.classify(0, 2, 0.25)["policy"] == "restricted"
    assert line.classify(1, 2, 0.25) is None
    assert boundary([*points, points[0]]).classify(0, 0, 0.25)["policy"] == "restricted"


def test_picker_and_renderer_share_the_resolved_wall_and_boundary_fixture():
    fixture = json.loads((Path(__file__).parent / "fixtures/structural_crossings.json").read_text())
    expected = fixture["expected"]
    (wall, boundary), diagnostics = resolve_barriers(
        Composition.model_validate(fixture["composition"])
    )
    assert not diagnostics
    assert wall.lengths == (expected["wall_length_m"],)
    assert [[opening.start_m, opening.end_m] for opening in wall.openings] == expected[
        "wall_permitted_intervals_m"
    ]
    for left, right in expected["wall_restricted_intervals_m"]:
        assert (
            wall.classify(0, (left + right) / 2, wall.drawing_tolerance_m)["policy"] == "restricted"
        )
    assert [
        [p.model_dump(), q.model_dump()] for p, q in zip(boundary.vertices, boundary.vertices[1:])
    ] == expected["boundary_segments"]


@pytest.mark.parametrize(
    "element",
    [
        wall(openings=[opening(4, 2)]),
        {
            "id": "line",
            "type": BOUNDARY_TYPE,
            "props": {"vertices": [{"x": 0, "z": 0}, {"x": 3, "z": 0}]},
        },
    ],
)
def test_cleared_drawing_margin_inherits_the_default_and_explicit_zero_is_preserved(element):
    model = site(element)
    props = model.elements[0].props
    (inherited,), errors = resolve_barriers(model)
    assert not errors
    props["drawing_tolerance_m"] = None
    assert resolve_barriers(model) == ([inherited], [])
    props["drawing_tolerance_m"] = 0
    (precise,), errors = resolve_barriers(model)
    assert (
        not errors and precise.drawing_tolerance_m == 0 and precise.revision != inherited.revision
    )
    props["drawing_tolerance_m"] = False
    assert not resolve_barriers(model)[0]
