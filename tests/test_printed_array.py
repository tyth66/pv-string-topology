"""An unsigned plan needs unique original labels, strokes and module passages."""
from dataclasses import replace

import pytest

from pv_topology.engineering import printed_array, wiring
from pv_topology.engineering.wiring_geometry import verify_series_geometry
from pv_topology.workflow import fact_ownership
from test_inverter_symbols import drawing


def _stroke(seq, *points, width=.72):
    xs, ys = zip(*points)
    return dict(seqno=seq, type="s", width_pt=width, stroke=(0, 0, 0),
                bbox_pt=[min(xs), min(ys), max(xs), max(ys)],
                items=[["l", p, q] for p, q in zip(points, points[1:])])


def _plan():
    paths = drawing("7#NB1(50k)")
    labels = []
    for i, y in enumerate((100, 130), 1):
        for x in (10, 22, 34, 46):
            rect = _stroke(len(paths), (x, y), (x + 10, y + 20), width=.1)
            rect["items"] = [["qu", (x, y), (x + 10, y), (x + 10, y + 20), (x, y + 20)]]
            paths.append(rect)
        code = f"7#NB1-{i:02d}"
        labels.append(wiring._Label(code, code + "(4块)", (13, y+7, 50, y+13), count=4, source="vector"))
        paths.append(_stroke(len(paths), (15, y+10), (51, y+10)))
    return dict(paths=paths, words=[dict(text="组串平面图")], display_bbox_pt=(-40, 0, 500, 200)), labels


def test_grid_keeps_unsigned_members_and_rejects_a_different_submission():
    record, labels = _plan()
    record["paths"].append(_stroke(88, (0, 111), (105, 111), width=.35))
    obs = printed_array.observe(record, labels)
    assert not obs.unresolved and [r.code for r in obs.routes] == [label.code for label in labels]
    for route in obs.routes:
        assert not route.directed and len(route.panels) == 4
        ids = list("abcd")
        assert verify_series_geometry([("U1", route, ids)], ids).membership == "supported"
        assert verify_series_geometry([("U1", route, ids)], ids[:-1]).membership == "contradicted"


@pytest.mark.parametrize("extra", [
    _stroke(88, (15, 111), (51, 111)),
    _stroke(89, (15, 111), (51, 111), width=.3),
    _stroke(90, (15, 107), (75, 107)),
    _stroke(91, (15, 110), (18, 110), (15, 110)),
    _stroke(93, (15, 110), (18, 110), (15.000001, 110)),
    _stroke(92, (0, 111), (105, 111)),
])
def test_extra_passage_branch_or_same_pen_through_line_prevents_confirmation(extra):
    record, labels = _plan()
    record["paths"].append(extra)
    assert printed_array.observe(record, labels) is None


def test_printed_excess_preserves_unwired_modules_and_both_counts():
    record, labels = _plan()
    record["paths"][-1] = _stroke(99, (15, 140), (39, 140))
    route = printed_array.observe(record, labels).routes[-1]
    assert len(route.panels) == route.evidence["counted_array"]["count"] == 3
    assert route.evidence["printed_count"] == 4
    assert all(panel[0] != 46 for panel in route.panels)


def test_duplicate_or_non_unique_caption_and_missing_symbol_do_not_verify():
    record, labels = _plan()
    for rival in [replace(labels[1], bbox=labels[0].bbox), replace(labels[1], code=labels[0].code),
                  replace(labels[1], count=None), replace(labels[1], source="word")]:
        assert printed_array.observe(record, [labels[0], rival]) is None
    record["paths"].pop(0)
    assert printed_array.observe(record, labels) is None


def test_original_route_and_unrounded_label_must_be_co_located(monkeypatch):
    record, labels = _plan()
    route = printed_array.observe(record, labels).routes[0]
    label = dict(code=route.code, bbox=list(route.label_bbox))
    monkeypatch.setattr(fact_ownership, "original_labels", lambda _: [label])
    for delta, expected in [(0.0000004, route.bbox), (0.04, None)]:
        label["bbox"][0] = route.label_bbox[0] + delta
        page = fact_ownership.observe_page_ownership(record, "U1", 1, routes=[route])
        assert page.strings[0].traced_bbox == expected


def test_certificate_filter_needs_both_date_and_review_cell():
    word = dict(text="A123456789", bbox_pt=(0, 1, 50, 11))
    date = dict(text="2024年", bbox_pt=(6, 14, 43, 24))
    review = [dict(text="核", bbox_pt=(68, 1, 75, 11)), dict(text="校", bbox_pt=(53, 1, 60, 11))]
    assert wiring._certificate_code(word, [word, *review, date])
    assert not wiring._certificate_code(word, [word, *review])
    assert not wiring._certificate_code(word, [word, date])
