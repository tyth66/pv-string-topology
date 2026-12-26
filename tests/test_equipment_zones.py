from pv_topology.extract.pdf.equipment_zones import equipment_captions, infer_equipment_zone_labels


def _zone(caption_count=1, extra_module=False):
    modules = [
        {"module_id": f"m{index}", "source_ref": {"bbox": [x, y, x + 10, y + 10]}}
        for index, (x, y) in enumerate(((0, 0), (12, 0), (0, 12), (12, 12)), 1)
    ]
    if extra_module:
        modules.append({"module_id": "m5", "source_ref": {"bbox": [24, 0, 34, 10]}})
    captions = [
        {"code": f"{number}#NB01", "printed_code": f"{number}NB01", "rating_kw": 30.0,
         "text": f"{number}NB01(30kW)", "bbox": [0, 25 + 8 * index, 20, 30 + 8 * index]}
        for index, number in enumerate(range(2, 2 + caption_count))
    ]
    labels = [
        {"parsed_id": "3#NB01-01", "group_id": "3#NB01"},
        {"parsed_id": "3#NB01-02", "group_id": "3#NB01"},
    ]
    region = {
        "equipment_captions": captions,
        "modules": modules,
        "routes": [
            {"ordered_module_ids": ["m1", "m2"]},
            {"ordered_module_ids": ["m3", "m4"]},
        ],
    }
    return region, {0: [labels[0]], 1: [labels[1]]}, labels


def test_equipment_caption_normalizes_printed_hash_gap():
    captions = equipment_captions([
        {"text": "5NB01(12kW)", "bbox_pt": [10, 20, 50, 30]},
        {"text": "4#NB01(20kW)", "bbox_pt": [10, 40, 50, 50]},
    ], [0, 0, 100, 100])

    assert [(item["code"], item["printed_code"], item["rating_kw"]) for item in captions] == [
        ("5#NB01", "5NB01", 12.0), ("4#NB01", "4#NB01", 20.0),
    ]


def test_single_caption_with_complete_contiguous_zone_infers_group_and_keeps_printed_id():
    region, matched, labels = _zone()

    inferred = infer_equipment_zone_labels(region, matched)

    assert inferred == [
        (0, "3#NB01-01", "2#NB01-01"),
        (1, "3#NB01-02", "2#NB01-02"),
    ]
    assert [(label["parsed_id"], label["original_parsed_id"], label["group_id"],
             label["original_group_id"], label["status"]) for label in labels] == [
        ("2#NB01-01", "3#NB01-01", "2#NB01", "3#NB01", "inferred"),
        ("2#NB01-02", "3#NB01-02", "2#NB01", "3#NB01", "inferred"),
    ]
    assert all(label["equipment_zone"]["printed_group_id"] == "3#NB01" for label in labels)


def test_multiple_captions_on_one_zone_do_not_infer():
    region, matched, labels = _zone(caption_count=2)

    assert infer_equipment_zone_labels(region, matched) == []
    assert [label["parsed_id"] for label in labels] == ["3#NB01-01", "3#NB01-02"]


def test_incomplete_module_partition_does_not_infer():
    region, matched, labels = _zone(extra_module=True)

    assert infer_equipment_zone_labels(region, matched) == []
    assert [label["parsed_id"] for label in labels] == ["3#NB01-01", "3#NB01-02"]
