import pymupdf

from pv_topology.engineering import wiring
from pv_topology.extract.sources import pdf_page


def _partition(page):
    return wiring._partition_contours(pdf_page(page, True))


def _by_role(contours, role):
    return [contour for contour in contours if contour.role == role]


def test_partition_contours_marks_repeated_shapes_and_wire_passage():
    with pymupdf.open() as document:
        page = document.new_page(width=200, height=120)
        for x in (40, 90):
            page.draw_rect((x, 50, x + 30, 70), color=(0.4, 0.4, 0.4), width=0.4)
        page.draw_line((20, 60), (150, 60), color=(0, 0.5, 0), width=0.8)

        panels, contours, wires = _partition(page)

    assert [panel.rect for panel in panels] == [(40.0, 50.0, 70.0, 70.0), (90.0, 50.0, 120.0, 70.0)]
    assert len(wires) == 1
    components = _by_role(contours, "component")
    assert len(components) == 2
    assert all("repeated_shape" in contour.evidence for contour in components)
    assert all("wire_passage" in contour.evidence for contour in components)


def test_partition_checks_later_passages_after_a_batch_of_boundary_touches(monkeypatch):
    with pymupdf.open() as document:
        page = document.new_page(width=200, height=120)
        for x in (40, 90):
            page.draw_rect((x, 50, x + 30, 70), width=0.4)
        touches = wiring._Wire([(20, 50), (150, 50)], [3], ())
        crossing = wiring._Wire([(85, 60), (150, 60)], [4], ())
        monkeypatch.setattr(wiring, "_wire_components", lambda _: [touches] * 4096 + [crossing])
        _, contours, _ = _partition(page)

    assert ["wire_passage" in contour.evidence for contour in contours] == [False, True]


def test_partition_contours_marks_container_frame_and_keeps_children():
    with pymupdf.open() as document:
        page = document.new_page(width=240, height=160)
        page.draw_rect((20, 20, 220, 140), color=(0.4, 0.4, 0.4), width=0.4)
        for x in (50, 110):
            for y in (50, 95):
                page.draw_rect((x, y, x + 40, y + 25), color=(0.4, 0.4, 0.4), width=0.4)
        page.draw_polyline([(30, 62), (175, 62), (175, 107), (30, 107)], color=(0, 0.5, 0), width=0.8)

        panels, contours, _ = _partition(page)

    assert len(panels) == 4
    container, = _by_role(contours, "container_frame")
    assert container.reason == "contains_component_grid"
    assert "contains_component_grid" in container.evidence
    assert len(container.support_seqnos) == 4
    assert len(_by_role(contours, "component")) == 4


def test_partition_contours_marks_equipment_frame_from_local_grid():
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=300)
        page.draw_rect((20, 20, 380, 280), color=(0.4, 0.4, 0.4), width=0.4)
        for y in (80, 160):
            for x in (80, 140, 200, 260):
                page.draw_rect((x, y, x + 20, y + 20), color=(0.4, 0.4, 0.4), width=0.4)
        page.draw_polyline([(40, 90), (300, 90), (300, 170), (40, 170)], color=(0, 0.5, 0), width=0.8)

        panels, contours, _ = _partition(page)

    assert len(panels) == 8
    frame, = _by_role(contours, "equipment_frame")
    assert frame.reason == "local_scale_and_grid"
    assert "local_scale_and_grid" in frame.evidence
    assert len(frame.support_seqnos) == 8
    assert len(_by_role(contours, "component")) == 8


def test_partition_contours_shape_group_tolerance_is_preserved():
    with pymupdf.open() as document:
        page = document.new_page(width=260, height=120)
        for x, width, height in ((30, 50, 30), (100, 52, 31), (180, 60, 40)):
            page.draw_rect((x, 40, x + width, 40 + height), color=(0.4, 0.4, 0.4), width=0.4)
        page.draw_line((10, 55), (250, 55), color=(0, 0.5, 0), width=0.8)

        panels, contours, _ = _partition(page)

    assert len(panels) == 3
    components = _by_role(contours, "component")
    assert len(components) == 3
    assert ["repeated_shape" in contour.evidence for contour in components] == [True, True, False]
