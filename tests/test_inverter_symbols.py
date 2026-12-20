"""Hatching is equipment ink only with a co-located, readable inverter caption."""

from types import SimpleNamespace

import pytest

from pv_topology.extract.pdf.inverter_symbols import inverter_symbols
from pv_topology.tools.system_links import apply_system_links, symbol_devices
from test_counted_outline_labels import outlined_page


def drawing(text="7#NB1(2)(50k)"):
    paths = outlined_page(text)["paths"]
    common = dict(type="s", stroke=(0, 0, 0), width_pt=.72, bbox_pt=[-22, 23, 8, 53])
    hatch = dict(common, items=[["l", [-22, 23], [8, 53]], ["l", [-22, 38], [-7, 53]],
                                ["l", [-7, 23], [8, 38]]])
    frame = dict(common, items=[["qu", [-22, 23], [8, 23], [8, 53], [-22, 53]],
                                ["l", [-22, 23], [8, 23]]])
    return [dict(p, seqno=i) for i, p in enumerate([hatch, frame, *paths])]


def test_symbol_and_caption_are_separate_original_observations():
    paths = drawing()
    symbol, = inverter_symbols(paths)
    assert symbol["inverter_id"] == "7#NB1(2)" and symbol["rating_kw"] == 50
    assert symbol["symbol_ref"]["seqnos"] == [0, 1]
    assert symbol["caption_ref"]["seqnos"] == list(range(2, len(paths)))


@pytest.mark.parametrize("text", ["7#NB1-01(18块)", "7#NB1(50)", "7#NB1(50k)X", "7#AB1(50k)"])
def test_non_equipment_caption_does_not_hide_wires(text):
    assert not list(inverter_symbols(drawing(text)))


def test_never_mask_extra_wire_inside_or_leaving_symbol():
    paths = drawing()
    paths[0]["items"].append(["l", [-22, 25], [8, 25]])
    assert not list(inverter_symbols(paths))
    paths = drawing()
    paths[1]["items"][1][2] = [18, 23]
    assert not list(inverter_symbols(paths))


def test_missing_partition_stays_ambiguous_and_same_capacity_is_not_identity():
    plan = SimpleNamespace(ledger=dict(units=[dict(unit_id="P1", source_ref=dict(page=1))],
                                      regions=[dict(unit_id="P1", region_id="r", role="wiring", source_id="m",
                                                    decision="extract", bounds=[-30, 0, 500, 200], page=1)]),
                           pending={"P2"})
    symbols = [next(inverter_symbols(drawing(f"7#NB1({n})(50k)"))) for n in (1, 2)]
    symbols[1]["symbol_ref"]["bbox"] = [10, 23, 40, 53]
    devices = list(symbol_devices(plan, {"P1": dict(inverter_symbols=symbols)}))
    work = dict(summary={}, strings=[], modules={}, connection_observations=[])
    for i, code in enumerate(["7#NB1", "7#NB1(1)", "7#NB1(2)", "7#NB1(2)", "7#NB1(2)"]):
        sid = f"{code}-0{i}"
        ref = dict(region_id="r", unit_id="P1", bbox=[12, 24, 36, 48])
        work["modules"][i] = dict(source_ref=ref)
        work["strings"].append(dict(string_uid=i, string_id=sid, group_id=code, label_text=sid + "(1块)",
                                    member_ids=[i], source_ref=ref, region_id="r", module_count=1,
                                    declared_module_count=1, membership_reverse_status="supported", evidence_status={}))
        work["connection_observations"].append(dict(string_uid=i, string_id=sid, inverter_id=None,
                                                   inverter_basis="inverter_unresolved", inverter_status="unresolved",
                                                   mppt=None, terminal=None))
    work["connection_observations"][-1].update(inverter_id="other", inverter_status="confirmed", inverter_basis="explicit")
    issues = []
    result = apply_system_links(plan, work, dict(routes=[]), [], {0, 1, 2, 4}, issues, devices)
    ambiguous, first, second, unverified, explicit = result["connection_observations"]
    assert not ambiguous["inverter_id"] and ambiguous["inverter_candidates"] == ["7#NB1(1)", "7#NB1(2)"]
    assert first["inverter_id"] == "7#NB1(1)" and second["inverter_id"] == "7#NB1(2)"
    assert first["mppt"] is None and second["terminal"] is None
    assert unverified["inverter_id"] is None and explicit["inverter_id"] == "other"
    assert issues[0]["type"] == "original_access_conflict"

    # A remote array must not enlarge the accepted local zone, even with an identical prefix.
    work["modules"][3]["source_ref"]["bbox"] = [980, 24, 1004, 48]
    result = apply_system_links(plan, work, dict(routes=[]), [], {1, 2, 3}, [], devices)
    assert result["connection_observations"][2]["inverter_id"] == "7#NB1(2)"
    assert result["connection_observations"][3]["inverter_id"] is None
    work["strings"][2]["declared_module_count"] = 2
    result = apply_system_links(plan, work, dict(routes=[]), [], {1, 2}, [], [*devices, devices[0]])
    assert result["connection_observations"][1]["inverter_id"] is None
    assert result["connection_observations"][2]["inverter_id"] is None


def test_device_ink_does_not_hide_real_wire_crossing_its_frame(tmp_path):
    import pymupdf

    from pv_topology.extract.pdf.strings import prepare_region
    from pv_topology.extract.sources import pdf_page
    from pv_topology.tools.reverse import _observe

    path = tmp_path / "symbol.pdf"
    with pymupdf.open() as doc, pymupdf.open() as ink:
        page = doc.new_page(width=370, height=150)
        for x in (8, 40, 72, 104):
            page.draw_rect((x, 23, x + 30, 53), width=.3)
        page.draw_line((6, 38), (140, 38), width=.72)
        shape = page.new_shape()
        for a, b in [((8, 23), (38, 53)), ((8, 38), (23, 53)), ((23, 23), (38, 38))]:
            shape.draw_line(a, b)
        shape.finish(width=.72, closePath=False)
        shape.commit()
        page.draw_rect((8, 23, 38, 53), width=.72)
        label = ink.new_page(width=370, height=150)
        label.insert_text((43, 48), "7#NB1(50k)", fontname="tiro", fontsize=30)
        with pymupdf.open("svg", label.get_svg_image(text_as_path=True).encode()) as svg:
            with pymupdf.open("pdf", svg.convert_to_pdf()) as glyphs:
                page.show_pdf_page(page.rect, glyphs, 0)
        doc.save(path)
        source = pdf_page(page, True)
    config = dict(region_id="P1-R1", bounds_pt=source["display_bbox_pt"], label=dict(style="counted_outlines"),
                  module=dict(stroke=[0, 0, 0], size_pt=[30, 30], size_tolerance_pt=.05),
                  cable=dict(encoding="stroked-polylines", stroke=[[0, 0, 0]], width_range=[.68, .76],
                             min_span=1, join_tolerance=.72))
    result = prepare_region(source, {}, config, 0, [], .25)
    route, = result["routes"]
    assert len(route["ordered_module_ids"]) == len(result["modules"]) == 4
    assert route["source_ref"]["seqnos"] == [4]
    observed = _observe(path, [dict(unit_id="P1", source_ref=dict(page=1))])["P1"]
    assert result["inverter_symbols"] == observed["inverter_symbols"]
    assert observed["inverter_symbols"][0]["symbol_ref"]["seqnos"] == [5, 6]
    wire, = observed["paths"]
    assert len(wire["outlines"]) == 4
