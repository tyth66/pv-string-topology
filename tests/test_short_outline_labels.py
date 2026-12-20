"""Exercise the filled vector paths without native text or station-specific glyph maps."""

from types import SimpleNamespace

import pymupdf
import pytest

from pv_topology.extract.glyph.recognition import atlas_readings, original_labels
from pv_topology.extract.glyph.runs import glyph_text
from pv_topology.extract.pdf.strings import region_labels
from pv_topology.extract.pdf.text_outlines import text_outline_paths
from pv_topology.tools.cross_page import check_cross_page
from pv_topology.tools.original_text import check_label


def outlined_page(text):
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((12, 50), text, fontsize=30, fontname="tiro")
        paths = text_outline_paths(page, [list(page.rect)])
        return dict(page=1, paths=[dict(p, seqno=i) for i, p in enumerate(paths)], display_bbox_pt=list(page.rect))


def forward(page):
    config = dict(style="dash", dash_width_pt=[5, 12], dash_max_height_pt=3, glyph_height_pt=[16, 23],
                  reach_pt=65, baseline_tolerance_pt=8)
    atlas = []
    labels = region_labels(page, dict(label=config, region_id="r"), page["display_bbox_pt"], atlas, .25)
    readings = atlas_readings([dict(calibration=dict(label=config), labels=labels)], atlas)
    return [glyph_text(label["glyphs"], readings) for label in labels]


@pytest.mark.parametrize("text", ["N02-13", "K07-4"])
def test_short_outline_forward_and_original(text):
    page = outlined_page(text)
    assert forward(page) == [text]
    observed, = original_labels(page)
    assert observed["code"] == text and observed["count"] is None
    assert observed["seqnos"] == list(range(len(text)))
    assert check_label(dict(string_id=text, label_text=text), [observed], []) == "matched"


@pytest.mark.parametrize("text", ["AN02-13", "N02-133", "N02-13-4", "102-13"])
def test_never_truncate_or_force_a_numeric_prefix(text):
    page = outlined_page(text)
    assert all("?" in token for token in forward(page))
    assert not list(original_labels(page))


def test_reverse_check_compares_ink_to_both_code_and_transcription():
    observed = dict(code="N03-9", text="N03-9", count=None, bbox=[1, 2, 3, 4])
    row = dict(string_id="N03-9@P1-42", original_code="N03-9", label_text="N03-9", source_ref={})
    assert check_label(row, [observed], []) == "matched"
    for field in ("label_text", "original_code"):
        issues = []
        assert check_label({**row, field: "N04-9"}, [observed], issues) == "review"
        assert issues[0]["source_ref"]["bbox"] == observed["bbox"]


def test_short_outline_is_counted_without_claiming_access():
    plan = SimpleNamespace(ledger=dict(units=[dict(unit_id="P1", source_ref={})], decisions={}), pending=set())
    data = dict(labels=list(original_labels(outlined_page("N02-13"))))
    issues = []
    stats = check_cross_page(plan, {"P1": data}, dict(strings=[], connection_observations=[]), issues)
    assert stats["outline_labels"] == 1
    assert not issues and stats["cross_page"]["codes"] == 0
