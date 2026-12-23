"""A printed code must identify the same physical path as the proposed member set."""

import pytest

from pv_topology import tools
from pv_topology.tools.reverse import reverse_check
from pv_topology.workspace.artifacts import ArtifactCache
from test_auto_repair import two_string_pdf, view_and_classify
from test_minimal_pipeline import wiring_config


@pytest.fixture
def pair(tmp_path):
    two_string_pdf(tmp_path / "pair.pdf")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "pair.pdf")["task_id"]
    view_and_classify(store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
    config = wiring_config()
    config["parameters"]["view"]["label"]["id_pattern"] = r"(Q\d-\d+)\((\d+)\)"
    return store, task, config


def test_whole_string_exchange_preserves_members_but_blocks_label_binding(pair):
    store, task, config = pair
    result = tools.extract(store, task, config)
    assert result["reverse_check"]["label_bindings_supported"] == 2
    plan = tools.prepare_plan(store, task)
    work = store.read_artifact(task, "topology")
    left, right = work["strings"]
    left["member_ids"], right["member_ids"] = right["member_ids"], left["member_ids"]
    for row in (left, right):
        row.update(edges=[], ordered_module_ids=[])
        for mid in row["member_ids"]:
            work["modules"][mid].update(string_id=row["string_id"], group_id=row["group_id"])
    verified, outcomes = set(), {}
    issues, report = reverse_check(plan, work, ArtifactCache(store.task_directory(task)),
                                   outcomes=outcomes, verified_labels=verified)
    assert report["labels_matched"] == report["membership_supported"] == 2
    assert report["label_bindings_conflict"] == 2
    assert not verified
    assert {o["label_binding_status"] for o in outcomes.values()} == {"conflict"}
    assert {i["string_id"] for i in issues if i["type"] == "original_label_binding_conflict"} == {"Q1-01", "Q2-01"}
    assert all(len(i["source_refs"]) == 3 for i in issues)


def test_unique_bbox_evidence_rechecks_the_same_path_without_relaxing_center_only_labels(pair, monkeypatch):
    from pv_topology.tools import reverse as reverse_module

    store, task, config = pair
    tools.extract(store, task, config)
    plan = tools.prepare_plan(store, task, config)
    topology = store.read_artifact(task, "topology")
    observed = reverse_module._original_observations(plan, None)
    row = topology["strings"][0]
    unit_id = row["source_ref"]["unit_id"]
    observed[unit_id]["string_legend"] = {}
    label = next(item for item in observed[unit_id]["labels"] if item["code"] == "Q1-01")
    label["bbox"] = [34, -60, 50, 50]
    row["source_ref"]["bbox"] = list(label["bbox"])
    for ref in row.get("source_refs", []):
        if ref.get("unit_id") == unit_id:
            ref["bbox"] = list(label["bbox"])
            break
    row["label_match_evidence"] = {"method": "unique_bbox", "candidates": []}
    monkeypatch.setattr(reverse_module, "_original_observations", lambda plan, cache: observed)

    _, report = reverse_module.reverse_check(plan, topology)
    assert report["label_bindings_supported"] == 2

    row.pop("label_match_evidence")
    _, report = reverse_module.reverse_check(plan, topology)
    assert report["label_bindings_supported"] == 1
    assert report["label_bindings_insufficient"] == 1


def test_label_between_two_wires_needs_review(tmp_path):
    import pymupdf
    from test_original_acceptance import booklet

    store, task, _ = booklet(tmp_path, [("Q1-01", 3)])
    tools.extract(store, task, wiring_config())
    work = store.read_artifact(task, "topology")
    plan = tools.prepare_plan(store, task)
    # Place a second identical row across the same label, equidistant from its text box.
    row, = work["strings"]
    ref = row["source_ref"]
    with pymupdf.open() as doc:
        page = doc.new_page(width=200, height=100)
        for y in (23.8, 40):
            for x in (32, 60, 88):
                page.draw_rect((x, y, x + 20, y + 10), width=.4)
            page.draw_line((25, y + 5), (116, y + 5), width=.65)
        page.insert_text((34, 40), "Q1-01(3)", fontsize=8)
        doc.save(tmp_path / "book.pdf")
    issues, report = reverse_check(plan, work)
    assert report["membership_supported"] == report["labels_matched"] == 1
    assert report["label_bindings_insufficient"] == 1
    review, = [i for i in issues if i.get("reason") == "label_path_ambiguous"]
    assert review["source_ref"]["unit_id"] == ref["unit_id"]


def test_compiled_swap_cannot_be_deferred(tmp_path, pair):
    from pv_topology.tools.regions import run_regions

    store, task, config = pair
    plan = tools.prepare_plan(store, task, config)
    observations = run_regions(tmp_path, plan.task, plan.ledger, plan.regions, plan.config)
    assembly = tools.match_access(plan, tools.merge_wiring(plan, observations))
    left, right = assembly["manifest"]["routes"]
    left["ordered_module_ids"], right["ordered_module_ids"] = right["ordered_module_ids"], left["ordered_module_ids"]
    artifacts = tools.validate_station(plan, assembly, tools.compile_topology(assembly["manifest"]))
    conflicts = [i for i in artifacts["issues"]["issues"] if i["type"] == "original_label_binding_conflict"]
    assert len(conflicts) == 2 and all(not i["can_defer"] for i in conflicts)
    assert artifacts["result"]["status"] == "needs_correction"


def test_same_printed_text_cannot_verify_another_original_code(pair):
    store, task, config = pair
    tools.extract(store, task, config)
    work = store.read_artifact(task, "topology")
    work["strings"][0]["original_code"] = "Q9-01"
    issues, report = reverse_check(tools.prepare_plan(store, task), work)
    assert report["membership_supported"] == 2
    assert report["label_bindings_supported"] == report["labels_review"] == 1
    assert issues[0]["type"] == "original_label_review"


@pytest.mark.parametrize("case", ["same", "wrong_wire", "rival", "count", "mppt", "repeated", "absent", "far"])
def test_offset_caption_requires_two_unique_original_views(case):
    from pv_topology.tools.path_geometry import repeated_caption

    label = dict(code="AB12-01", count=2, mppt="MPPT3", bbox=[20, 18, 40, 20])
    copy = dict(label, bbox=[40, 36, 80, 40])
    copies = [copy]
    group = frozenset(("m1", "m2"))
    rival = frozenset(("m3", "m4"))
    route = dict(axis=[[15, 31], [45, 31]], outlines=[[10, 21, 20, 41], [40, 21, 50, 41]])
    detail = dict(axis=[[30, 62], [90, 62]], outlines=[[20, 42, 40, 82], [80, 42, 100, 82]])
    passages = {"a": [(route, group)], "b": [(detail, group)]}
    if case in ("rival", "wrong_wire"):
        y = 64 if case == "rival" else 45
        passages["b"].append((dict(detail, axis=[[30, y], [90, y]]), rival))
    elif case == "count":
        copy["count"] = 4
    elif case == "mppt":
        copy["mppt"] = "MPPT4"
    elif case == "repeated":
        copies.append(copy)
    elif case == "absent":
        copies.clear()
    elif case == "far":
        copy["bbox"] = [40, 28, 80, 32]
    observed = {"a": dict(labels=[label]), "b": dict(labels=copies)}
    assert repeated_caption(label, group, {"a", "b"}, observed, passages) is (case == "same")
    assert not repeated_caption(label, group, {"a"}, observed, passages)


def test_caption_inside_one_complete_u_turn_requires_full_cell_coverage():
    from pv_topology.tools.path_geometry import label_binding

    members = frozenset(("a", "b", "c", "d"))
    outlines = [[x, y, x + 21.9, y + 9.9] for x in (0, 22) for y in (0, 10)]
    near = {members: (11, 10, dict(page=1), outlines)}
    def check(x):
        return label_binding(dict(bbox=[x, 2, x + 8, 18]), members, near, {}, "A", [], counted=False)
    assert check(18) == "supported"
    assert check(37) == "insufficient"
    near[frozenset(("e", "f"))] = (12, 10, dict(page=1), outlines)
    assert check(18) == "insufficient"
