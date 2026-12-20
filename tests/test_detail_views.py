from copy import deepcopy

import pytest

from pv_topology.topology.merge import merge_manifests


def plan(page, scale, positions):
    region = f"P{page}-R1"
    ref = dict(page=page, region_id=region, unit_id=f"P{page}", source_id="main", coordinate_frame="pdf_display_pt")
    modules, labels, routes = [], [], []
    for i, (x, y) in enumerate(positions):
        code = f"A-{i}"
        route = f"{region}-{i}"
        left, top = scale * x + 20, scale * y + 30
        ids = []
        for j in range(3):
            a = left + j * scale * 10
            bounds = [a, top, a + 8 * scale, top + 12 * scale]
            ids.append(f"{route}-{j}")
            modules.append(dict(module_id=ids[-1], bbox=bounds, source_ref=dict(ref, bbox=bounds)))
        line = [[left, top + 6 * scale], [left + 28 * scale, top + 6 * scale]]
        routes.append(dict(string_id=code, route_id=route, status="traced", ordered_module_ids=ids,
                           source_polyline_pt=line, source_ref=dict(ref, bbox=[left, top, *line[1]])))
        labels.append(dict(string_id=code, route_id=route, label_text=f"{code}(3)", source_ref=ref))
    return dict(source=dict(ref, mode="pdf"), routes=routes, labels=labels,
                inventory=dict(type="explicit", modules=modules), unresolved=[])


POSITIONS = [(0, 0), (60, 0), (0, 40), (60, 40), (120, 40)]


def test_detail_first_retains_overview_identity_and_both_observations():
    overview = plan(2, 1, POSITIONS)
    detail = plan(1, 2, POSITIONS[:4])
    detail["routes"][0]["ordered_module_ids"].reverse()
    detail["routes"][0]["source_polyline_pt"].reverse()
    original = deepcopy(detail)
    merged, report = merge_manifests([detail, overview])
    primary, _ = merge_manifests([overview])
    assert report["duplicate_routes"] == 4
    assert report["view_matches"][0]["scale"] == .5
    assert len(merged["inventory"]["modules"]) == 15
    assert [r["string_uid"] for r in merged["routes"]] == [r["string_uid"] for r in primary["routes"]]
    assert [r["page"] for r in merged["inventory"]["modules"][0]["source_refs"]] == [2, 1]
    assert [r["page"] for r in merged["routes"][0]["source_refs"]] == [2, 1]
    assert detail == original


@pytest.mark.parametrize("change", ["order", "cable", "text", "component", "ambiguous_label", "missing"])
def test_local_difference_keeps_only_unverified_route_separate(change):
    detail = plan(2, 2, POSITIONS[:4])
    last = detail["routes"][-1]
    if change == "order":
        ids = last["ordered_module_ids"]
        ids[0], ids[1] = ids[1], ids[0]
    elif change == "cable":
        last["source_polyline_pt"].insert(1, [155, 130])
    elif change == "text":
        detail["labels"][-1]["label_text"] = "A-3(4)"
    elif change == "component":
        detail["inventory"]["modules"][-1]["source_ref"]["bbox"][2] += 3
    else:
        detail["labels"][-1].pop("label_text")
        last["string_id"] = detail["labels"][-1]["string_id"] = "wire"
        detail["unresolved"].append(dict(reason="missing_label", route_id=last["route_id"],
                                         candidate_labels=[] if change == "missing" else ["A-1"]))
    merged, report = merge_manifests([plan(1, 1, POSITIONS), detail])
    if change == "missing":
        assert report["view_matches"][0]["geometry_only_codes"] == ["A-3"]
        assert not merged["unresolved"] and len(merged["routes"]) == 5
    else:
        assert report["duplicate_routes"] == 3 and len(merged["routes"]) == 6
        assert len(merged["inventory"]["modules"]) == 18
        assert merged["unresolved"]


