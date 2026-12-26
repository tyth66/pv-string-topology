from dataclasses import replace

from shapely import box

from pv_topology.engineering.array_membership import counted_array
from pv_topology.engineering.ribbon_array import ArraySheet, resolve_array
from pv_topology.engineering.wiring import Route
from pv_topology.engineering.wiring_geometry import verify_series_geometry


def _array():
    outlines = [list(box(x, y, x + 10, y + 10).exterior.coords)
                for y in (0, 12) for x in (0, 12, 24, 36)]
    routes = [
        Route("C1", (5, 5, 17, 17), [], False, [5], polyline=[(5, 5), (17, 5), (17, 17), (5, 17)]),
        Route("C2", (29, 5, 41, 17), [], False, [7], polyline=[(29, 5), (41, 5), (41, 17), (29, 17)]),
    ]
    return routes, outlines, {"C1": 4, "C2": 4}


def test_counted_return_bends_prove_only_unique_undirected_membership():
    routes, outlines, counts = _array()
    left, right = counted_array(routes, outlines, counts)
    assert not routes[0].panels and not routes[0].evidence
    assert set(left.panels).isdisjoint(right.panels)
    assert len(left.panels) == len(right.panels) == 4
    ids = ["a", "b", "c", "d"]
    verdict = verify_series_geometry([("U1", left, ids)], ids, ids)
    assert verdict.membership == "supported" and verdict.reason == "direction_unverified"
    assert verify_series_geometry([("U1", left, ids)], ids[:-1]).membership == "contradicted"
    altered = replace(left, polyline=[(5, 5), (17, 5)])
    assert verify_series_geometry([("U1", altered, ids)], ids).membership != "supported"


def test_counts_do_not_select_between_covers_or_fill_unseen_cells():
    routes, outlines, counts = _array()
    assert counted_array(routes, outlines, {"C1": 4}) is None
    assert counted_array(routes, outlines, {"C1": 3, "C2": 5}) is None
    assert counted_array(routes, outlines[:-1], counts) is None
    assert counted_array([routes[0], replace(routes[1], code="C1")], outlines, counts) is None
    across = [(5, 5), (41, 5), (41, 17), (5, 17)]
    assert counted_array([replace(r, polyline=across) for r in routes], outlines, counts) is None
    near_border = replace(routes[0], polyline=[(5, 5), (12.1, 5), (12.1, 17), (5, 17)])
    assert counted_array([near_border, routes[1]], outlines, counts) is None
    signed = replace(routes[0], directed=True)
    assert counted_array([signed, routes[1]], outlines, counts) is None


def test_repeated_label_requires_unique_geometry_and_a_corresponding_owner():
    outlines = [list(box(x, y, x + 10, y + 10).exterior.coords)
                for y in (0, 12) for x in range(0, 72, 12)]
    def route(name, x, stop):
        return Route(name, (x, 5, stop, 17), [], False, [x], polyline=[
            (x, 5), (stop, 5), (stop, 17), (x, 17)
        ], evidence=dict(printed_count=None, printed_code=name))

    left, middle, right = route("N1ZC1", 5, 17), route("N1ZC1", 29, 41), route("N2ZC2", 53, 65)
    counts = dict(N1ZC1=4, N2ZC1=4, N2ZC2=4)
    sheet = ArraySheet(outlines, [left, middle, right])
    assert resolve_array(sheet, counts) is None
    assert resolve_array(sheet, dict(counts, N3ZC1=4)) is None
    assert resolve_array(sheet, dict(N1ZC1=4, N2ZC2=4, N3ZC1=4)) is None

    extra = list(box(24, 24, 34, 34).exterior.coords)
    longer = replace(middle, polyline=[*middle.polyline, (29, 29)])
    sheet = ArraySheet([*outlines, extra], [left, longer, right])
    resolved = resolve_array(sheet, dict(counts, N2ZC1=5))
    assert [(r.code, len(r.panels)) for r in resolved] == [("N1ZC1", 4), ("N2ZC1", 5), ("N2ZC2", 4)]
    assert resolved[1].evidence["printed_code"] == "N1ZC1"
    assert resolve_array(sheet, dict(counts, N2ZC1=6)) is None
    longer.evidence["printed_count"] = 4
    assert resolve_array(sheet, dict(counts, N2ZC1=5)) is None
