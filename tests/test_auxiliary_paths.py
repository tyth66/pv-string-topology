"""An unexplained passage can be retired only with independent local drawing evidence."""

import pymupdf
import pytest

from pv_topology import tools
from pv_topology.tools.reverse import _observe
from test_original_acceptance import booklet, wiring_config


@pytest.mark.parametrize("mark", ["complete", "empty", "off_center", "long_wire", "oversized", "other_layer"])
def test_crosshair_requires_original_dot_and_two_short_centered_arms(tmp_path, mark):
    with pymupdf.open() as doc:
        page = doc.new_page(width=120, height=100)
        for y in (30, 50):
            page.draw_rect((35, y, 75, y + 20), width=.3)
        drawing = page.new_shape()
        radius = 15 if mark == "oversized" else 10
        drawing.draw_line((55 - radius, 50), (55 + radius, 50))
        drawing.draw_line((55, 20 if mark == "long_wire" else 50 - radius), (55, 50 + radius))
        drawing.finish(closePath=False)
        drawing.commit()
        if mark != "empty":
            dot = page.new_shape()
            for i in range(25):
                x = (44 if mark == "off_center" else 52) + i / 4
                dot.draw_line((x, 47), (x + .1, 53))
            dot.finish(closePath=False, oc=doc.add_ocg("OTHER") if mark == "other_layer" else 0)
            dot.commit()
        doc.save(tmp_path / "cross.pdf")
    unit = dict(unit_id="P1", source_ref=dict(page=1))
    routes = _observe(tmp_path / "cross.pdf", [unit])["P1"]["paths"]
    assert routes
    tagged = [p for p in routes if p.get("auxiliary", {}).get("kind") == "crosshair"]
    assert len(tagged) == int(mark == "complete")


def test_table_grid_is_not_an_omitted_wiring_diagram(tmp_path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=220, height=200)
        for x in (20, 60, 100):
            page.draw_rect((x, 10, x + 40, 50), color=(0, 1, 1))
            for y in (20, 30, 40):
                page.draw_line((x, y), (x + 40, y), color=(0, 1, 1))
            for y in (13, 23, 33):
                page.draw_polyline([(x + k, y + k % 2 * 4) for k in range(12)], color=None, fill=(0, 0, 0))
        for x in (20, 60, 100):
            page.draw_rect((x, 95, x + 40, 135), color=(0, 1, 1))
        page.draw_line((20, 115), (140, 115), color=(0, 1, 1))
        doc.save(tmp_path / "table.pdf")
    unit = dict(unit_id="P1", source_ref=dict(page=1))
    paths = _observe(tmp_path / "table.pdf", [unit])["P1"]["paths"]
    assert any(p["outlines"][0][1] == 10 and p.get("auxiliary", {}).get("kind") == "table_grid" for p in paths)
    assert any(p["outlines"][0][1] == 95 and "auxiliary" not in p for p in paths)


@pytest.mark.parametrize("case", ["occupied", "one_row", "unsegmented", "shifted", "empty_column"])
def test_stroked_schedule_requires_segmented_rules_and_multiple_rows_in_every_column(tmp_path, case):
    with pymupdf.open() as doc:
        page = doc.new_page(width=180, height=220)
        for x in (20, 50, 80):
            page.draw_rect((x, 20, x + 30, 170))
            for y in (26, 50, 80, 110, 140):
                if case == "unsegmented" and y == 80:
                    continue
                station = y + (2 if case == "shifted" and x == 50 else 0)
                page.draw_line((x, station), (x + 30, station))
            if case == "empty_column" and x == 50:
                continue
            for y in (35, 60 if case != "one_row" else 42):
                page.draw_polyline([(x + 5 + k * .5, y + k % 2 * 4) for k in range(12)])
        if case == "unsegmented":
            page.draw_line((20, 80), (110, 80))
        doc.save(tmp_path / "grid.pdf")
    unit = dict(unit_id="P1", source_ref=dict(page=1))
    paths = _observe(tmp_path / "grid.pdf", [unit])["P1"]["paths"]
    rules = [p for p in paths if p["bbox"][1] == 80]
    if case != "shifted":
        assert rules
    assert any(p.get("auxiliary", {}).get("kind") == "table_grid" for p in rules) == (case == "occupied")


