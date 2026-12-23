from __future__ import annotations

import inspect

import cv2
import numpy as np
import pytest

from pv_topology.extract.access import raster_table as rt
from pv_topology.extract.access.pdf_tables import access_rows
from pv_topology.extract.semantics import resolve_profile


def _draw_grid() -> np.ndarray:
    gray: np.ndarray = np.full((320, 860), 255, dtype=np.uint8)
    xs = [40, 140, 240, 340, 460, 600, 720, 820]
    y0, y1, y2, y3, y4 = 40, 100, 160, 220, 280
    for x in xs:
        cv2.line(gray, (x, y0), (x, y4), 0, 1)
    for y in (y0, y4):
        cv2.line(gray, (xs[0], y), (xs[-1], y), 0, 1)
    for left, right in ((40, 140), (460, 820)):
        cv2.line(gray, (left, y1), (right, y1), 0, 1)
        cv2.line(gray, (left, y3), (right, y3), 0, 1)
    for left, right in ((40, 140), (340, 820)):
        cv2.line(gray, (left, y2), (right, y2), 0, 1)

    # Give every readable cell enough ink for _prepare_cell to retain it. The
    # OCR result is injected below so this fixture does not depend on a font.
    cells = [
        (0, (40, y0, 140, y1)), (0, (40, y1, 140, y2)),
        (0, (40, y2, 140, y3)), (0, (40, y3, 140, y4)),
        (1, (140, y0, 240, y4)), (2, (240, y0, 340, y4)),
        (3, (340, y0, 460, y2)), (3, (340, y2, 460, y4)),
        (4, (460, y0, 600, y1)), (4, (460, y1, 600, y2)),
        (4, (460, y2, 600, y3)), (4, (460, y3, 600, y4)),
        (5, (600, y1, 720, y2)), (5, (600, y2, 720, y3)),
        (6, (720, y1, 820, y2)), (6, (720, y2, 820, y3)),
    ]
    for _, (left, top, right, bottom) in cells:
        cx, cy = (left + right) // 2, (top + bottom) // 2
        cv2.rectangle(gray, (cx - 10, cy - 8), (cx + 10, cy + 8), 0, -1)
    return gray


def test_normalizers_reject_ambiguous_values_and_keep_named_codes() -> None:
    assert rt._normalize_mppt("MPPT 4") == "MPPT4"
    assert rt._normalize_mppt("MPPI") == "MPPT1"
    assert rt._normalize_mppt("4") is None
    assert rt._normalize_mppt("N01") is None

    assert rt._normalize_group("N01") == "N01"
    assert rt._normalize_group("N11") == "N11"
    assert rt._normalize_group("N1O") == "N10"
    assert rt._normalize_group("NL") is None
    assert rt._normalize_group("11") is None

    assert rt._normalize_terminal("PVO01", pv_style=True) == "PV01"
    assert rt._normalize_terminal("PV0L", pv_style=True) == "PV01"
    assert rt._normalize_terminal("PV0", pv_style=True) is None
    assert rt._normalize_terminal("01", pv_style=False) == "1"


def test_string_normalization_requires_group_match_and_unambiguous_suffix() -> None:
    assert rt._normalize_string("N09 ZC05", "N09") == "N09 ZC05"
    assert rt._normalize_string("N09ZC01", "N09") == "N09 ZC01"
    assert rt._normalize_string("N214 ZC0L", "N214") is None
    assert rt._normalize_string("N204 ZC01L", "N204") is None
    assert rt._normalize_string("N218 ZC01", "N219") is None


def test_column_score_does_not_treat_plain_integers_as_mppt() -> None:
    integers = ["1", "2", "3", "4"]
    assert rt._column_score(integers, "mppt", 4)[1] == 0

    mppts = ["MPPT1", "MPPT 2", "MPPI"]
    assert rt._column_score(mppts, "mppt", 3) == (1.0, 3)


def test_ocr_frames_empty_and_keyword_signature_contract() -> None:
    assert rt._ocr_frames([], language="eng") == ({}, None)
    signature = inspect.signature(rt._ocr_frames)
    assert list(signature.parameters) == ["frames", "language", "whitelist", "psm", "timeout"]
    assert signature.parameters["psm"].default == "7"
    signature.bind([], language="eng", psm="7", whitelist="MPV0123456789T")


