"""Read fragmented vector string labels with a printed module count."""

import pymupdf
import pytest

from pv_topology.extract.glyph.recognition import COUNTED_LABEL, original_labels
from pv_topology.extract.pdf.strings import associate_labels, region_labels
from pv_topology.extract.pdf.text_outlines import text_outline_paths
from pv_topology.tools.original_text import check_label


def outlined_page(text):
    with pymupdf.open() as doc:
        page = doc.new_page(width=1000)
        x = 12
        for char in text:
            font = "china-s" if char == "块" else "tiro"
            page.insert_text((x, 50), char, fontsize=30, fontname=font)
            x += pymupdf.get_text_length(char, fontname=font, fontsize=30) + 1
        paths = text_outline_paths(page, [list(page.rect)])
        # A filled bar drawn as two touching fragments must form a single separator.
        if "-" in text:
            i = text.index("-")
            bar = paths[i]
            x, y, u, v = bar["bbox_pt"]
            middle = (x + u) / 2
            paths[i:i + 1] = [dict(bar, type="fs", bbox_pt=b, items=[("re", b)])
                              for b in ([x, y, middle, v], [middle, y, u, v])]
        return dict(page=1, paths=[dict(p, seqno=i) for i, p in enumerate(paths)], display_bbox_pt=list(page.rect))


def test_counted_labels_keep_partition_and_separate_adjacent_ink():
    first, second = "14#NB4(2)-01(18块)", "7#NB1-02(18块)"
    page = outlined_page(first + second)
    region = dict(label=dict(style="counted_outlines"), region_id="r")
    labels = region_labels(page, region, page["display_bbox_pt"])
    assert [label["label_text"] for label in labels] == [first, second]
    a, b = original_labels(page)
    assert (a["code"], a["count"]) == ("14#NB4(2)-01", 18)
    assert a["seqnos"] + b["seqnos"] == list(range(len(page["paths"])))
    assert labels[0]["source_ref"]["seqnos"] == a["seqnos"]
    assert region_labels(page, region, b["bbox"]) == labels[1:]
    row = dict(string_id=a["code"], label_text=first, source_ref={}, declared_module_count=18)
    assert check_label(row, [a], []) == "matched"
    for change in [dict(string_id="14#NB4-01"), dict(label_text="14#NB4(2)-01(17块)"),
                   dict(declared_module_count=17), dict(label_text="14#NB4(2)-01")]:
        assert check_label({**row, **change}, [a], []) == "review"


@pytest.mark.parametrize("text", ["8#NB4(110k)", "8#NB4-01(18)", "8#NB4-01(18块)X", "X8#NB4-01(18块)"])
def test_incomplete_or_extra_ink_is_not_a_counted_label(text):
    assert not list(original_labels(outlined_page(text)))


@pytest.mark.parametrize("other_y, expected", [(2, None), (9, None), (13, 0)])
def test_long_label_in_gap_requires_geometric_separation(other_y, expected):
    config = dict(style="counted_outlines", id_pattern=COUNTED_LABEL.pattern,
                  match_distance_pt=12, match_margin_pt=2)
    routes = [dict(source_polyline_pt=[(0, y), (4, y)], source_ref={}, ordered_module_ids=list(range(n)))
              for y, n in [(-2, 18), (other_y, 17)]]
    label = dict(label_text="8#NB4-01(18块)", source_ref=dict(bbox=[3, -1, 63, 1]))
    region = dict(page=1, routes=routes, labels=[label], calibration=dict(label=config))
    issues = []
    by_route = associate_labels(region, {}, issues)
    if expected is None:
        assert not by_route and issues[0]["reason"] == "pdf_label_route_match"
    else:
        assert not issues and by_route[expected][0]["parsed_id"] == "8#NB4-01"


@pytest.mark.parametrize("rival_start, distance, counted, expected", [
    (95, 1, True, "supported"),
    (95, 1, False, "insufficient"),
    (75, 1, True, "insufficient"),
    (95, 0, True, "insufficient"),
])
def test_long_caption_must_cover_one_source_path(rival_start, distance, counted, expected):
    from pv_topology.tools.path_geometry import label_binding

    caption = dict(bbox=[0, 0, 100, 10])
    left, right = frozenset(["a", "b"]), frozenset(["c", "d"])
    nearby = {left: (0, 10, dict(page=1), [[0, 0, 47, 10], [48, 0, 95, 10]]),
              right: (distance, 10, dict(page=1), [[rival_start, 0, 140, 10]])}
    assert label_binding(caption, left, nearby, {}, "A", [], counted=counted) == expected
    if expected == "supported":
        assert label_binding(caption, right, nearby, {}, "B", [], counted=counted) == "conflict"


def test_auto_calibration_ignores_unrelated_native_title(monkeypatch):
    from pv_topology.extract.calibration import candidates
    from pv_topology.extract.sources import pdf_page

    with pymupdf.open() as doc:
        page = doc.new_page()
        for x in (28, 98, 168):
            page.draw_rect([x, 28, x + 65, 58], width=.3)
        page.draw_line((25, 43), (239, 43), width=.75)
        page.insert_text((80, 96), "Roof")
        source = pdf_page(page, True)
    ink = outlined_page("8#NB4-01(3块)")["paths"]
    source["paths"].extend(dict(g, seqno=i) for i, g in enumerate(ink, 10))
    monkeypatch.setattr("pv_topology.extract.sources._load_pdf_page_readonly",
                        lambda *args, **kwargs: source)
    config, = candidates("book.pdf", dict(page=1))
    assert config["label"]["style"] == "counted_outlines"
    label, = region_labels(source, dict(config, region_id="r"), source["display_bbox_pt"])
    assert label["label_text"] == "8#NB4-01(3块)"
