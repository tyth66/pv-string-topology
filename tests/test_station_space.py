from pv_topology.contracts.snapshot import StationSnapshot
from pv_topology.contracts.station_space import build_station_space


def _frame(uid, status):
    return {
        "uid": uid,
        "type": "station_local" if status == "root" else "pdf_display",
        "unit": "pt",
        "origin": [0, 0],
        "x_direction": "right",
        "y_direction": "down" if status != "root" else "up",
        "bounds": [0, 0, 100, 100],
        "rotation_deg": 0,
        "registration_status": status,
    }


def _transform(uid, source, target, matrix, status="confirmed"):
    return {
        "uid": uid,
        "source_frame_uid": source,
        "target_frame_uid": target,
        "type": "affine",
        "matrix": matrix,
        "assessment": {"status": status, "method": "computed", "basis": "实测", "evidence_uids": ["ev_1"]},
    }


def _module(uid, frame):
    return {
        "uid": uid,
        "geometry": {
            "coordinate_frame_uid": frame,
            "polygon": [[0, 0], [10, 0], [10, 5], [0, 5]],
        },
    }


def _snapshot(frames, transforms, modules):
    return StationSnapshot(
        {
            "modules": modules,
            "coordinate_frames": frames,
            "coordinate_transforms": transforms,
        },
        {"units": [], "evidence": []},
        {"issues": []},
        {"status": "completed"},
    )


def test_registered_module_uses_confirmed_transform():
    snapshot = _snapshot(
        [_frame("frame_local", "registered"), _frame("frame_root", "root")],
        [_transform("transform_1", "frame_local", "frame_root", [[2, 0, 100], [0, 3, 200], [0, 0, 1]])],
        [_module("module_1", "frame_local")],
    )

    view = build_station_space(snapshot)

    module = view["modules"]["module_1"]
    assert module["status"] == "registered"
    assert module["reason"] is None
    assert module["source_frame_uid"] == "frame_local"
    assert module["coordinate_frame_uid"] == "frame_root"
    assert module["coordinate_space_uid"] == "frame_root"
    assert module["polygon"] == [[100, 200], [120, 200], [120, 215], [100, 215]]
    assert module["bbox"] == [100, 200, 120, 215]
    assert module["centroid"] == [110, 207.5]
    assert module["transform_uids"] == ["transform_1"]
    assert view["spaces"]["frame_root"]["module_uids"] == ["module_1"]
    assert view["summary"] == {
        "module_count": 1,
        "registered_module_count": 1,
        "unresolved_module_count": 0,
        "conflict_module_count": 0,
        "space_count": 1,
    }


def test_registered_transform_chain_is_composed():
    snapshot = _snapshot(
        [
            _frame("frame_a", "registered"),
            _frame("frame_b", "registered"),
            _frame("frame_root", "root"),
        ],
        [
            _transform("transform_a", "frame_a", "frame_b", [[1, 0, 10], [0, 1, 20], [0, 0, 1]]),
            _transform("transform_b", "frame_b", "frame_root", [[2, 0, 0], [0, 2, 0], [0, 0, 1]]),
        ],
        [_module("module_1", "frame_a")],
    )

    module = build_station_space(snapshot)["modules"]["module_1"]

    assert module["status"] == "registered"
    assert module["coordinate_frame_uid"] == "frame_root"
    assert module["polygon"] == [[20, 40], [40, 40], [40, 50], [20, 50]]
    assert module["transform_uids"] == ["transform_a", "transform_b"]


def test_missing_or_unconfirmed_registration_preserves_local_coordinates():
    snapshot = _snapshot(
        [
            _frame("frame_independent", "independent"),
            _frame("frame_registered", "registered"),
            _frame("frame_root", "root"),
        ],
        [
            _transform(
                "transform_unconfirmed",
                "frame_registered",
                "frame_root",
                [[1, 0, 50], [0, 1, 50], [0, 0, 1]],
                "unresolved",
            )
        ],
        [
            _module("module_independent", "frame_independent"),
            _module("module_unconfirmed", "frame_registered"),
        ],
    )

    view = build_station_space(snapshot)

    for uid, frame in (
        ("module_independent", "frame_independent"),
        ("module_unconfirmed", "frame_registered"),
    ):
        module = view["modules"][uid]
        assert module["status"] == "unresolved"
        assert module["coordinate_space_uid"] is None
        assert module["coordinate_frame_uid"] == frame
        assert module["source_frame_uid"] == frame
        assert module["polygon"] == [[0, 0], [10, 0], [10, 5], [0, 5]]
        assert module["reason"]
    assert view["spaces"] == {}
    assert view["summary"]["unresolved_module_count"] == 2


def test_conflicting_registration_preserves_local_coordinates():
    snapshot = _snapshot(
        [
            _frame("frame_local", "registered"),
            _frame("frame_root_a", "root"),
            _frame("frame_root_b", "root"),
        ],
        [
            _transform("transform_a", "frame_local", "frame_root_a", [[1, 0, 10], [0, 1, 20], [0, 0, 1]]),
            _transform("transform_b", "frame_local", "frame_root_b", [[1, 0, 30], [0, 1, 40], [0, 0, 1]]),
        ],
        [_module("module_1", "frame_local")],
    )

    module = build_station_space(snapshot)["modules"]["module_1"]

    assert module["status"] == "conflict"
    assert module["coordinate_space_uid"] is None
    assert module["coordinate_frame_uid"] == "frame_local"
    assert module["polygon"] == [[0, 0], [10, 0], [10, 5], [0, 5]]
    assert "多个" in module["reason"]


def test_independent_pages_never_share_a_coordinate_space():
    frames = [_frame(f"frame_{n}", "independent") for n in range(3)]
    modules = [_module(f"module_{n}", frame["uid"]) for n, frame in enumerate(frames)]
    view = build_station_space(_snapshot(frames, [], modules))
    assert view["status"] == "unresolved"
    assert view["spaces"] == {}
    for source in modules:
        module = view["modules"][source["uid"]]
        assert module["coordinate_space_uid"] is None
        assert module["coordinate_frame_uid"] == source["geometry"]["coordinate_frame_uid"]
        assert module["polygon"] == source["geometry"]["polygon"]


def test_disconnected_roots_and_large_translation():
    frames = [_frame("a", "root"), _frame("b", "root"), _frame("c", "registered")]
    transform = _transform("move", "c", "a", [[1, 0, 500000], [0, 1, 3000000], [0, 0, 1]])
    view = build_station_space(_snapshot(frames, [transform], [_module("m", "c"), _module("n", "b")]))
    assert view["status"] == "partial"
    assert view["summary"]["space_count"] == 2
    assert view["modules"]["m"]["bbox"] == [500000, 3000000, 500010, 3000005]


def test_projective_polygon_crossing_horizon_is_not_projected():
    transform = _transform("project", "c", "a", [[1, 0, 0], [0, 1, 0], [1, 0, -5]])
    transform["type"] = "projective"
    frames = [_frame("a", "root"), _frame("c", "registered")]
    view = build_station_space(_snapshot(frames, [transform], [_module("m", "c")]))
    assert view["modules"]["m"]["status"] == "conflict"
