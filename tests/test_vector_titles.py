"""Outlined PDF sheets retain full coverage without pretending OCR is native text."""

import pymupdf

from pv_topology import tools
from pv_topology.tools.survey import initialize_survey, investigation


def _sheet(doc, *, array=False, shift=0, changed=False):
    page = doc.new_page(width=700, height=500)
    page.draw_rect((350, 400, 680, 490))
    page.draw_line((350, 422), (680, 422))
    page.draw_line((350, 470), (680, 470))
    page.draw_line((515, 400), (515, 490))
    for x in range(545, 640, 15):
        page.draw_rect((x, 437, x + 10, 450), color=None, fill=(0, 0, 0))
    if array:
        for i in range(12):
            left = 50 + shift + i * 24
            top = 100 + (20 if changed and i == 4 else 0)
            page.draw_rect((left, top, left + 20, top + 10))
    return page


def _run(tmp_path, doc):
    doc.save(tmp_path / "sheets.pdf")
    store = tools.TaskStore(tmp_path)
    found = tools.discover(store, "sheets.pdf")
    key = found["task_id"]
    initialize_survey(store, key)
    ledger = store.read_artifact(key, "units")
    scope, _ = investigation(ledger)
    assert set(scope["pending"]) == set(tools.prepare_plan(store, key).pending)
    assert not ledger.get("views")
    return found["inventory"], ledger["decisions"], scope["pending"]


def test_blank_frame_requires_empty_interior_and_no_images(tmp_path):
    with pymupdf.open() as doc:
        for i in range(3):
            page = doc.new_page(width=500, height=350)
            page.draw_rect((10, 10, 490, 340))
            if i == 1:
                page.draw_line((30, 120), (340, 120))
            if i == 2:
                pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 16, 16))
                pix.clear_with(180)
                page.insert_image((10, 10, 490, 340), pixmap=pix)
        _, decisions, pending = _run(tmp_path, doc)
    assert decisions["P1"]["decision"] == "ignore"
    assert set(pending) == {"P2", "P3"}


def test_local_vector_title_isolated_from_native_text_and_access(tmp_path, monkeypatch):
    from pv_topology.extract.pdf import vector_titles

    titles = iter(
        ["支架及基础设计说明", "设备安装大样图", "组串接入表", "组串接线图", "组串接线图及支架安装图", ""]
    )

    def read(page, bbox):
        assert 515 <= bbox.x0 < 545 and 640 < bbox.x1 <= 680
        assert 422 <= bbox.y0 < 437 and 450 < bbox.y1 <= 470
        return next(titles)

    monkeypatch.setattr(vector_titles, "_read", read)
    with pymupdf.open() as doc:
        for i in range(6):
            page = _sheet(doc)
            page.draw_line((20, 80 + i), (120, 80 + i))
        inventory, decisions, pending = _run(tmp_path, doc)
    assert inventory["access_page_candidates"] == [3]
    assert inventory["topology_title_page_candidates"] == [4, 5]
    assert decisions["P1"]["roles"] == ["notes"]
    assert decisions["P2"]["roles"] == ["drawing"]
    assert set(pending) == {"P3", "P4", "P5", "P6"}
    assert all(p["word_count"] == 0 for p in inventory["pages"])
    assert inventory["pages"][0]["vector_title"]["bbox_pt"]


def test_auxiliary_array_needs_matching_geometry_and_no_wiring_conflict(tmp_path, monkeypatch):
    from pv_topology.extract.pdf import vector_titles

    titles = iter(["光伏线路走向平面布置图", "支架平面布置图", "组件接地平面布置图", "支架平面布置图"])
    monkeypatch.setattr(vector_titles, "_read", lambda *_: next(titles))
    with pymupdf.open() as doc:
        for i in range(4):
            page = _sheet(doc, array=True, shift=2 * i, changed=i == 2)
            if i in (0, 3):
                for j in range(14):
                    page.draw_polyline(
                        [(45, 80 + j), (300, 80 + j), (300, 81 + j), (45, 80 + j)],
                        color=None,
                        fill=(1, 0, 0),
                        closePath=False,
                    )
        inventory, decisions, pending = _run(tmp_path, doc)
    assert decisions["P1"]["roles"] == ["wiring"]
    assert decisions["P2"]["decision"] == "reference"
    assert inventory["pages"][1]["vector_title"]["matched_wiring_page"] == 1
    assert set(pending) == {"P3", "P4"}
    assert 2 not in inventory["wiring_review_pages"]


