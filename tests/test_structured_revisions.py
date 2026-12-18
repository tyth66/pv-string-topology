"""Structured business revisions, dependency invalidation and planning integration."""

from copy import deepcopy

import pytest

from pv_topology import tools
from pv_topology.tools.planning import ExtractionPlan
from pv_topology.topology.revisions import apply_revisions, semantic_state
from pv_topology.topology.string_identity import derive_string_uid
from pv_topology.workspace.io import read_json
from test_minimal_pipeline import view_and_classify, wiring_config, wiring_pdf


def _source_ref(box, **extra):
    return {"source_id": "main", "unit_id": "U1", "region_id": "R1", "page": 1,
            "coordinate_frame": "drawing_xy", "bbox": box, **extra}


def _documents():
    modules = [
        {"module_id": "M1", "region_id": "R1", "polygon": [[0, 0], [2, 0], [2, 1], [0, 1]],
         "source_ref": _source_ref([0, 0, 2, 1])},
        {"module_id": "M2", "region_id": "R1", "polygon": [[3, 0], [5, 0], [5, 1], [3, 1]],
         "source_ref": _source_ref([3, 0, 5, 1])},
        {"module_id": "M3", "region_id": "R1", "polygon": [[6, 0], [8, 0], [8, 1], [6, 1]],
         "source_ref": _source_ref([6, 0, 8, 1])},
    ]
    routes = [
        {"route_id": "R1-a", "string_id": "Q1-01", "region_id": "R1",
         "ordered_module_ids": ["M1"], "status": "traced", "direction_basis": "canonical",
         "source_ref": _source_ref([0, 0, 2, 1])},
        {"route_id": "R1-b", "string_id": "Q1-02", "region_id": "R1",
         "ordered_module_ids": ["M2", "M3"], "status": "traced", "direction_basis": "canonical",
         "source_ref": _source_ref([3, 0, 8, 1])},
    ]
    labels = [
        {"route_id": "R1-a", "region_id": "R1", "string_id": "Q1-01", "group_id": "Q1",
         "expected_count": 1, "label_text": "Q1-01(1)", "source_ref": _source_ref([0, 1, 2, 2])},
        {"route_id": "R1-b", "region_id": "R1", "string_id": "Q1-02", "group_id": "Q1",
         "expected_count": 2, "label_text": "Q1-02(2)", "source_ref": _source_ref([3, 1, 5, 2])},
    ]
    manifest = {
        "source": {"region_id": "R1", "coordinate_frame": "drawing_xy"},
        "inventory": {"modules": modules},
        "routes": routes,
        "labels": labels,
        "access_rows": [{
            "region_id": "R1", "row_id": "row1", "string_id": "Q1-01", "count": 1,
            "mppt": "MPPT1", "terminal": "PV1", "source_ref": _source_ref([0, 2, 2, 3]),
        }],
        "unresolved": [],
    }
    topology = {
        "modules": {item["module_id"]: deepcopy(item) for item in modules},
        "strings": [
            {"route_id": "R1-a", "region_id": "R1", "string_id": "Q1-01",
             "ordered_module_ids": ["M1"], "member_ids": ["M1"], "status": "traced"},
            {"route_id": "R1-b", "region_id": "R1", "string_id": "Q1-02",
             "ordered_module_ids": ["M2", "M3"], "member_ids": ["M2", "M3"], "status": "traced"},
        ],
        "connection_observations": [
            {"route_id": "R1-a", "region_id": "R1", "string_id": "Q1-01",
             "inverter_id": "INV-A", "mppt": None, "terminal": None},
            {"route_id": "R1-b", "region_id": "R1", "string_id": "Q1-02",
             "inverter_id": "INV-A", "mppt": None, "terminal": None},
        ],
    }
    issues = {"issues": [{
        "issue_id": "issue-1", "type": "missing_mppt", "region_id": "R1", "route_id": "R1-a",
        "string_id": "Q1-01", "can_defer": True, "status": "open",
    }]}
    return manifest, topology, issues


def _state():
    manifest, topology, issues = _documents()
    return semantic_state(manifest, topology, issues), issues["issues"]


def _revision(revision_id, kind, target, change, *, action="propose", **extra):
    value = {
        "revision_id": revision_id, "action": action, "target": target,
        "change": change, "basis": change.get("basis", "visible original evidence"), **extra,
    }
    return value


