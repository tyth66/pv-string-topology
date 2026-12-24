import pymupdf
import pytest

from pv_topology.extract.observations import observed_wiring


@pytest.fixture
def split_page(tmp_path):
    path = tmp_path / "split.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=150, height=110)
        # The two panels share both drawing sequences, including the middle edge.
        for lines in [[((20, y), (60, y)) for y in (20, 50, 80)],
                      [((x, y), (x, y+30)) for x in (20, 60) for y in (20, 50)]]:
            shape = page.new_shape()
            for start, end in lines:
                shape.draw_line(start, end)
            shape.finish(closePath=False)
            shape.commit()
        for low, high in [(10, 50), (50, 90), (51, 95)]:
            for points in [[(39, low), (41, low), (39, high)], [(41, low), (39, high), (41, high)]]:
                shape = page.new_shape()
                shape.draw_polyline([*points, points[0]])
                shape.finish(width=0, fill=(1, 0, 0), closePath=False)
                shape.commit()
        page.insert_text((75, 55), "S01(2)")
        doc.save(path)
    panels = [dict(seqnos=[0, 1], bbox=[20, y, 60, y+30]) for y in (20, 50)]
    row = dict(string_id="S01", label=0, modules=panels, path=[2, 3, 4, 5])
    return path, row


def observe(path, *rows):
    region = dict(mode="pdf", page=1, region_id="R", bounds=None)
    observation = dict(source_ref=dict(bbox=[0, 0, 150, 110]), basis="original paths", strings=list(rows))
    return observed_wiring(path, region, observation)["manifest"]


def test_shared_sequences_and_two_filled_strips_recover_distinct_panels(split_page):
    source, row = split_page
    manifest = observe(source, row)
    modules = manifest["inventory"]["modules"]
    route, = manifest["routes"]
    assert [m["source_ref"] for m in modules] == row["modules"]
    assert len(set(route["ordered_module_ids"])) == 2
    assert route["ordered_module_ids"] == [m["module_id"] for m in modules]
    assert route["source_ref"]["seqnos"] == row["path"]
    assert sorted(route["source_polyline_pt"]) == [[40, 10], [40, 50], [40, 90]]


@pytest.mark.parametrize("fault", ["wrong_bbox", "missing_edge", "reused", "unknown", "idle_gap",
                                  "wrong_type", "half", "mixed", "duplicate_segment"])
def test_partial_or_fabricated_geometry_is_rejected(split_page, fault):
    source, row = split_page
    first, second = row["modules"]
    if fault == "wrong_bbox":
        first["bbox"][0] += 1
    elif fault == "missing_edge":
        first["seqnos"].pop()
    elif fault == "reused":
        second.update(first)
    elif fault == "unknown":
        first["seqnos"].append(99)
    elif fault == "wrong_type":
        first["seqnos"][0] = False
    elif fault == "idle_gap":
        row["path"] = [2, 3, 6, 7]
    elif fault == "half":
        row["path"].pop()
    elif fault == "mixed":
        row["path"] = [2, 4, 3, 5]
    else:
        row["path"].extend([2, 3])
    with pytest.raises(ValueError):
        observe(source, row)


def test_unlabeled_detail_has_no_invented_drawing_identity(split_page):
    source, row = split_page
    row.update(label=None, string_id=None)
    manifest = observe(source, row)
    issue, = manifest["unresolved"]
    assert issue["reason"] == "missing_label" and issue["candidate_labels"] == []
    label, = manifest["labels"]
    assert not label.get("label_text") and label["string_id"] == manifest["routes"][0]["string_id"]
    with pytest.raises(ValueError):
        observe(source, dict(row, string_id="S03"))


def test_agent_can_find_and_submit_exact_split_locators(split_page):
    from pv_topology import tools

    source, row = split_page
    store = tools.TaskStore(source.parent)
    task = tools.discover(store, source.name)["task_id"]
    rectangles = tools.query_primitives(store, task, "P1", "rectangles")["records"]
    assert rectangles == row["modules"]
    cables = tools.query_primitives(store, task, "P1", "filled_cables")["records"]
    assert any(c["seqnos"] == row["path"] for c in cables)
    _, view = tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": dict(decision="extract", roles=["wiring"], reason="panels")})
    obs = dict(source_ref=view["source_ref"], basis="continuous ink", strings=[row])
    trial = tools.trial_regions(store, task, ["P1-R1"], {"wiring_observations": {"P1-R1": obs}})
    assert not trial["problems"]
    assert len(trial["region_results"]["P1-R1"]["route_ids"]) == 1