@pytest.mark.parametrize("case", ["collinear", "few", "two_overviews", "physical", "other_source"])
def test_weak_or_ambiguous_registration_does_not_merge(case):
    positions = [(x, 0) for x in range(0, 200, 40)] if case == "collinear" else POSITIONS
    detail = plan(2, 2, positions[:2 if case == "few" else 4])
    manifests = [plan(1, 1, positions), detail]
    if case == "two_overviews":
        manifests.append(plan(3, 1, positions))
    if case == "physical":
        detail["source"]["physical_id"] = "separate"
    if case == "other_source":
        detail["source"]["source_id"] = "other"
    merged, report = merge_manifests(manifests)
    assert not report["duplicate_routes"]
    assert len(merged["routes"]) == sum(len(m["routes"]) for m in manifests)


def test_overview_cannot_hide_missing_detail_edges(tmp_path):
    from pv_topology import tools
    from pv_topology.tools.reverse import reverse_check
    from test_original_acceptance import booklet, wiring_config

    store, task, _ = booklet(tmp_path, [("Q1-01", 3), ("Q1-01", 3)])
    tools.extract(store, task, wiring_config())
    plan = tools.prepare_plan(store, task)
    plan.ledger["decisions"]["P2"] = dict(decision="extract", roles=["wiring"])
    work = store.read_artifact(task, "topology")
    row, = work["strings"]
    primary = row["source_ref"]
    work["source"]["unit_merge"]["view_matches"] = [dict(overview=primary["region_id"], detail="other")]
    row["source_refs"].append(dict(primary, unit_id="P2", page=2, region_id="other"))
    issues, report = reverse_check(plan, work)
    assert report["unsupported_edges"] == 0 and report["duplicate_views"]["supported_edges"] == 0
    assert report["ambiguous"] == 1
    review, = [i for i in issues if i["type"] == "duplicate_view_review"]
    assert len(review["unverified_edges"]) == 2
    for module in work["modules"].values():
        ref = module["source_ref"]
        module["source_refs"] = [ref, dict(ref, unit_id="P2", page=2, region_id="other")]
    issues, report = reverse_check(plan, work)
    assert report["duplicate_views"]["supported_edges"] == 2
    assert not issues


@pytest.mark.parametrize("change", ["none", "duplicate", "other_text", "other_mppt", "missing_caption", "wrong_path"])
def test_access_caption_needs_independent_local_support_in_both_views(change):
    from pv_topology.tools.reverse import _verified_access_views

    label = dict(code="X-1", text="X-1-MPPT2-3", mppt="MPPT2", count=3, bbox=[0, 0, 10, 5])
    views = {"P1": {"labels": [label]}, "P3": {"labels": [dict(label)]}}
    detail = views["P3"]["labels"]
    members = frozenset("ABC")
    paths = {(uid, tuple(label["bbox"])): {members: (1, 5, {"unit_id": uid}, [])} for uid in views}
    if change == "duplicate":
        detail.append(label)
    elif change == "other_text":
        detail[0]["text"] = "X-1-MPPT2-4"
    elif change == "other_mppt":
        detail[0]["mppt"] = "MPPT1"
    elif change == "missing_caption":
        detail[0].pop("text")
    elif change == "wrong_path":
        local = paths["P3", tuple(label["bbox"])]
        local[frozenset("XYZ")] = local.pop(members)
    proof = _verified_access_views("X-1", label, set(views), views, members, paths, {})
    assert bool(proof) == (change == "none")


def test_large_multiview_detail_keeps_series_evidence_without_mutating_station(tmp_path):
    from pv_topology import tools
    from pv_topology.workflow.query import STRING_DETAIL_BUDGET, json_size, string_detail
    from test_original_acceptance import booklet, wiring_config

    store, task, _ = booklet(tmp_path, [("Q1-01", 3)])
    tools.extract(store, task, wiring_config())
    work = store.read_artifact(task, "topology")
    work["original_paths"] *= 200
    original = deepcopy(work)
    detail = string_detail(work, "topology", "Q1-01", None)
    assert detail["detail_scope"] == "station_relations"
    assert detail["relations"]["series"] == original["relations"]["series"]
    assert len(detail["modules"]) == 3
    assert json_size(detail) <= STRING_DETAIL_BUDGET
    assert original == work