def _electrical(route_id="R1-a", mppt="MPPT2", terminal="PV2"):
    return {
        "type": "electrical", "region_id": "R1", "route_id": route_id,
        "inverter_id": "INV-A", "mppt": mppt, "terminal": terminal,
        "basis": "visible original evidence", "status": "inferred",
    }


def _assert_flat_changes(changes):
    assert isinstance(changes, list)
    assert all(isinstance(item, dict) and isinstance(item.get("type"), str) for item in changes)


def _task_workspace(tmp_path, monkeypatch):
    store = tools.TaskStore(tmp_path)
    wiring_pdf(tmp_path / "book.pdf")
    task_id = tools.discover(store, "book.pdf")["task_id"]
    viewed = view_and_classify(store, task_id, {"P1": {"roles": ["wiring"], "decision": "extract"}})
    config = wiring_config()
    tools.extract(store, task_id, config)
    topology = tools.read_artifact(store, task_id, "topology")
    return {
        "task_id": task_id, "config": config, "topology": topology,
        "route_id": topology["strings"][0]["route_id"],
        "string_uid": topology["strings"][0]["string_uid"],
        "view_ref": viewed["view_refs"]["P1"],
        "store": store,
        "directory": tmp_path / "runs" / task_id,
    }


def test_extraction_plan_revision_fields_default_empty():
    plan = ExtractionPlan("task", {}, {}, "pdf", {}, [], [], [], [], inputs={"job_id": "task"})
    assert plan.revisions == []
    assert plan.invalidations == []


def test_multifield_electrical_revision_is_valid_and_replays():
    state, issues = _state()
    revision = _revision(
        "rev-electrical", "electrical",
        {"kind": "electrical", "region_id": "R1", "route_id": "R1-a"},
        _electrical(),
    )
    applied = apply_revisions([], [], [revision], issues, state=state)
    assert applied["invalidations"] == []
    assert applied["history"][0]["status"] == "active"
    assert len(applied["history"][0]["applied_changes"]) == 3
    assert {item["mppt"] for item in applied["changes"] if "mppt" in item} == {"MPPT2"}
    assert {item["terminal"] for item in applied["changes"] if "terminal" in item} == {"PV2"}

    replay = apply_revisions(applied["history"], applied["changes"], [], issues, state=state)
    assert replay["invalidations"] == []
    assert replay["changes"] == applied["changes"]


def test_supersede_and_revoke_resolve_history_without_blocking():
    state, issues = _state()
    first = _revision(
        "rev-1", "electrical",
        {"kind": "electrical", "region_id": "R1", "route_id": "R1-a"},
        _electrical(mppt="MPPT1", terminal="PV1"),
    )
    out1 = apply_revisions([], [], [first], issues, state=state)
    second = _revision(
        "rev-2", "electrical",
        {"kind": "electrical", "region_id": "R1", "route_id": "R1-a"},
        _electrical(mppt="MPPT2", terminal="PV2"),
        action="supersede", replaces="rev-1",
    )
    out2 = apply_revisions(out1["history"], out1["changes"], [second], issues, state=state)
    statuses = {item["revision_id"]: item["status"] for item in out2["history"]}
    assert statuses == {"rev-1": "superseded", "rev-2": "active"}
    assert out2["invalidations"] == []
    assert {item["mppt"] for item in out2["changes"] if "mppt" in item} == {"MPPT2"}

    third = {"revision_id": "rev-3", "action": "revoke", "replaces": "rev-2",
             "basis": "visible original evidence"}
    out3 = apply_revisions(out2["history"], out2["changes"], [third], issues, state=state)
    statuses = {item["revision_id"]: item["status"] for item in out3["history"]}
    assert statuses == {"rev-1": "superseded", "rev-2": "revoked", "rev-3": "applied"}
    assert out3["invalidations"] == []
    assert [item for item in out3["changes"] if item["type"] == "electrical"] == []


