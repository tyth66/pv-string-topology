"""Only cable geometry that crosses a component interior can affect string topology."""

from pv_topology.extract.pdf.strings import prepare_region


def _module(seqno, bounds):
    return {
        "seqno": seqno,
        "type": "s",
        "stroke": [0, 0, 0],
        "fill": None,
        "width_pt": 0,
        "items": [["re", list(bounds)]],
        "bbox_pt": list(bounds),
    }


def _stroke(seqno, *points):
    xs, ys = zip(*points)
    return {
        "seqno": seqno,
        "type": "s",
        "stroke": [0, 0, 0],
        "fill": None,
        "width_pt": 1,
        "items": [["l", list(a), list(b)] for a, b in zip(points, points[1:])],
        "bbox_pt": [min(xs), min(ys), max(xs), max(ys)],
    }


def _prepare(paths, modules=((20, 20, 30, 40), (20, 50, 30, 70))):
    page = {
        "page": 7,
        "display_bbox_pt": [0, 0, 100, 100],
        "unrotated_to_display": [1, 0, 0, 1, 0, 0],
        "paths": [_module(i, bounds) for i, bounds in enumerate(modules, 1)] + paths,
        "words": [],
    }
    region = {
        "page": 7,
        "region_id": "P7-R1",
        "bounds_pt": page["display_bbox_pt"],
        "module": {"size_pt": [10, 20], "size_tolerance_pt": .1, "stroke": [0, 0, 0]},
        "cable": {
            "encoding": "stroked-polylines",
            "stroke": [[0, 0, 0]],
            "width_range": [.8, 1.2],
            "min_span": 3,
            "join_tolerance": .1,
        },
        "label": {"style": "native_text", "id_pattern": "(S[0-9]+)"},
        "skip_polarity": True,
    }
    return prepare_region(page, {"file": "fixture.pdf"}, region, 0, [], .1)


def test_noise_candidate_outside_components_is_ignored_while_crossing_u_axis_is_kept():
    prepared = _prepare([
        _stroke(10, (2, 2), (12, 2)),
        _stroke(11, (15, 30), (35, 30), (35, 60), (15, 60)),
    ])

    route, = prepared["routes"]
    assert route["source_ref"]["seqnos"] == [11]
    assert set(route["ordered_module_ids"]) == {"P7-Q1", "P7-Q2"}
    assert not [item for item in prepared["unresolved"] if "cable axis" in item["description"]]


def test_closed_and_branching_strokes_only_require_review_when_they_cross_components():
    prepared = _prepare([
        _stroke(9, (2, 12), (12, 12)),
        _stroke(10, (2, 2), (8, 2), (5, 8), (2, 2)),
        _stroke(11, (25, 55), (35, 55), (30, 65), (25, 55)),
        _stroke(12, (15, 30), (25, 30)),
        _stroke(13, (25, 30), (35, 30)),
        _stroke(14, (25, 30), (25, 40)),
    ])

    assert prepared["routes"] == []
    cable_issues = [item for item in prepared["unresolved"] if "cable axis requires review" in item["description"]]
    assert len(cable_issues) == 2
    assert {item["source_ref"]["seqnos"][0] for item in cable_issues} == {11, 12}
    assert any("no cable axis crossing any component interior" in issue["description"]
               for issue in prepared["unresolved"])


def test_clipped_crossing_axis_remains_a_review_issue():
    prepared = _prepare([_stroke(10, (-5, 30), (25, 30))])

    issue, = [item for item in prepared["unresolved"] if "crosses region bounds" in item["description"]]
    assert issue["reason"] == "clipped_by_bounds"
    assert prepared["routes"] == []


def test_segment_contact_too_short_for_membership_is_still_a_review_issue():
    prepared = _prepare([
        _stroke(11, (15, 30), (35, 30), (35, 60), (15, 60)),
        _stroke(12, (15, 25), (21, 25)),
    ])
    issue, = [item for item in prepared["unresolved"] if "no component interior" in item["description"]]
    assert issue["source_ref"]["seqnos"] == [12]


def test_continuous_runs_keep_item_ranges_and_do_not_bridge_moves_or_curves():
    from pv_topology.extract.pdf.linework import stroked_subpaths

    path = _stroke(7, (0, 0), (10, 0), (10, 10), (0, 10))
    path["items"].extend([
        ["c", [20, 10], [21, 10], [22, 11], [23, 12]],
        ["l", [23, 12], [25, 12]],
        ["l", [30, 10], [40, 10]],
    ])
    assert list(stroked_subpaths(path)) == [
        ([(0, 0), (10, 0), (10, 10), (0, 10)], {"seqno": 7, "start": 0, "stop": 3}),
        ([(30, 10), (40, 10)], {"seqno": 7, "start": 5, "stop": 6}),
    ]
