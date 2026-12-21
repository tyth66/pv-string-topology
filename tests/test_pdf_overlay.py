import io
import json
from unittest.mock import patch

import pymupdf
import pytest
from PIL import Image

from pv_topology.tools import booklet
from pv_topology.workspace import TaskStore


MODULES = [
    {"source_ref": {"bbox": [20, 20, 60, 40]}},
    {"source_ref": {"bbox": [75, 20, 115, 40]}},
    {"source_ref": {"bbox": [120, 70, 135, 90]}},
]
ROUTES = [{"source_polyline_pt": [[10, 40], [80, 40], [80, 80]]}]


def _task(tmp_path, modules=MODULES, routes=ROUTES, page_size=(100, 140)):
    pdf = tmp_path / "book.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=page_size[0], height=page_size[1])
        page.set_rotation(270)
        page.draw_rect(pymupdf.Rect(20, 20, 60, 40) * page.derotation_matrix,
                       color=(.2, .6, .2), width=1)
        document.save(pdf)
    store = TaskStore(tmp_path)
    task_id = store.new_task_id()
    directory = store.task_directory(task_id, create=True)
    store.write_artifact(task_id, "task", {
        "source": str(pdf), "drawing": str(pdf), "references": {},
        "sources": {"main": {"source": str(pdf), "drawing": str(pdf)}},
    })
    store.write_artifact(task_id, "units", {
        "units": [{"unit_id": "P1", "kind": "page", "source_ref": {"source_id": "main", "page": 1},
                   "signals": {}, "suggested": {"roles": ["wiring"]}}],
        "decisions": {}, "views": [],
    })
    store.write_artifact(task_id, "result", {
        "status": "completed",
        "region_results": {"P1-R1": {"unit_id": "P1", "status": "done", "role": "wiring"}},
    })
    region = directory / "regions" / "P1-R1"
    region.mkdir(parents=True)
    (region / "extraction.json").write_text(json.dumps({"manifest": {
        "inventory": {"modules": modules}, "routes": routes,
    }}))
    return store, task_id, pdf


def _legacy_pixmap(pdf, modules=MODULES, routes=ROUTES, bbox=None, scale=2.0):
    with pymupdf.open(pdf) as document:
        page = document[0]
        rect = pymupdf.Rect(bbox) & page.rect if bbox is not None else page.rect
        for module in modules:
            page.draw_rect(pymupdf.Rect(module["source_ref"]["bbox"]) * page.derotation_matrix,
                           color=(0, .4, 1), width=.6)
        for route in routes:
            page.draw_polyline(
                [pymupdf.Point(point) * page.derotation_matrix for point in route["source_polyline_pt"]],
                color=(.9, .1, .05), width=1)
        return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=rect, colorspace=pymupdf.csRGB)


def _rgb(image_bytes):
    return Image.open(io.BytesIO(image_bytes)).convert("RGB")


def test_pdf_overlay_batches_paths_and_preserves_rendered_pixels(tmp_path):
    store, task_id, pdf = _task(tmp_path)
    commits = []
    original_commit = pymupdf.Shape.commit

    def record_commit(shape, overlay=True):
        commits.append(overlay)
        return original_commit(shape, overlay)

    with patch.object(pymupdf.Page, "draw_rect", side_effect=AssertionError("per-shape draw_rect")), \
         patch.object(pymupdf.Page, "draw_polyline", side_effect=AssertionError("per-shape draw_polyline")), \
         patch.object(pymupdf.Shape, "commit", record_commit):
        image, meta = booklet.view_unit(store, task_id, "P1", overlay=True, scale=2.0)

    assert commits == [True]
    assert meta["overlay"] is True
    assert meta["source_ref"]["coordinate_frame"] == "pdf_display_pt"
    assert meta["bbox"] == [0.0, 0.0, 140.0, 100.0]

    expected = _legacy_pixmap(pdf)
    actual_image = _rgb(image)
    expected_image = _rgb(expected.tobytes("png"))
    assert actual_image.size == expected_image.size == (280, 200)
    assert actual_image.tobytes() == expected_image.tobytes()

    # The route is drawn after module rectangles, and the open polyline stays open.
    overlap = actual_image.getpixel((80, 80))
    blue_edge = actual_image.getpixel((190, 80))
    unclosed_midpoint = actual_image.getpixel((90, 120))
    assert overlap[0] > overlap[2]
    assert blue_edge[2] > blue_edge[0]
    assert unclosed_midpoint == (255, 255, 255)