def test_plain_overturn_invalidates_dependents_and_drops_expired_change():
    state, issues = _state()
    first = _revision(
        "rev-1", "electrical",
        {"kind": "electrical", "region_id": "R1", "route_id": "R1-a"},
        _electrical(mppt="MPPT1", terminal="PV1"),
    )
    out1 = apply_revisions([], [], [first], issues, state=state)
    dependent = _revision(
        "rev-label", "label",
        {"kind": "label", "region_id": "R1", "route_id": "R1-a"},
        {"type": "label", "region_id": "R1", "route_id": "R1-a", "string_id": "Q1-01",
         "bbox": [0, 1, 2, 2], "label_text": "Q1-01(1)", "basis": "visible original evidence"},
        depends_on=[{"revision_id": "rev-1"}],
    )
    out2 = apply_revisions(out1["history"], out1["changes"], [dependent], issues, state=state)
    assert out2["invalidations"] == []
    overturn = _revision(
        "rev-2", "electrical",
        {"kind": "electrical", "region_id": "R1", "route_id": "R1-a"},
        _electrical(mppt="MPPT3", terminal="PV3"),
    )
    out3 = apply_revisions(out2["history"], out2["changes"], [overturn], issues, state=state)
    statuses = {item["revision_id"]: item for item in out3["history"]}
    assert statuses["rev-1"]["status"] == "invalidated"
    assert statuses["rev-label"]["status"] == "invalidated"
    assert statuses["rev-label"]["invalidated"]["reason"] == "dependency_invalidated"
    assert statuses["rev-2"]["status"] == "active"
    assert {item["revision_id"] for item in out3["invalidations"]} == {"rev-1", "rev-label"}
    assert all(item["type"] != "label" for item in out3["changes"])
    assert {item["mppt"] for item in out3["changes"] if "mppt" in item} == {"MPPT3"}


def test_base_mismatch_and_same_round_association_change_invalidate():
    state, issues = _state()
    bad = _revision(
        "rev-bad-base", "electrical",
        {"kind": "electrical", "region_id": "R1", "route_id": "R1-a"},
        _electrical(), base_digest="not-the-current-digest",
    )
    failed = apply_revisions([], [], [bad], issues, state=state)
    assert failed["history"][0]["status"] == "invalidated"
    assert failed["invalidations"][0]["reason"] == "base_mismatch"
    assert failed["changes"] == []

    module_revision = _revision(
        "rev-module", "module",
        {"kind": "module", "region_id": "R1", "module_id": "M1"},
        {"type": "route", "region_id": "R1", "route_id": "R1-a",
         "module_updates": [{"module_id": "M1", "center": [1.5, 0.5]}],
         "basis": "visible original evidence"},
        depends_on=[{"kind": "module", "region_id": "R1", "module_id": "M2"}],
    )
    out = apply_revisions([], [], [module_revision], issues, state=state)
    assert out["history"][0]["status"] == "active"
    legacy = {"type": "route", "region_id": "R1", "route_id": "R1-b",
              "ordered_module_ids": ["M3", "M2"], "basis": "visible original evidence"}
    from pv_topology.topology.corrections import update_changes
    changes = update_changes(out["changes"], [legacy], issues)
    rechecked = apply_revisions(out["history"], changes, [], issues, state=state)
    assert rechecked["history"][0]["status"] == "invalidated"
    assert rechecked["invalidations"][0]["reason"] == "dependency_changed"
    assert all(not item.get("module_updates") for item in rechecked["changes"])
    assert any(item.get("route_id") == "R1-b" for item in rechecked["changes"])