@pytest.mark.parametrize("case", ["reference", "wiring", "partial", "label"])
def test_local_exclusion_never_hides_a_real_string(tmp_path, monkeypatch, case):
    from pv_topology.tools import reverse

    store, task, _ = booklet(tmp_path, [("Q1-01", 3)])
    tools.extract(store, task, wiring_config())
    plan = tools.prepare_plan(store, task)
    topology = store.read_artifact(task, "topology")
    observation = reverse._original_observations(plan, None)
    (route,) = observation["P1"]["paths"]
    route["auxiliary"] = dict(kind="table_grid", seqnos=[1, 2, 3])
    if case != "wiring":
        plan.ledger["decisions"]["P1"].update(decision="reference", roles=["system"])
    if case == "label":
        observation["P1"]["labels"][0]["bbox"] = [35, 41, 40, 45]
    else:
        observation["P1"]["labels"] = []
    if case == "partial":
        route["outlines"][0] = [1, 40, 21, 50]
    else:
        topology.update(modules={}, strings=[], connection_observations=[])
    monkeypatch.setattr(reverse, "_original_observations", lambda *_: observation)
    issues, report = reverse.reverse_check(plan, topology)
    assert any(i["type"] == "unexplained_wiring" for i in issues) == (case != "reference")
    if case == "reference":
        assert report["auxiliary_paths"]["by_kind"] == {"table_grid": 1}


def test_both_rails_need_clamps_at_edge_and_seam(tmp_path):
    for count in (3, 4):
        with pymupdf.open() as doc:
            page = doc.new_page(width=160, height=100)
            for y in (10, 40):
                page.draw_rect((20, y, 90, y + 30))
            for x in (32, 78):
                page.draw_line((x, 10), (x, 70))
            for x, y in [(32, 10), (32, 40), (78, 10), (78, 40)][:count]:
                page.draw_rect((x - 3, y - 1, x + 3, y + 1))
            path = tmp_path / f"{count}.pdf"
            doc.save(path)
        routes = _observe(path, [dict(unit_id="P1", source_ref=dict(page=1))])["P1"]["paths"]
        assert len(routes) == 2
        assert [r["auxiliary"]["kind"] for r in routes if "auxiliary" in r] == ["clamped_rails"] * (
            2 if count == 4 else 0
        )


def test_narrow_strip_needs_both_hatch_directions_and_distinct_module_size(tmp_path):
    from shapely import STRtree
    from pv_topology.tools.auxiliary_paths import auxiliary_locations

    for cross in (False, True):
        with pymupdf.open() as doc:
            page = doc.new_page(width=150, height=100)
            for x in (20, 62):
                page.draw_rect((x, 40, x + 40, 50))
                page.draw_rect((x + 0.4, 40.4, x + 39.6, 49.6))
                for i in range(1, 27, 2):
                    page.draw_line((x + i, 41), (x + i + 8, 49))
                    if cross:
                        page.draw_line((x + i, 49), (x + i + 8, 41))
            page.draw_line((15, 45), (110, 45), color=(1, 0, 0))
            path = tmp_path / f"{cross}.pdf"
            doc.save(path)
        routes = _observe(path, [dict(unit_id="P1", source_ref=dict(page=1))])["P1"]["paths"]
        route = next(r for r in routes if r["bbox"] == [15, 45, 110, 45])
        assert ("auxiliary" in route) == cross
        if cross:
            assert route["auxiliary"]["kind"] == "hatched_strip"
            matched = [([None, None], [20, 40, 102, 50])]
            for short in (10, 20):
                excluded = auxiliary_locations([route], matched, [("m", (0, 0, 40, short))], STRtree([]), "extract")
                assert bool(excluded) == (short == 20)


@pytest.mark.parametrize("order", [0, 1])
def test_a_real_passage_at_the_same_location_still_requires_review(order):
    from shapely import STRtree
    from pv_topology.tools.auxiliary_paths import auxiliary_locations

    routes = [{}, {}]
    routes[order]["auxiliary"] = dict(kind="table_grid", seqnos=[1, 2])
    matched = [([None, None], [20, 10, 100, 30])] * 2
    assert not auxiliary_locations(routes, matched, [], STRtree([]), "reference")


@pytest.mark.parametrize("variant", ["grounded", "no_slash", "incomplete", "same_width", "offset"])
def test_grounded_protection_branch_requires_both_symbol_and_earth(tmp_path, variant):
    with pymupdf.open() as doc:
        page = doc.new_page(width=160, height=200)
        for y in (40, 100):
            page.draw_rect((55, y, 65, y + 20))
        page.draw_line((60, 20), (60, 140))
        if variant != "no_slash":
            page.draw_line((48, 119), (72, 101))
        for index, radius in enumerate((6, 3, 1.5)):
            if variant == "incomplete" and index == 2:
                break
            if variant == "same_width":
                radius = 6
            x = 65 if variant == "offset" else 60
            y = 140 + index * 3
            page.draw_line((x - radius, y), (x + radius, y))
        doc.save(tmp_path / "branch.pdf")
    unit = dict(unit_id="P1", source_ref=dict(page=1))
    route, = _observe(tmp_path / "branch.pdf", [unit])["P1"]["paths"]
    assert (route.get("auxiliary", {}).get("kind") == "grounded_protection") == (variant == "grounded")
