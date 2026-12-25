import pytest

from pv_topology.engineering import geometry


def test_intersections_project_polyline_distance_and_exclude_edge_touch():
    panels = [(30.0, 20.0, 50.0, 40.0), (60.0, 20.0, 80.0, 40.0)]
    path = [(10.0, 30.0), (55.0, 30.0), (55.0, 15.0), (90.0, 15.0)]
    hits = geometry.intersections(path, panels)

    assert [hit.panel for hit in hits] == [panels[0]]
    assert hits[0].entry == pytest.approx(20.0)
    assert hits[0].exit == pytest.approx(40.0)
    assert hits[0].order == pytest.approx(30.0)

    boundary = geometry.intersections([(20.0, 20.0), (90.0, 20.0)], panels)
    assert boundary == []


def test_intersections_merge_one_turn_inside_a_panel_and_keep_arc_length_order():
    panel = (20.0, 20.0, 60.0, 60.0)
    path = [(10.0, 30.0), (40.0, 30.0), (40.0, 70.0)]
    hits = geometry.intersections(path, [panel])

    assert len(hits) == 1
    assert hits[0].entry == pytest.approx(10.0)
    assert hits[0].exit == pytest.approx(60.0)
    assert geometry.path_length(path) == pytest.approx(70.0)


def test_ordered_panels_reports_repeated_and_overlapping_ambiguity():
    first = (10.0, 10.0, 30.0, 30.0)
    second = (40.0, 10.0, 60.0, 30.0)
    backtrack = [(0.0, 20.0), (70.0, 20.0), (70.0, 24.0), (0.0, 24.0)]
    result = geometry.ordered_panels(backtrack, [first, second])
    assert result.reason == "repeated_panel"
    assert result.panels == [first, second, second, first]

    overlap = (15.0, 10.0, 35.0, 30.0)
    result = geometry.ordered_panels([(0.0, 20.0), (70.0, 20.0)], [first, overlap])
    assert result.reason == "overlapping_panels"


def test_ordered_panels_finishes_in_path_order_for_a_route_object():
    class RouteLike:
        polyline = [(10.0, 25.0), (90.0, 25.0)]

    first = (60.0, 20.0, 80.0, 30.0)
    second = (20.0, 20.0, 40.0, 30.0)
    result = geometry.ordered_panels(RouteLike(), [first, second])

    assert result.reason is None
    assert result.panels == [second, first]
    assert [hit.panel_index for hit in geometry.intersections(RouteLike(), [first, second])] == [1, 0]


def test_match_route_outlines_requires_unique_ninety_percent_overlap():
    objects = [("A", (10.0, 20.0, 30.0, 40.0)), ("B", (50.0, 20.0, 70.0, 40.0))]
    matched = geometry.match_route_outlines(
        [{"outlines": [[10.0, 20.0, 30.0, 40.0], [50.0, 20.0, 70.0, 40.0]]}],
        objects,
    )

    assert matched == [[["A", "B"], [10.0, 20.0, 70.0, 40.0]]]


def test_panel_index_reuses_one_spatial_index_for_multiple_paths():
    panels = [(10.0, 10.0, 20.0, 20.0), (30.0, 10.0, 40.0, 20.0)]
    index = geometry.PanelIndex(panels)

    assert index.ordered_panels([(5.0, 15.0), (45.0, 15.0)]).panels == panels
    assert index.ordered_panels([(45.0, 15.0), (5.0, 15.0)]).panels == list(reversed(panels))