def test_string_uid_target_and_all_address_kinds_execute():
    state, issues = _state()
    manifest, _, _ = _documents()
    uid = derive_string_uid(manifest["routes"][0], region_id="R1")
    electrical = _revision(
        "rev-electrical-uid", "electrical",
        {"kind": "electrical", "region_id": "R1", "string_uid": uid},
        _electrical(),
    )
    applied = apply_revisions([], [], [electrical], issues, state=state)
    assert applied["history"][0]["target"]["route_id"] == "R1-a"
    assert "string_uid" not in applied["history"][0]["target"]

    cases = [
        _revision("rev-label", "label", {"kind": "label", "region_id": "R1", "route_id": "R1-a"},
                  {"type": "label", "region_id": "R1", "route_id": "R1-a", "string_id": "Q1-09",
                   "bbox": [0, 1, 2, 2], "label_text": "Q1-09(1)", "basis": "visible original evidence"}),
        _revision("rev-route", "route", {"kind": "route", "region_id": "R1", "route_id": "R1-b"},
                  {"type": "route", "region_id": "R1", "route_id": "R1-b",
                   "ordered_module_ids": ["M3", "M2"], "basis": "visible original evidence"}),
        _revision("rev-module", "module", {"kind": "module", "region_id": "R1", "module_id": "M1"},
                  {"type": "route", "region_id": "R1", "route_id": "R1-a",
                   "module_updates": [{"module_id": "M1", "center": [1.5, 0.5]}],
                   "basis": "visible original evidence"}),
        _revision("rev-access", "access_row", {"kind": "access_row", "region_id": "R1", "row_id": "row1"},
                  {"type": "access_row", "region_id": "R1", "row_id": "row1", "count": 3,
                   "basis": "visible original evidence"}),
        _revision("rev-continuation", "continuation",
                  {"kind": "continuation", "region_id": "R1", "from_route_id": "R1-a", "to_route_id": "R1-b"},
                  {"type": "continuation", "from_route_id": "R1-a", "to_route_id": "R1-b",
                   "from_module_id": "M1", "to_module_id": "M2", "marker": "same cable",
                   "basis": "visible original evidence"}),
        _revision("rev-unresolved", "unresolved", {"kind": "unresolved", "issue_id": "issue-1"},
                  {"type": "unresolved", "issue_id": "issue-1", "reason": "not visible",
                   "checked_refs": [{"page": 1}]}),
    ]
    for revision in cases:
        out = apply_revisions([], [], [revision], issues, state=state)
        assert out["history"][0]["status"] == "active", revision["revision_id"]
        assert out["invalidations"] == []
        assert out["changes"], revision["revision_id"]


def test_planning_persists_history_and_rejects_forgery(tmp_path, monkeypatch):
    task = _task_workspace(tmp_path, monkeypatch)
    revision = _revision(
        "rev-label", "label",
        {"kind": "label", "region_id": "P1-R1", "string_uid": task["string_uid"]},
        {"type": "label", "region_id": "P1-R1", "route_id": task["route_id"],
         "string_id": "Q1-09", "bbox": [34.0, 32.4, 66.0, 43.4],
         "label_text": "Q1-09(2)", "basis": "visible original evidence"},
    )
    plan = tools.prepare_plan(task["store"], task["task_id"], {"revisions": [revision]})
    assert [item["revision_id"] for item in plan.revisions] == ["rev-label"]
    assert plan.invalidations == []
    assert "revisions" not in plan.config
    assert plan.config["revision_history"] == plan.revisions
    _assert_flat_changes(plan.changes)

    with pytest.raises(ValueError, match="revision_history"):
        tools.prepare_plan(task["store"], task["task_id"], {"revision_history": []})
    with pytest.raises(ValueError, match="unsupported fields"):
        tools.prepare_plan(task["store"], task["task_id"], {
            "revisions": [{**revision, "cache": {}}]})
    with pytest.raises(ValueError, match="may not set"):
        tools.prepare_plan(task["store"], task["task_id"], {
            "revisions": [_revision(
                "rev-cache", "label",
                {"kind": "label", "region_id": "P1-R1", "route_id": task["route_id"]},
                {"type": "label", "region_id": "P1-R1", "route_id": task["route_id"],
                 "string_id": "Q1-09", "bbox": [34.0, 32.4, 66.0, 43.4],
                 "cache_key": "forged", "basis": "visible original evidence"})]})

    tools.extract(task["store"], task["task_id"], {**task["config"], "revisions": [revision]})
    settings = read_json(task["directory"] / "settings.json")
    assert "revisions" not in settings
    assert settings["revision_history"][0]["revision_id"] == "rev-label"
    assert settings["revision_history"][0]["status"] == "active"
    assert tools.prepare_plan(task["store"], task["task_id"]).invalidations == []


def test_planning_multifield_electrical_roundtrip_and_replay(tmp_path, monkeypatch):
    task = _task_workspace(tmp_path, monkeypatch)
    revision = _revision(
        "rev-electrical", "electrical",
        {"kind": "electrical", "region_id": "P1-R1", "route_id": task["route_id"]},
        {"type": "electrical", "region_id": "P1-R1", "route_id": task["route_id"],
         "inverter_id": "INV-A", "mppt": "MPPT1", "terminal": "PV1",
         "basis": "visible original evidence", "status": "confirmed",
         "source_ref": task["view_ref"]},
    )
    result = tools.extract(task["store"], task["task_id"], {**task["config"], "revisions": [revision]})
    assert result["status"] == "completed"
    directory = task["directory"]
    settings = read_json(directory / "settings.json")
    saved_changes = read_json(directory / "corrections.json")["corrections"]
    history = settings["revision_history"]
    assert history[0]["status"] == "active"
    assert len(history[0]["applied_changes"]) == 3
    assert len(saved_changes) == 3
    plan = tools.prepare_plan(task["store"], task["task_id"])
    assert plan.invalidations == []
    assert plan.changes == saved_changes

    artifacts = {role: read_json(directory / f"result/{role}.json")
                 for role in ("manifest", "topology", "issues")}
    state = semantic_state(artifacts["manifest"], artifacts["topology"], artifacts["issues"])
    replay = apply_revisions(history, saved_changes, [], artifacts["issues"]["issues"], state=state)
    assert replay["invalidations"] == []
    assert replay["changes"] == saved_changes