def test_reference_bbox_maps_raster_pixels_to_pdf_display_coordinates() -> None:
    mapping = rt._ImageMapping(
        page=3,
        width=100,
        height=200,
        bbox=(10.0, 20.0, 110.0, 220.0),
        rotation=(0.0, 1.0, -1.0, 0.0, 50.0, 5.0),
        xref=9,
    )
    assert rt._reference(mapping, (0, 0, 100, 200)) == {
        "page": 3,
        "coordinate_frame": "pdf_display_pt",
        "bbox": [-170.0, 15.0, 30.0, 115.0],
        "raster_xref": 9,
        "raster_bbox_px": [0, 0, 100, 200],
    }


@pytest.mark.parametrize("conflicting_prefix", [False, True])
def test_read_table_region_recovers_merged_cells_order_and_unused_terminals(monkeypatch, conflicting_prefix) -> None:
    gray = _draw_grid()
    _, horizontal, vertical = rt._line_masks(gray)
    bands = rt._table_bands(horizontal, vertical)
    assert len(bands) == 1
    region = bands[0]
    expected = {
        (0, 0): "1", (0, 1): "2", (0, 2): "3", (0, 3): "4",
        (1, 0): "G1",
        (2, 0): "10",
        (3, 0): "MPPT1", (3, 1): "MPPT2",
        (4, 0): "PV01", (4, 1): "PV02", (4, 2): "PV03", (4, 3): "PV04",
        (5, 1): "G2 ZC01" if conflicting_prefix else "G1 ZC01", (5, 2): "G1 ZC02",
        (6, 1): "16", (6, 2): "18",
    }

    original_sizes = {}

    def fake_ocr(frames, *, language, whitelist=None, psm="7", timeout=45):
        assert language == "eng" or language == "chi_sim+eng"
        result = {}
        for key, image in frames:
            if isinstance(key, tuple):
                result[key] = expected.get(key, "")
                if key == (5, 2) and image.shape == original_sizes.setdefault(key, image.shape):
                    result[key] = "G1 ZC0L"
                if key == (4, 2) and psm == "8":
                    result[key] = "PV01"
                if key == (0, 2) and conflicting_prefix:
                    result[key] = "9"
            else:
                result[key] = ""
        return result, None

    monkeypatch.setattr(rt, "_ocr_frames", fake_ocr)
    mapping = rt._ImageMapping(
        page=1,
        width=gray.shape[1],
        height=gray.shape[0],
        bbox=(0.0, 0.0, float(gray.shape[1]), float(gray.shape[0])),
        rotation=(1.0, 0.0, 0.0, 1.0, 0.0, 0.0),
        xref=7,
    )
    table = rt._read_table_region(gray, horizontal, vertical, region, mapping, resolve_profile(None))
    assert table is not None
    if conflicting_prefix:
        assert [r["string_id"] for r in table["rows"]] == ["G1 ZC02"]
        assert table["terminal_inventory"][1]["usage_status"] == "unknown"
        assert table["unresolved"][0]["observed_text"] == "G2 ZC01"
        assert all("seq" not in item for item in table["rows"] + table["terminal_inventory"])
        return
    assert table["unresolved"] == []
    assert [(row["seq"], row["terminal"], row["string_id"], row["count"])
            for row in table["rows"]] == [
        (2, "PV02", "G1 ZC01", 16),
        (3, "PV03", "G1 ZC02", 18),
    ]
    assert [entry["terminal"] for entry in table["terminal_inventory"]] == [
        "PV01", "PV02", "PV03", "PV04"]
    assert [entry["usage_status"] for entry in table["terminal_inventory"]] == [
        "unused", "used", "used", "unused"]
    assert [entry["mppt"] for entry in table["mppt_inventory"]] == ["MPPT1", "MPPT2"]
    assert all(row["inverter_capacity_kw"] == 10.0 for row in table["rows"])

    entries = access_rows(table, source_id="main", region_id="R1")
    assert [(entry["seq"], entry["group_id"], entry["mppt"], entry["terminal"])
            for entry in entries] == [
        (2, "G1", "MPPT1", "PV02"),
        (3, "G1", "MPPT2", "PV03"),
    ]
    assert all(entry["source_ref"]["coordinate_frame"] == "pdf_display_pt" for entry in entries)


def test_raster_access_returns_none_for_page_without_tables(tmp_path) -> None:
    pymupdf = pytest.importorskip("pymupdf")
    path = tmp_path / "blank.pdf"
    document = pymupdf.open()
    document.new_page(width=200, height=200)
    document.save(path)
    document.close()

    assert rt.raster_access(path, 1) is None
    with pytest.raises(ValueError, match="1..1"):
        rt.raster_access(path, 2)
