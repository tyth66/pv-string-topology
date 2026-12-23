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


def test_generic_cad_codes_need_array_proximity_unless_explicitly_configured(tmp_path):
    doc = ezdxf.new()
    model = doc.modelspace()
    make_frame(model, 0, 10, "组串平面布置图")
    for x, y, label in [(22, 18, "S1"), (85, 18, "S2"), (85, 500, "S1"), (22, 530, "XX-1")]:
        model.add_text(label, dxfattribs={"layer": "notes", "insert": (x, y), "height": 2})
    doc.saveas(tmp_path / "labels.dxf")
    store = tools.TaskStore(tmp_path)
    result = tools.discover(store, "labels.dxf")
    signals = result["units"][0]["signals"]
    assert signals["label_count"] == signals["wiring_frames"][0]["label_count"] == 2
    assert {a["text"] for a in result["inventory"]["layouts"][0]["string_anchors"]} == {"S1", "S2"}
    custom = tools.discover(store, "labels.dxf", label_pattern=r"^XX-\d+$")
    assert custom["units"][0]["signals"]["label_count"] == 3


def test_pdf_title_and_device_notes_are_not_table_headers(tmp_path):
    from pv_topology.tools.survey import initialize_survey

    with pymupdf.open() as doc:
        page = doc.new_page(width=500, height=260)
        page.insert_text((10, 25), "甲楼组串平面布置图", fontname="china-s")
        page.insert_text((10, 145), "组串式逆变器", fontname="china-s")
        for x in range(20, 420, 20):
            page.draw_rect((x, 40, x + 18, 52))
        page.draw_line((20, 46), (417, 46))
        page = doc.new_page(width=500, height=260)
        page.insert_text((20, 40), "逆变器", fontname="china-s")
        page.insert_text((20, 90), "BVR-25")
        page.draw_rect((410, 210, 470, 245))
        page.draw_line((410, 222), (470, 222))
        doc.save(tmp_path / "views.pdf")
    store = tools.TaskStore(tmp_path)
    found = tools.discover(store, "views.pdf")
    assert found["inventory"]["access_page_candidates"] == []
    assert found["inventory"]["topology_page_candidates"] == [1]
    initialize_survey(store, found["task_id"])
    plan = tools.prepare_plan(store, found["task_id"])
    assert not plan.pending
    assert [r["unit_id"] for r in plan.regions] == ["P1"]


def test_pdf_legend_survives_other_device_labels_and_real_table_stays_pending(tmp_path):
    from pv_topology.tools.survey import initialize_survey

    with pymupdf.open() as doc:
        for mixed in (False, True):
            page = doc.new_page(width=520, height=350)
            for index, text in enumerate(("组串平面图", "图例", "N01ZC03", "逆变器编号", "组串编号")):
                page.insert_text((55 if index == 2 else 20, 20 + 21 * index), text,
                                 fontname="helv" if index == 2 else "china-s")
            page.insert_text((345, 96), "逆变器", fontname="china-s")
            for x in range(20, 420, 20):
                page.draw_rect((x, 140, x + 18, 152))
            page.draw_line((20, 146), (417, 146))
            if mixed:
                for x, title in ((80, "组串编号"), (170, "MPPT"), (240, "端子编号")):
                    page.insert_text((x, 210), title, fontname="china-s")
                page.insert_text((170, 235), "MPPT1")
        doc.save(tmp_path / "legend.pdf")
    store = tools.TaskStore(tmp_path)
    found = tools.discover(store, "legend.pdf")
    initialize_survey(store, found["task_id"])
    plan = tools.prepare_plan(store, found["task_id"])
    assert plan.pending == ["P2"]
    assert plan.ledger["decisions"]["P1"]["roles"] == ["wiring"]
    assert plan.regions[0]["unit_id"] == "P1"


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


def test_native_legend_and_rotated_split_string_codes_over_raster(tmp_path):
    from pv_topology.tools.survey import initialize_survey

    with pymupdf.open() as doc:
        page = doc.new_page(width=520, height=350)
        pix = pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 520, 350), False)
        pix.clear_with(255)
        page.insert_image(page.rect, pixmap=pix)
        for index, text in enumerate(("光伏组串连接图", "图例", "N01 ZC03", "逆变器编号", "组串编号")):
            page.insert_text((55 if index == 2 else 20, 20 + 21 * index), text,
                             fontname="helv" if index == 2 else "china-s")
        for x in range(20, 420, 20):
            page.draw_rect((x, 140, x + 18, 152))
        page.draw_line((20, 146), (417, 146))
        for n in (2, 3):
            page.insert_text((80 * n, 180), f"N01 ZC0{n}", rotate=270)
        doc.save(tmp_path / "mixed.pdf")
    store = tools.TaskStore(tmp_path)
    found = tools.discover(store, "mixed.pdf")
    initialize_survey(store, found["task_id"])
    plan = tools.prepare_plan(store, found["task_id"])
    assert plan.ledger["units"][0]["signals"]["label_count"] == 2
    assert plan.ledger["decisions"]["P1"]["roles"] == ["wiring"]