def test_pdf_overlay_clip_preserves_bounds_and_errors_leave_ledger_unchanged(tmp_path):
    store, task_id, pdf = _task(tmp_path)
    requested = [-10, 15, 90, 65]
    image, meta = booklet.view_unit(store, task_id, "P1", bbox=requested, scale=1.5, overlay=True)
    expected = _legacy_pixmap(pdf, bbox=requested, scale=1.5)

    assert meta["bbox"] == [0.0, 15.0, 90.0, 65.0]
    assert meta["source_ref"]["bbox"] == meta["bbox"]
    assert meta["source_ref"]["coordinate_frame"] == "pdf_display_pt"
    actual_image = _rgb(image)
    assert actual_image.size == (expected.width, expected.height)
    assert actual_image.tobytes() == _rgb(expected.tobytes("png")).tobytes()

    ledger = store.read_artifact(task_id, "units")
    assert ledger["views"] == [{
        "unit_id": "P1", "source_ref": meta["source_ref"], "full": False, "overlay": True,
    }]

    ledger_path = store.task_directory(task_id) / "units.json"
    before = ledger_path.read_bytes()
    with pytest.raises(ValueError, match="Crop does not intersect the page"):
        booklet.view_unit(store, task_id, "P1", bbox=[200, 200, 250, 250], overlay=True)
    assert ledger_path.read_bytes() == before


def test_view_unit_keeps_overlay_and_original_view_records(tmp_path):
    store, task_id, _ = _task(tmp_path)
    full_overlay, overlay_meta = booklet.view_unit(store, task_id, "P1", overlay=True)
    full_original, original_meta = booklet.view_unit(store, task_id, "P1", overlay=False)
    crop_overlay, crop_meta = booklet.view_unit(
        store, task_id, "P1", bbox=[10, 15, 90, 65], overlay=True)
    repeated, repeated_meta = booklet.view_unit(store, task_id, "P1", bbox=[10, 15, 90, 65], overlay=True)

    assert repeated == crop_overlay
    assert repeated_meta == crop_meta
    assert full_overlay != full_original
    assert original_meta["overlay"] is False
    assert overlay_meta["overlay"] is True
    ledger = store.read_artifact(task_id, "units")
    assert ledger["views"] == [
        {"unit_id": "P1", "source_ref": overlay_meta["source_ref"], "full": True, "overlay": True},
        {"unit_id": "P1", "source_ref": original_meta["source_ref"], "full": True, "overlay": False},
        {"unit_id": "P1", "source_ref": crop_meta["source_ref"], "full": False, "overlay": True},
    ]


def test_pdf_render_caps_pixels_before_rendering_and_keeps_overview_out_of_evidence(tmp_path):
    from pv_agent.coverage import _check_source_ref

    store, task_id, _ = _task(tmp_path, page_size=(4000, 3000))
    matrices = []
    original = pymupdf.Page.get_pixmap

    def capture_pixmap(page, *args, **kwargs):
        matrices.append(kwargs["matrix"])
        return original(page, *args, **kwargs)

    with patch.object(pymupdf.Page, "get_pixmap", capture_pixmap):
        image, meta = booklet.view_unit(store, task_id, "P1", scale=2.0)

    rendered = _rgb(image)
    assert rendered.width * rendered.height <= booklet.PDF_RENDER_MAX_PIXELS
    assert meta["scale"] < 1.0
    assert len(matrices) == 1 and matrices[0].a == pytest.approx(meta["scale"])
    ledger = store.read_artifact(task_id, "units")
    assert ledger["views"][-1]["full"] is True
    assert ledger["views"][-1]["overlay"] is False
    assert ledger["views"][-1]["overview"] is True
    with pytest.raises(ValueError, match="viewed non-overlay source_ref"):
        _check_source_ref(ledger, "P1", meta["source_ref"])