def test_explicit_supersede_and_revoke_take_effect_end_to_end(tmp_path, monkeypatch):
    task = _task_workspace(tmp_path, monkeypatch)
    first = _revision(
        "rev-1", "electrical",
        {"kind": "electrical", "region_id": "P1-R1", "route_id": task["route_id"]},
        {"type": "electrical", "region_id": "P1-R1", "route_id": task["route_id"],
         "inverter_id": "INV-A", "mppt": "MPPT1", "terminal": "PV1",
         "basis": "visible original evidence", "status": "inferred"},
    )
    tools.extract(task["store"], task["task_id"], {**task["config"], "revisions": [first]})
    second = _revision(
        "rev-2", "electrical",
        {"kind": "electrical", "region_id": "P1-R1", "route_id": task["route_id"]},
        {"type": "electrical", "region_id": "P1-R1", "route_id": task["route_id"],
         "inverter_id": "INV-A", "mppt": "MPPT2", "terminal": "PV2",
         "basis": "visible original evidence", "status": "inferred"},
        action="supersede", replaces="rev-1",
    )
    plan = tools.prepare_plan(task["store"], task["task_id"], {"revisions": [second]})
    assert plan.invalidations == []
    assert {item["revision_id"]: item["status"] for item in plan.revisions} == {
        "rev-1": "superseded", "rev-2": "active"}
    tools.extract(task["store"], task["task_id"], {**task["config"], "revisions": [second]})
    topology = tools.read_artifact(task["store"], task["task_id"], "topology")
    connection = topology["connection_observations"][0]
    assert (connection["mppt"], connection["terminal"]) == ("MPPT2", "PV2")

    revoke = {"revision_id": "rev-3", "action": "revoke", "replaces": "rev-2",
              "basis": "visible original evidence"}
    revoked_plan = tools.prepare_plan(task["store"], task["task_id"], {"revisions": [revoke]})
    assert revoked_plan.invalidations == []
    assert {item["revision_id"]: item["status"] for item in revoked_plan.revisions}["rev-2"] == "revoked"
    tools.extract(task["store"], task["task_id"], {**task["config"], "revisions": [revoke]})
    topology = tools.read_artifact(task["store"], task["task_id"], "topology")
    connection = topology["connection_observations"][0]
    assert connection["mppt"] is None and connection["terminal"] is None


def test_label_route_and_module_revisions_roundtrip_without_false_invalidation(tmp_path, monkeypatch):
    task = _task_workspace(tmp_path, monkeypatch)
    label = _revision(
        "rev-label", "label",
        {"kind": "label", "region_id": "P1-R1", "string_uid": task["string_uid"]},
        {"type": "label", "region_id": "P1-R1", "route_id": task["route_id"],
         "string_id": "Q1-09", "bbox": [34.0, 32.4, 66.0, 43.4],
         "label_text": "Q1-09(2)", "basis": "visible original evidence"},
    )
    tools.extract(task["store"], task["task_id"], {**task["config"], "revisions": [label]})
    assert tools.prepare_plan(task["store"], task["task_id"]).invalidations == []
    route = _revision(
        "rev-route", "route",
        {"kind": "route", "region_id": "P1-R1", "string_uid": task["string_uid"]},
        {"type": "route", "region_id": "P1-R1", "route_id": task["route_id"],
         "ordered_module_ids": ["P1-Q1", "P1-Q0"], "basis": "visible original evidence"},
    )
    tools.extract(task["store"], task["task_id"], {**task["config"], "revisions": [route]})
    plan = tools.prepare_plan(task["store"], task["task_id"])
    assert plan.invalidations == []
    topology = tools.read_artifact(task["store"], task["task_id"], "topology")
    assert topology["strings"][0]["string_id"] == "Q1-09"
    assert topology["strings"][0]["ordered_module_ids"] == ["P1-Q1", "P1-Q0"]

    module = _revision(
        "rev-module", "module",
        {"kind": "module", "region_id": "P1-R1", "module_id": "P1-Q0"},
        {"type": "route", "region_id": "P1-R1", "route_id": task["route_id"],
         "module_updates": [{"module_id": "P1-Q0", "center": [42.0, 45.0]}],
         "basis": "visible original evidence"},
    )
    tools.extract(task["store"], task["task_id"], {**task["config"], "revisions": [module]})
    assert tools.prepare_plan(task["store"], task["task_id"]).invalidations == []
    manifest = tools.read_artifact(task["store"], task["task_id"], "manifest")
    changed = next(item for item in manifest["inventory"]["modules"] if item["module_id"] == "P1-Q0")
    assert changed["center"] == [42.0, 45.0]


