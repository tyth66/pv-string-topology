import ezdxf
import pymupdf

from pv_topology import tools
from pv_topology.tools.survey import trial_plan, trial_summary, measure_batch
from pv_topology.workflow.units import plan_regions


def discover_plan(root, source):
    store = tools.TaskStore(root)
    found = tools.discover(store, source)
    key = found["task_id"]
    task = store.read_task(key)
    plan = trial_plan(key, task, found["units"], inputs=store.station_inputs(key, task))
    return found, plan


def test_pdf_separates_repeated_roofs_and_keeps_uncertain_views(tmp_path):
    with pymupdf.open() as doc:
        for title in ("图纸目录 组串平面图", "桥架平面图", "防雷平面图", "甲楼组串平面图",
                      "乙楼组件串接示意图", "屋面详图", "清洗系统平面布置图", ""):
            page = doc.new_page(width=500, height=200)
            page.insert_text((10, 25), title or "Q1-01(20)", fontname="china-s" if title else "helv")
            for x in range(20, 420, 20):
                page.draw_rect((x, 40, x + 18, 52))
            page.draw_line((20, 46), (417, 46))
        doc.save(tmp_path / "views.pdf")
    found, plan = discover_plan(tmp_path, "views.pdf")
    assert len(found["units"]) == 8 and not plan.ledger["decisions"]
    assert [r["page"] for r in plan.regions if r["role"] == "wiring"] == [4, 5, 8]
    assert found["inventory"]["topology_page_candidates"] == [4, 5, 8]
    assert found["inventory"]["wiring_review_pages"] == [6]


def make_frame(layout, x, count, title):
    bounds = [x, 0, x + 200, 160]
    layout.add_lwpolyline([(x, 0), (x + 200, 0), (x + 200, 160), (x, 160)],
                          close=True, dxfattribs={"layer": "border"})
    layout.add_text(title, dxfattribs={"insert": (x + 10, 140), "height": 5})
    for i in range(count):
        left, y = x + 10 + (i % 10) * 15, 10 + (i // 10) * 20
        layout.add_lwpolyline([(left, y), (left + 12, y), (left + 12, y + 6), (left, y + 6)],
                              close=True, dxfattribs={"layer": "modules"})
    layout.add_lwpolyline([(x + 10, 13), (x + 160, 13)], dxfattribs={"layer": "cables"})
    return bounds


def test_cad_multiple_wiring_frames_keep_small_view_and_manual_override(tmp_path):
    doc = ezdxf.new()
    model = doc.modelspace()
    make_frame(model, 0, 50, "屋面防雷接地布置图")
    model.add_text("INV2-01(10)", dxfattribs={"insert": (15, 18), "height": 2})
    a = make_frame(model, 240, 20, "屋面光伏组件串接示意图")
    b = make_frame(model, 480, 10, "组串平面布置图")
    model.add_lwpolyline([(240, .01), (440, .01), (440, 160.01), (240, 160.01)],
                         close=True, dxfattribs={"layer": "border"})
    doc.saveas(tmp_path / "roof.dxf")
    found, plan = discover_plan(tmp_path, "roof.dxf")
    assert [r["bounds"] for r in plan.regions] == [a, b]
    unit = found["units"][0]
    ledger = {"units": [unit], "views": [{"unit_id": "L1", "source_ref": unit["source_ref"],
              "full": True, "overlay": False}], "decisions": {"L1": {
                  "decision": "extract", "roles": ["wiring"], "viewed": True, "reason": "Roof wiring"}}}
    assert [r["bounds"] for r in plan_regions(ledger, {})[0]] == [a, b]
    ledger["decisions"]["L1"]["regions"] = [{"role": "wiring", "bounds": [245, 1, 435, 150]}]
    assert [r["bounds"] for r in plan_regions(ledger, {})[0]] == [[245, 1, 435, 150]]


def test_cad_local_labels_and_empty_sheet_do_not_block_trial(tmp_path):
    doc = ezdxf.new()
    model = doc.modelspace()
    make_frame(model, 0, 20, "Roof")
    selected = make_frame(model, 230, 10, "Strings")
    model.add_text("INV1-01(10)", dxfattribs={"layer": "labels", "insert": (250, 18), "height": 2})
    doc.saveas(tmp_path / "views.dxf")
    found, plan = discover_plan(tmp_path, "views.dxf")
    assert [r["bounds"] for r in plan.regions] == [selected]
    batch = measure_batch(plan, tmp_path / "trial", plan.regions)
    result = trial_summary(plan, [batch], tmp_path / "trial")
    assert result["topology"], result["problems"]
    assert result["topology"]["summary"]["module_count"] == 10
    assert len(found["units"]) == 2 and not plan.ledger["decisions"]


def test_cad_borderless_repeated_labels_require_one_complete_set(tmp_path):
    doc = ezdxf.new()
    model = doc.modelspace()
    for x in range(0, 100, 10):
        model.add_lwpolyline([(x, 0), (x + 8, 0), (x + 8, 4), (x, 4)],
                             close=True, dxfattribs={"layer": "modules"})
    for x in (-200, 0, 200):
        for number in (1, 2):
            model.add_text(f"01PV{number}", dxfattribs={"insert": (x + number * 30, 6)})
    doc.saveas(tmp_path / "copies.dxf")
    found, plan = discover_plan(tmp_path, "copies.dxf")
    frame, = found["units"][0]["signals"]["wiring_frames"]
    assert (frame["component_like"], frame["label_count"]) == (10, 2)
    region, = plan.regions
    assert region["bounds"] == [-8, -8, 106, 12]
    model.add_text("01PV1", dxfattribs={"insert": (40, 6)})
    doc.saveas(tmp_path / "ambiguous.dxf")
    _, ambiguous = discover_plan(tmp_path, "ambiguous.dxf")
    assert ambiguous.regions[0]["bounds"] is None


def test_pdf_without_native_titles_keeps_untitled_wiring(tmp_path):
    with pymupdf.open() as doc:
        for _ in range(2):
            page = doc.new_page(width=140, height=90)
            for x in (32, 60):
                page.draw_rect((x, 40, x + 20, 50))
            page.draw_line((25, 45), (84, 45))
        doc.save(tmp_path / "untitled.pdf")
    _, plan = discover_plan(tmp_path, "untitled.pdf")
    assert [r["page"] for r in plan.regions] == [1, 2]
