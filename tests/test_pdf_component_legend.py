"""PDF component legends must not become roof inventory."""
from math import dist

from pv_topology.extract.pdf.strings import prepare_region


def _strip(start, end):
    length = dist(start, end)
    dx = (start[1] - end[1]) / (2 * length)
    dy = (end[0] - start[0]) / (2 * length)
    a, b = (start[0] + dx, start[1] + dy), (start[0] - dx, start[1] - dy)
    c, d = (end[0] + dx, end[1] + dy), (end[0] - dx, end[1] - dy)
    return [["l", p, q] for p, q in [(a, b), (b, c), (c, a), (b, d), (d, c), (c, b)]]


def _rectangle(seqno, bounds):
    x0, y0, x1, y1 = bounds
    return {"seqno": seqno, "type": "s", "stroke": [0, 0, 0], "fill": None,
            "items": [["qu", [x0, y0], [x1, y0], [x1, y1], [x0, y1]]],
            "bbox_pt": list(bounds)}


def _ribbon(seqno, start, end):
    items = _strip(start, end)
    xs, ys = zip(*(point for item in items for point in item[1:]))
    return {"seqno": seqno, "type": "fs", "fill": [0, 0, 0], "stroke": [0, 0, 0],
            "width_pt": 0, "items": items, "bbox_pt": [min(xs), min(ys), max(xs), max(ys)]}


def _prepared_region():
    paths = [
        _rectangle(1, [32, 40, 42, 60]),
        _rectangle(2, [200, 40, 210, 60]),
        _rectangle(3, [210.2, 40, 220.2, 60]),
        _rectangle(4, [220.4, 40, 230.4, 60]),
        _rectangle(5, [320, 40, 330, 60]),
        _rectangle(6, [240, 40, 250, 60]),
        _rectangle(7, [230.6, 40, 240.6, 60]),
        _ribbon(10, (190, 50), (255, 50)),
    ]
    page = {
        "page": 7,
        "display_bbox_pt": [0, 0, 400, 300],
        "unrotated_to_display": [1, 0, 0, 1, 0, 0],
        "paths": paths,
        "words": [
            {"text": "光伏组件", "bbox_pt": [68, 40, 118, 64], "line": [0, 0]},
            {"text": "光伏组件", "bbox_pt": [250, 40, 300, 64], "line": [1, 0]},
            {"text": "光伏组件", "bbox_pt": [100, 220, 150, 244], "line": [2, 0]},
        ],
    }
    region = {
        "page": 7,
        "region_id": "P7-R1",
        "bounds_pt": page["display_bbox_pt"],
        "module": {"size_pt": [10, 20], "size_tolerance_pt": .1, "stroke": [0, 0, 0]},
        "cable": {"encoding": "filled-stroked-ribbons", "fill": [[0, 0, 0]],
                  "width_range": [.8, 1.2], "min_span": 3, "join_tolerance": .3},
        "label": {"style": "native_text", "id_pattern": "(S[0-9]+)"},
    }
    return prepare_region(page, {"file": "fixture.pdf"}, region, 0, [], .1)


def test_isolated_component_legend_is_not_inventory_while_array_cells_remain():
    prepared = _prepared_region()

    assert [module["source_ref"]["seqnos"] for module in prepared["modules"]] == [
        [2], [3], [4], [5], [6], [7],
    ]
    assert {module_id for route in prepared["routes"] for module_id in route["ordered_module_ids"]} == {
        "P7-Q2", "P7-Q3", "P7-Q4", "P7-Q6", "P7-Q7",
    }
