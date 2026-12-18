"""Independent drawing observations must be able to refute the selected candidate."""

import pymupdf
import pytest

from pv_topology import tools
from pv_topology.tools.reverse import reverse_check
from test_minimal_pipeline import manual_manifest, wiring_config


def booklet(root, pages):
    with pymupdf.open() as doc:
        for code, count in pages:
            page = doc.new_page(width=200, height=100)
            for x in range(32, 32 + 28 * count, 28):
                page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
            page.draw_line((25, 45), (32 + 28 * count, 45), color=(0, .5, 0), width=.65)
            page.insert_text((34, 40), f"{code}({count})", fontsize=8)
        doc.save(root / "book.pdf")
    store = tools.TaskStore(root)
    task = tools.discover(store, "book.pdf")["task_id"]
    views = [tools.view_unit(store, task, f"P{i + 1}")[1]["source_ref"] for i in range(len(pages))]
    decisions = {"P1": dict(decision="extract", roles=["wiring"], reason="Array")}
    if len(pages) > 1:
        decisions["P2"] = dict(decision="reference", roles=[], duplicate_of="P1", reason="Repeated view")
    tools.classify_units(store, task, decisions)
    return store, task, views


def test_manual_manifest_is_checked_against_the_original(tmp_path):
    store, task, _ = booklet(tmp_path, [("Q1-01", 2)])
    result = tools.extract(store, task, {"mode": "manual_pdf", "manifest": manual_manifest()})
    assert result["reverse_check"]["unsupported_edges"] == 1
    assert result["reverse_check"]["unmatched_modules"] == 2
    assert any(i["type"] == "unexplained_wiring" for i in store.read_artifact(task, "issues")["issues"])


@pytest.mark.parametrize("code,count,duplicate", [("Q1-01", 3, True), ("Q1-02", 3, False), ("Q1-01", 4, False)])
def test_duplicate_requires_matching_original_paths_and_labels(tmp_path, code, count, duplicate):
    store, task, _ = booklet(tmp_path, [("Q1-01", 3), (code, count)])
    tools.extract(store, task, wiring_config())
    issues = store.read_artifact(task, "issues")["issues"]
    conflicts = [i for i in issues if i["type"] == "duplicate_wiring_mismatch"]
    assert bool(conflicts) == (not duplicate)
    if conflicts:
        assert not conflicts[0]["can_defer"] and conflicts[0]["unit_id"] == "P2"


def test_shortened_candidate_cannot_jump_over_original_module(tmp_path):
    store, task, _ = booklet(tmp_path, [("Q1-01", 4)])
    tools.extract(store, task, wiring_config())
    plan = tools.prepare_plan(store, task)
    work = store.read_artifact(task, "topology")
    row, = work["strings"]
    a, b, c, d = row["ordered_module_ids"]
    row.update(member_ids=[a, c, d], ordered_module_ids=[a, c, d], edges=[[a, c], [c, d]])
    problems, report = reverse_check(plan, work)
    assert report["conflict"] == 1
    issue = next(i for i in problems if i["type"] == "original_order_conflict")
    assert issue["unsupported_edges"] == [sorted([a, c])]
    assert {frozenset(e) for e in issue["unexplained_edges"]} == {frozenset((a, b)), frozenset((b, c))}


def test_label_and_count_checked_at_original_coordinates(tmp_path):
    store, task, _ = booklet(tmp_path, [("Q1-01", 3)])
    result = tools.extract(store, task, wiring_config())
    assert result["reverse_check"]["labels_matched"] == 1
    work = store.read_artifact(task, "topology")
    work["strings"][0].update(label_text="Q1-02(4)", declared_module_count=4)
    problems, report = reverse_check(tools.prepare_plan(store, task), work)
    assert report["labels_review"] == 1 and not report["labels_matched"]
    issue = next(i for i in problems if i["type"] == "original_label_review")
    assert (issue["observed_label"], issue["observed_count"]) == ("Q1-01", 3)


def test_reviewed_gap_preserves_only_supported_segments(tmp_path, monkeypatch):
    from pv_topology.tools import reverse
    from pv_topology.contracts.integrity import validate_references
    from pv_agent.delivery import inspect_delivery
    from test_structural_issue_gates import PROVENANCE

    store, task, views = booklet(tmp_path, [("Q1-01", 4)])
    # Simulate independent measurement recovering two pieces, with no connecting stroke.
    observe = reverse._observe

    def fragments(path, units):
        data = observe(path, units)
        route, = data["P1"]["paths"]
        data["P1"]["paths"] = [dict(route, outlines=route["outlines"][i:i + 2]) for i in (0, 2)]
        return data

    monkeypatch.setattr(reverse, "_observe", fragments)
    result = tools.extract(store, task, wiring_config())
    assert result["reverse_check"]["unsupported_edges"] == 1
    issues = store.read_artifact(task, "issues")["issues"]
    reviews = [dict(type="unresolved", issue_id=i["issue_id"], checked_refs=views,
                    reason="Original reviewed. Middle bridge and device allocation remain unclear.") for i in issues]
    result = tools.extract(store, task, {"corrections": reviews})
    assert result["status"] == "completed_with_unresolved"
    assert result["topology_summary"]["series_edge_count"] == 2
    review = inspect_delivery(store, task, 1, "Preserve the two confirmed sections", PROVENANCE)
    assert not review.problems
    snapshot = review.delivery.snapshot
    series, = snapshot.topology["relations"]["series"]
    assert series["ordered_module_uids"] is None and series["order"]["status"] == "unresolved"
    assert [len(s) for s in series["confirmed_segments"]] == [2, 2]
    assert len(series["unresolved_edges"]) == 1
    assert all(edge["evidence_uids"] for edge in series["edge_observations"])
    assert snapshot.report["reverse_check"]["checked_edges"] == 3
    observations = series["edge_observations"]
    original = observations[0]["evidence_uids"]
    observations[0]["evidence_uids"] = []
    snapshot.report["reverse_check"]["unsupported_edges"] += 1
    with pytest.raises(ValueError, match="Reverse check"):
        validate_references(snapshot.bodies())
    observations[0]["evidence_uids"] = original
    snapshot.report["reverse_check"]["unsupported_edges"] -= 1
    series.pop("edge_observations")
    with pytest.raises(ValueError, match="Reverse check"):
        validate_references(snapshot.bodies())