def test_artifact_binding_uses_previous_base_and_current_dependencies(tmp_path, monkeypatch):
    from pv_topology.extract.region_extraction import fingerprint

    task = _task_workspace(tmp_path, monkeypatch)
    target = {"kind": "artifact", "role": "settings",
              "path": ["parameters", "view", "label", "match_distance_pt"]}
    proposal = {"revision_id": "distance", "action": "propose", "basis": "original label spacing",
                "source_ref": task["view_ref"], "target": target, "base_digest": fingerprint(12),
                "change": {"value": 14}}
    dependent = {**proposal, "revision_id": "count", "depends_on": [target],
                 "target": {"kind": "artifact", "role": "topology", "path": ["summary", "string_count"]},
                 "base_digest": fingerprint(1), "change": {"value": 1}}
    config = task["config"]
    config["parameters"]["view"]["label"]["match_distance_pt"] = 14
    result = tools.extract(task["store"], task["task_id"], {**config, "revisions": [proposal, dependent]})
    assert not result.get("invalidations")
    plan = tools.prepare_plan(task["store"], task["task_id"])
    assert not plan.invalidations
    assert plan.revisions[1]["dependency_digests"][0]["digest"] == fingerprint(14)
    forged = deepcopy(plan.revisions)
    forged[1]["dependency_digests"] = []
    with pytest.raises(ValueError, match="dependency bindings"):
        apply_revisions(forged, [], [], [])
    with pytest.raises(ValueError, match="non-overlay"):
        tools.prepare_plan(task["store"], task["task_id"], {
            "revisions": [{**proposal, "source_ref": {**task["view_ref"], "bbox": [1, 1, 2, 2]}}]})
    with pytest.raises(ValueError, match="region_id"):
        tools.prepare_plan(task["store"], task["task_id"], {
            "revisions": [{**proposal, "target": {**target, "role": "region", "path": ["../outside"]}}]})
    revoked = {"revision_id": "undo", "action": "revoke", "replaces": "count"}
    assert not tools.extract(task["store"], task["task_id"], {"revisions": [revoked]}).get("invalidations")
    assert tools.prepare_plan(task["store"], task["task_id"]).revisions[1]["status"] == "revoked"


def test_module_uid_revision_resolves_observation_and_rejects_mixed_identity(tmp_path, monkeypatch):
    task = _task_workspace(tmp_path, monkeypatch)
    store, task_id = task["store"], task["task_id"]
    module = task["topology"]["modules"]["P1-Q0"]
    uid = module["module_uid"]
    target = {"kind": "module", "region_id": "P1-R1", "module_uid": uid}
    change = {"type": "route", "region_id": "P1-R1", "route_id": task["route_id"],
              "module_updates": [{"module_uid": uid, "original_code": "L03"}],
              "source_ref": task["view_ref"], "basis": "original module label"}
    revision = _revision("module-label", "module", target, change)
    with pytest.raises(ValueError, match="Module target"):
        tools.prepare_plan(store, task_id, {"revisions": [{**revision, "target": {**target, "module_id": "P1-Q1"}}]})
    tools.extract(store, task_id, {"revisions": [revision]})
    updated = tools.read_artifact(store, task_id, "topology")["modules"]["P1-Q0"]
    assert (updated["module_uid"], updated["original_code"]) == (uid, "L03")
    assert not tools.prepare_plan(store, task_id).invalidations