def test_rotated_directory_and_empty_border_in_display_coordinates(tmp_path, monkeypatch):
    from pv_topology.extract.pdf import vector_titles

    def read(page, bbox):
        assert bbox.x1 > 650 and bbox.y1 < 100
        return "工程施工图图纸目录"

    monkeypatch.setattr(vector_titles, "_read", read)
    with pymupdf.open() as doc:
        for count in (24, 0):
            page = doc.new_page(width=500, height=700)
            page.set_rotation(270)
            page.draw_quad(pymupdf.Quad((490, 10), (10, 10), (490, 690), (10, 690)))
            for i in range(count):
                page.draw_line((50 + i * 15, 30), (50 + i * 15, 600))
        _, decisions, pending = _run(tmp_path, doc)
    assert not pending
    assert decisions["P1"]["roles"] == ["notes"]
    assert decisions["P2"]["decision"] == "ignore"


def test_no_local_chinese_data_leaves_unread_title_for_review(tmp_path, monkeypatch):
    monkeypatch.setenv("TESSDATA_PREFIX", str(tmp_path))
    with pymupdf.open() as doc:
        _sheet(doc)
        inventory, decisions, pending = _run(tmp_path, doc)
    assert not decisions and "P1" in pending
    assert "vector_title" not in inventory["pages"][0]


def test_shared_rails_require_both_titles_and_full_retained_array():
    from pv_topology.tools.reverse import _shared_rails

    units = []
    decisions, observed = {}, {}
    for n, term in enumerate(("线路走向", "支架平面布置图", "接地平面布置图"), 1):
        uid = f"P{n}"
        title = (
            {"kind": "wiring", "text": term}
            if n == 1
            else {"kind": "auxiliary", "text": term, "matched_wiring_page": 1, "matched_modules": 8}
        )
        units.append(dict(unit_id=uid, source_ref=dict(source_id="main", page=n), signals={"vector_title": title}))
        decisions[uid] = dict(origin="automatic", decision="extract" if n == 1 else "reference")
        observed[uid] = {"labels": [], "paths": []}
    ledger = dict(units=units, decisions=decisions)
    members = {"P1": []}
    for x in (0, 30):
        boxes = [[x, y, x + 20, y + 10] for y in range(0, 40, 10)]
        members["P1"].extend((f"M{x}-{i}", bounds) for i, bounds in enumerate(boxes))
        for uid in ("P2", "P3"):
            for offset in (4, 16):
                observed[uid]["paths"].append(dict(bbox=[x + offset, 0, x + offset, 40], outlines=boxes))
    observed["P2"]["paths"].append(dict(bbox=[0, 5, 50, 5], outlines=[[0, 0, 20, 10], [30, 0, 50, 10]]))
    assert _shared_rails(ledger, observed, members) == {"P2": {0, 1, 2, 3}, "P3": {0, 1, 2, 3}}
    assert not _shared_rails(ledger, observed, {"P1": members["P1"][:-1]})
    moved = members["P1"][:-1] + [("last", [80, 30, 100, 40])]
    assert not _shared_rails(ledger, observed, {"P1": moved})
    observed["P3"]["labels"] = [{"code": "A1"}]
    assert not _shared_rails(ledger, observed, members)
    observed["P3"]["labels"].clear()
    observed["P3"]["paths"].pop()
    assert not _shared_rails(ledger, observed, members)