def test_native_access_scope_and_cell_conflicts(tmp_path):
    from test_minimal_pipeline import access_table_pdf, access_config, wiring_pdf

    wiring_pdf(tmp_path / "book.pdf")
    access_table_pdf(tmp_path / "table.pdf", group="Q1")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "book.pdf", {"ref1": "table.pdf"})["task_id"]
    for unit in ("P1", "ref1-P1"):
        tools.view_unit(store, task, unit)
    tools.classify_units(store, task, {
        "P1": dict(decision="extract", roles=["wiring"], reason="Wiring"),
        "ref1-P1": dict(decision="ignore", roles=[], reason="Looks like a cover"),
    })
    result = tools.extract(store, task, wiring_config())
    assert result["reverse_check"]["unexplained_access_cells"] == 1
    omission, = [i for i in store.read_artifact(task, "issues")["issues"] if i["type"] == "unexplained_access"]
    assert omission["unit_id"] == "ref1-P1" and omission["observed_codes"] == ["11"]
    from pv_topology.workflow.issues import issue_groups_summary
    group, = [g for g in issue_groups_summary(store.read_artifact(task, "issues"))["groups"]
              if g["type"] == "unexplained_access"]
    assert group["units"] == {"ref1-P1": 1}
    assert group["locators"][0]["items"][0]["bbox"] == omission["source_ref"]["bbox"]
    tools.classify_units(store, task, {
        "ref1-P1": dict(decision="extract", roles=["access"], reason="Table",
                        access=access_config(inverter_id_pattern="Q1")),
    })
    result = tools.extract(store, task, wiring_config())
    assert result["reverse_check"]["unexplained_access_cells"] == 0
    work = store.read_artifact(task, "topology")
    work["connection_observations"][0].update(mppt="MPPT4", mppt_status="confirmed",
        mppt_source_ref=store.read_artifact(task, "manifest")["access_rows"][0]["mppt_source_ref"])
    issues, report = reverse_check(tools.prepare_plan(store, task), work,
                                   access_rows=store.read_artifact(task, "manifest")["access_rows"])
    issue, = [i for i in issues if i["type"] == "original_access_conflict"]
    assert issue["observed_value"] == "MPPT7" and issue["field"] == "mppt"
    assert report["access_conflicts"] == 1 and report["access_labels_matched"] == 1
    rows = store.read_artifact(task, "manifest")["access_rows"]
    rows[0]["string_id"] = "Q1-12"
    issues, report = reverse_check(tools.prepare_plan(store, task), work, access_rows=rows)
    assert report["access_conflicts"] == 2
    assert any(i.get("field") == "string_id" and i["observed_value"] == "11" for i in issues)


def test_displaced_geometry_cannot_borrow_old_source_boxes(tmp_path):
    store, task, _ = booklet(tmp_path, [("Q1-01", 3)])
    tools.extract(store, task, wiring_config())
    work = store.read_artifact(task, "topology")
    mid = work["strings"][0]["ordered_module_ids"][1]
    module = work["modules"][mid]
    module["polygon"] = [[x, y + 20] for x, y in module["polygon"]]
    issues, report = reverse_check(tools.prepare_plan(store, task), work)
    assert report["unsupported_edges"] == 2
    assert any(i["type"] == "original_geometry_conflict" and i["module_id"] == mid for i in issues)


def test_overlapping_corner_cannot_close_unexplained_path(tmp_path):
    from pv_topology.tools.evidence import _validate_evidence

    store, task, views = booklet(tmp_path, [("Q1-01", 3)])
    _, crop = tools.view_unit(store, task, "P1", bbox=[10, 10, 35, 45])
    ledger = store.read_artifact(task, "units")
    issue = dict(type="unexplained_wiring", source_ref={**views[0], "bbox": [32, 40, 108, 50]})
    change = dict(type="unresolved", checked_refs=[crop["source_ref"]])
    with pytest.raises(ValueError, match="cover"):
        _validate_evidence(ledger, change, issue)
    _validate_evidence(ledger, {**change, "checked_refs": views}, issue)