@pytest.mark.parametrize("fault", ["color", "layer", "split_pair", "branch"])
def test_ambiguous_or_different_ink_cannot_extend_a_filled_cable(split_page, fault):
    from pv_topology.extract.pdf.linework import filled_cables
    from pv_topology.extract.sources import load_pdf_page

    source, row = split_page
    paths = load_pdf_page(source, 1)["paths"][2:6]
    if fault == "branch":
        for part in paths[:2]:
            items = [["l", *[[y - 10, x + 10] for x, y in ends]] for _, *ends in part["items"]]
            paths.append(dict(part, seqno=part["seqno"] + 4, items=items))
    elif fault == "color":
        for part in paths[2:]:
            part["fill"] = (0, 0, 1)
    else:
        for part in paths[2 if fault == "layer" else 3:]:
            part["layer"] = "different"
    cables = list(filled_cables(paths))
    assert all(set(c["seqnos"]) != set(row["path"]) for c in cables)
    if fault == "branch":
        assert not cables


def test_completed_cable_cannot_be_truncated_or_reused(split_page):
    source, row = split_page
    with pytest.raises(ValueError, match="complete viewed filled cable"):
        observe(source, dict(row, path=row["path"][:2], modules=row["modules"][:1]))
    with pytest.raises(ValueError, match="reused cable"):
        observe(source, row, dict(row, label=None, string_id=None))


def test_single_view_must_cover_whole_ink_and_both_outlines(split_page):
    source, row = split_page
    region = dict(mode="pdf", page=1, region_id="R", bounds=[0, 12, 150, 110])
    obs = dict(source_ref=dict(bbox=[0, 0, 150, 110]), basis="partial path", strings=[row])
    with pytest.raises(ValueError, match="complete viewed filled cable"):
        observed_wiring(source, region, obs)


def test_wiring_observation_preserves_unresolved_label_without_overview(split_page):
    from pv_topology.extract.region_extraction import locate_objects
    from pv_topology.topology.merge import merge_manifests

    source, row = split_page
    manifest = observe(source, dict(row, string_id=None, label=None))
    locate_objects(manifest, dict(mode="pdf", page=1, region_id="R", unit_id="P1", bounds=None))
    merged, _ = merge_manifests([manifest])
    route, = merged["routes"]
    issue, = merged["unresolved"]
    assert issue["reason"] == "missing_label"
    assert issue["route_id"] == route["route_id"]
    assert issue["source_ref"]["seqnos"] == row["path"]


def test_replayed_plan_keeps_printed_mppt_and_conflicting_count(split_page, monkeypatch):
    from pv_topology.extract.glyph import recognition

    source, row = split_page
    glyph = dict(code="S01", text="S01-MPPT2-03", mppt="MPPT2", count=3,
                 bbox=[75, 44, 130, 56], seqnos=[8, 9])
    monkeypatch.setattr(recognition, "original_labels", lambda _: iter([glyph]))
    manifest = observe(source, dict(row, label={"seqnos": glyph["seqnos"]}))
    label, = manifest["labels"]
    assert label["expected_count"] is None
    assert label["count_claims"] == [dict(count=3, source_ref=label["source_ref"], label_text=glyph["text"])]
    assignment = label["electrical_assignment"]
    assert assignment["mppt"] == "MPPT2" and assignment["terminal"] is None
    assert assignment["claims"] == [dict(mppt="MPPT2", source_ref=label["source_ref"], label_text=glyph["text"])]
    issue, = manifest["unresolved"]
    assert (issue["reason"], issue["declared_count"], issue["traced_count"]) == ("pdf_plan_count", 3, 2)
    assert issue["route_source_ref"]["seqnos"] == row["path"]
    from pv_topology.extract.region_extraction import locate_objects

    locate_objects(manifest, dict(mode="pdf", page=1, region_id="R", unit_id="P1", bounds=None))
    assert issue["route_source_ref"] == manifest["routes"][0]["source_ref"]
    assert label["count_claims"][0]["source_ref"] == assignment["claims"][0]["source_ref"] == label["source_ref"]
    assert label["source_ref"]["unit_id"] == "P1"
