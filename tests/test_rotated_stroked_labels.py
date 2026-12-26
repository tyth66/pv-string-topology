from pv_topology.extract.pdf import rotated_stroked_labels as rotated


def test_rotated_stroked_labels_are_discovered_without_crop_calibration(monkeypatch):
    paths = []
    seqno = 0
    for y0 in (10, 40):
        for index in range(9):
            x, y = 10 + 1.8 * index, y0 + 0.2 * index
            paths.append({
                "type": "s", "stroke": (0, 0, 0), "width_pt": 0.5,
                "items": [("l", (x, y), (x + 1, y + 1))],
                "bbox_pt": [x, y, x + 1, y + 1], "seqno": seqno,
            })
            seqno += 1

    def fake_ocr(images, **_kwargs):
        return {
            name: ("3#NB01-01" if name.startswith("0_") else "3#NB01-02")
            for name, _ in images
        }, None

    monkeypatch.setattr(rotated, "_ocr_frames", fake_ocr)
    labels = rotated.discover_rotated_stroked_labels(
        paths, [0, 0, 100, 100], {"page": 1}, max_span_pt=12,
    )

    assert [(item["parsed_id"], item["group_id"]) for item in labels] == [
        ("3#NB01-01", "3#NB01"), ("3#NB01-02", "3#NB01"),
    ]
    assert [item["source_ref"]["seqnos"] for item in labels] == [
        list(range(0, 9)), list(range(9, 18)),
    ]
