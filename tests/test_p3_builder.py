from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from pv_topology.engineering import facts
from pv_topology.workflow.fact_inventory import DrawingInventory
from pv_topology.workflow.fact_replay import ReplayRecord
from pv_topology.workflow.fact_validation import validate


ROOT = Path(__file__).parents[1]
FIXTURE = Path(__file__).parent / "fixtures" / "engineering"
PROGRAM = FIXTURE / "p3_build.py"
PDF = (FIXTURE / "drawing.pdf").read_bytes()


def _inventory(root: Path, unit_ids: tuple[str, ...] = ("U1", "U2")) -> tuple[Path, Path]:
    inputs = root / "input"
    inputs.mkdir(parents=True, exist_ok=True)
    source = inputs / "drawing.pdf"
    source.write_bytes(PDF)
    units = [
        {"unit_id": unit_id, "path": str(source), "source_ref": {"source_id": "main", "page": index}}
        for index, unit_id in enumerate(unit_ids, 1)
    ]
    manifest = {
        "inventory_id": hashlib.sha256(PDF).hexdigest(),
        "files": {"main": "drawing.pdf"},
        "units": units,
    }
    path = inputs / "inventory.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path, source


def _run_program(
    root: Path, *, stale: bool = False, unit_ids: tuple[str, ...] = ("U1", "U2")
) -> tuple[dict, dict]:
    inventory, _ = _inventory(root, unit_ids)
    output = root / "output"
    output.mkdir(parents=True, exist_ok=True)
    if stale:
        (output / "facts.json").write_text('{"stale": true}', encoding="utf-8")
        (output / "computed.json").write_text('{"stale": true}', encoding="utf-8")
        (output / "truth.json").write_text('{"forbidden": true}', encoding="utf-8")
        (output / "observations.json").write_text('{"forbidden": true}', encoding="utf-8")
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(ROOT)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    command = (
        "import runpy, sys; "
        "sys.modules['pydantic'] = None; "
        "script, inventory, output = sys.argv[1:4]; "
        "sys.argv = [script, '--inventory', inventory, '--destination', output]; "
        "runpy.run_path(script, run_name='__main__')"
    )
    result = subprocess.run(
        [sys.executable, "-c", command, str(PROGRAM), str(inventory), str(output)],
        cwd=output,
        env=environment,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return (
        json.loads((output / "facts.json").read_text(encoding="utf-8")),
        json.loads((output / "computed.json").read_text(encoding="utf-8")),
    )


@pytest.fixture(scope="module")
def program_result(tmp_path_factory):
    root = tmp_path_factory.mktemp("p3-builder")
    doc, outputs = _run_program(root)
    raw = json.dumps(doc, ensure_ascii=False)
    context = DrawingInventory.from_bytes(PDF)
    initial = validate(raw, context=context, task_id="task")
    job = doc["computations"][0]
    replay = ReplayRecord(
        "task",
        context.inventory_id,
        initial.facts_digest,
        initial.rules,
        "0" * 64,
        {},
        {job["id"]: outputs},
    )
    checked = validate(raw, context=context, task_id="task", replay=replay)
    return doc, outputs, context, initial, checked, replay


def test_program_builds_complete_two_page_facts_without_pydantic(program_result):
    doc, outputs, context, initial, checked, _ = program_result

    assert doc["inventory_id"] == context.inventory_id
    assert initial.blocking == ["REPLAY_REQUIRED"]
    assert checked.blocking == []
    assert checked.requirements == dict(total=16, confirmed=16, unresolved=0, missing=0, contradicted=0)
    objects = doc["objects"]
    modules = [row for row in objects if row["kind"] == "module"]
    series = [row for row in doc["relations"] if row["kind"] == "series"]
    assert len(modules) == 12
    assert len(series) == 2
    assert all(row["membership"]["status"] == row["order"]["status"] == "confirmed" for row in series)
    assert sum(len(row["edges"]) for row in series) == 10
    assert all(row["order"]["value"] == row["membership"]["value"] for row in series)
    connections = [row for row in doc["relations"] if row["kind"] == "string_connections"]
    assert len(connections) == 2
    assert len([row for row in doc["relations"] if row["kind"] in {"mppt_inverters", "terminal_mppts"}]) == 4
    assert all((row.get("connection_order") or {}).get("status") == "confirmed" for row in connections)
    assert not any(row.get("usage_status") == "unused" for row in objects)
    assert set(doc) == {
        "schema", "inventory_id", "parent", "survey", "evidence", "objects", "relations",
        "claims", "gaps", "computations", "scripts",
    }
    assert doc["schema"] == "drawing-facts/2"
    assert not any(key in doc for key in ("acceptance", "review", "signature"))

    assert len(outputs) == 18
    identities = [value["identity"] for value in outputs.values() if isinstance(value, dict) and "identity" in value]
    assert len(identities) == 14
    assert all(set(identity) >= {"unit_id"} for identity in identities)
    membership_outputs = [value for path, value in outputs.items() if path.endswith("/membership")]
    assert len(membership_outputs) == 2
    assert all(set(value) == {"value", "identity"} for value in membership_outputs)


def test_program_rerun_ignores_stale_drafts_and_produces_identical_files(tmp_path):
    first_doc, first_outputs = _run_program(tmp_path / "first", stale=True)
    first_root = tmp_path / "first" / "output"
    first_bytes = ((first_root / "facts.json").read_bytes(), (first_root / "computed.json").read_bytes())

    (first_root / "facts.json").write_text('{"stale": true}', encoding="utf-8")
    (first_root / "computed.json").write_text('{"stale": true}', encoding="utf-8")
    inventory, _ = _inventory(tmp_path / "first")
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(ROOT)
    result = subprocess.run(
        [sys.executable, str(PROGRAM), "--inventory", str(inventory), "--destination", str(first_root)],
        cwd=first_root,
        env=environment,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    second_doc = json.loads((first_root / "facts.json").read_text(encoding="utf-8"))
    second_outputs = json.loads((first_root / "computed.json").read_text(encoding="utf-8"))
    assert second_doc == first_doc
    assert second_outputs == first_outputs
    assert ((first_root / "facts.json").read_bytes(), (first_root / "computed.json").read_bytes()) == first_bytes


def test_program_uses_inventory_unit_ids_instead_of_known_names(tmp_path):
    doc, _ = _run_program(tmp_path, unit_ids=("alpha", "beta"))
    raw = json.dumps(doc, ensure_ascii=False)
    assert '"U1"' not in raw and '"U2"' not in raw


def test_new_accepts_drawing_inventory_manifest():
    context = DrawingInventory.from_bytes(PDF)
    draft = facts.new(context.manifest())
    evidence = draft.add_evidence("U1", [0, 0, 1, 1], "manifest-backed observation")
    string = draft.add_string("S1", refs=[evidence])
    draft.adopt_program(
        "scripts/build.py", outputs="computed.json",
        fields=[draft.path("objects", string, "original_code")],
    )

    assert draft.inventory_id == context.inventory_id
    assert draft.to_dict()["computations"][0]["inputs"] == ["drawing.pdf"]


def _core_inventory(tmp_path: Path) -> tuple[Path, str]:
    source = tmp_path / "drawing.pdf"
    source.write_bytes(b"inventory-source")
    inventory_id = hashlib.sha256(source.read_bytes()).hexdigest()
    path = tmp_path / "inventory.json"
    path.write_text(
        json.dumps({
            "inventory_id": inventory_id,
            "files": {"main": "drawing.pdf"},
            "units": [{"unit_id": "U1", "path": str(source), "source_ref": {"source_id": "main", "page": 1}}],
        }),
        encoding="utf-8",
    )
    return path, inventory_id


def _manual_draft(tmp_path: Path):
    inventory, inventory_id = _core_inventory(tmp_path)
    draft = facts.new(inventory)
    with draft.batch():
        e1 = draft.add_evidence("U1", [0, 0, 10, 10], "M1")
        e2 = draft.add_evidence("U1", [20, 0, 30, 10], "M2")
        e3 = draft.add_evidence("U1", [40, 0, 50, 10], "M3")
        wire = draft.add_evidence("U1", [0, 5, 50, 5.1], "wire", seqnos=[1])
        table = draft.add_evidence("U1", [0, 20, 80, 40], "table", key="table")
        m1 = draft.add_module([[0, 0], [10, 0], [10, 10], [0, 10]], refs=[e1], identifier="M1")
        m2 = draft.add_module([[20, 0], [30, 0], [30, 10], [20, 10]], refs=[e2], identifier="M2")
        m3 = draft.add_module([[40, 0], [50, 0], [50, 10], [40, 10]], refs=[e3], identifier="M3")
        s1 = draft.add_string("S1", refs=[wire], identifier="S1")
        s2 = draft.add_string("S2", refs=[wire], identifier="S2")
        inverter = draft.add_device("inverter", "INV1", refs=[table], identifier="INV1")
        mppt = draft.add_device("mppt", "MPPT1", refs=[table], identifier="MPPT1")
        terminal = draft.add_device("terminal", "1", refs=[table], identifier="T1")
        draft.add_parent(mppt, "mppt_inverters", target=inverter, refs=[table], basis="表头", method="observed")
        draft.add_parent(terminal, "terminal_mppts", target=mppt, refs=[table], basis="表格", method="observed")
        r1 = draft.add_series(
            s1, membership=[m1, m2], order=[m1, m2], refs=[wire], basis="原图", method="observed",
            identifier="R/1~x",
        )
        draft.add_series(s2, membership=[m2, m3], order=[m2, m3], refs=[wire], basis="原图")
        draft.connect(
            s1, inverter=inverter, mppt=mppt, terminal=terminal, position=1,
            refs=[table], basis="接入表", direction="端子递增", method="observed",
        )
        draft.connect(
            s2, inverter=inverter, mppt=mppt, terminal=terminal, position=1,
            refs=[table], basis="接入表", direction="端子递增", method="observed",
        )
        draft.add_survey("U1", ["wiring", "access"], "extract", [wire, table], "整页原图")
        draft.add_access_claim("present", refs=[table], basis="可见接入表")
        draft.adopt_program(
            "scripts/build.py", outputs="computed.json", fields=[draft.path("relations", r1, "order")],
            scripts=["scripts/build.py", "scripts/helper.py"],
        )
    return draft, inventory_id


def test_zero_to_complete_builder_stable_ids_paths_and_program_adoption(tmp_path):
    draft, inventory_id = _manual_draft(tmp_path)
    doc = draft.to_dict()

    assert draft.inventory_id == inventory_id
    assert doc["schema"] == "drawing-facts/2"
    assert draft.path("relations", "R/1~x", "order") == "/relations/R~11~0x/order"
    assert {row["id"] for row in doc["objects"]} >= {"M1", "M2", "M3", "S1", "S2", "INV1", "MPPT1", "T1"}
    computation = doc["computations"][0]
    assert computation["source"] == "program"
    assert computation["inputs"] == ["drawing.pdf"]
    assert computation["outputs"] == ["computed.json"]
    assert doc["scripts"] == ["scripts/build.py", "scripts/helper.py"]
    assert computation["fact_paths"] == ["/relations/R~11~0x/order"]
    assert draft.last_change["relations"]["added"]


def test_revision_reports_invalidated_proof_neighbor_counts_and_terminal_occupancy(tmp_path):
    draft, _ = _manual_draft(tmp_path)
    before = draft.to_dict()
    computation_id = before["computations"][0]["id"]
    series = next(row for row in before["relations"] if row["id"] == "R/1~x")
    wire = series["order"]["refs"][0]

    draft.series("R/1~x").replace_membership(["M1"], refs=[wire], basis="复核后仅保留 M1")
    impact = draft.last_impact

    assert draft.last_invalidated == [{
        "id": computation_id, "fact_paths": ["/relations/R~11~0x/order"],
        "reason": "fact_dependency_changed", "removed": True,
    }]
    assert draft.to_dict()["computations"] == []
    assert impact["invalidated"] == draft.last_invalidated
    assert "S2" in impact["neighbors"]
    assert {"series": "S1", "before": 2, "after": 1} in impact["counts"]["series_members"]
    conflicts = impact["occupancy"]["conflicts"]
    assert any(item["kind"] == "terminal" and item["subjects"] == ["S1", "S2"] for item in conflicts)
    assert any(item["kind"] == "connection_order" and item["subjects"] == ["S1", "S2"] for item in conflicts)
    assert facts.diff(before, draft.to_dict())["impact"] == impact


def test_failed_batch_and_failed_edit_leave_original_draft_unchanged(tmp_path):
    draft, _ = _manual_draft(tmp_path)
    before = draft.to_dict()

    with pytest.raises(ValueError):
        with draft.batch():
            draft.add_evidence("U1", [60, 0, 70, 10], "temporary")
            draft.add_series("S1", membership=["missing"], order=["missing"], refs=[before["evidence"][0]["id"]], basis="bad")
    assert draft.to_dict() == before

    with pytest.raises(ValueError):
        draft.add_module([[0, 0], [1, 1]], refs=[before["evidence"][0]["id"]])
    assert draft.to_dict() == before


def test_diagnostics_groups_conflicts_replay_gaps_and_structural_prerequisites():
    issues = [
        {
            "issue_id": "owner-1", "code": "SERIES_OWNER_CONFLICT", "severity": "blocking",
            "targets": ["S1"], "fields": ["/relations/R1/membership"], "refs": ["e1"],
            "expected": ["M1"], "observed": ["M2"], "locations": [{"unit_id": "U1", "bbox": [0, 0, 1, 1]}],
        },
        {
            "issue_id": "owner-2", "code": "SERIES_OWNER_CONFLICT", "severity": "blocking",
            "targets": ["S2"], "fields": ["/relations/R2/membership"], "refs": ["e2"],
            "expected": ["M3"], "observed": ["M2"],
        },
        {"issue_id": "replay", "code": "REPLAY_REQUIRED", "severity": "blocking", "targets": ["C1"],
         "fields": ["/computations/0"]},
        {
            "issue_id": "gap", "code": "MISSING_GAP", "severity": "blocking", "targets": ["R1", "order"],
            "fields": ["/relations/R1/order"], "refs": ["e1"],
            "next_views": [
                {"action": "view", "unit_id": "U1", "bbox": [0, 0, 2, 2]},
                {"action": "view", "unit_id": "U1", "bbox": [2, 2, 4, 4]},
            ],
        },
        {"issue_id": "bad", "code": "INVALID_FACTS", "severity": "blocking", "fields": ["/objects/0"],
         "reason": "bad field"},
    ]
    report = {
        "issues": issues,
        "blocking": [issue["code"] for issue in issues],
        "not_checked": ["evidence", "original_relations", "replay", "publication"],
    }

    result = facts.diagnostics(report, limit=1)

    assert result["summary"] == {
        "blocking": 5, "unresolved": 0, "groups": 4, "fact_conflicts": 2,
        "awaiting_replay": 1, "evidence_gaps": 1, "structure": 1, "execution": 0,
    }
    groups = {group["reason"]: group for group in result["groups"]}
    assert groups["SERIES_OWNER_CONFLICT"]["count"] == 2
    assert [item["expected"] for item in groups["SERIES_OWNER_CONFLICT"]["conflicts"]] == [["M1"], ["M3"]]
    assert groups["MISSING_GAP"]["classification"] == "evidence_gap"
    assert len(groups["MISSING_GAP"]["next_views"]) == 1
    assert result["limited_views"] is True
    assert result["awaiting_replay"] == ["REPLAY_REQUIRED"]
    assert result["prerequisites"] == [{
        "classification": "structure",
        "codes": ["INVALID_FACTS"],
        "skipped_checks": ["evidence", "original_relations", "replay", "publication"],
        "next": "修复结构或引用问题后再执行原图、复跑与发布检查",
    }]
    assert result["issues"] == issues


@pytest.mark.parametrize("mode,code", [
    ("owners", "SERIES_OWNER_CONFLICT"),
    ("members", "SERIES_OWNER_CONFLICT"),
    ("edges", "SERIES_EDGE_CONFLICT"),
    ("access", "ACCESS_VALUE_CONFLICT"),
    ("missing", "MISSING_CONNECTION_ORDER"),
    ("ignore", "ACCESS_SOURCE_CONFLICT"),
    ("omitted", "MISSING_SOURCE_STRING"),
])
def test_program_output_rejects_seven_corrupted_drafts(program_result, mode, code):
    original, _, context, _, _, _ = program_result
    doc = deepcopy(original)
    series = [row for row in doc["relations"] if row["kind"] == "series"]
    connections = [row for row in doc["relations"] if row["kind"] == "string_connections"]
    if mode == "owners":
        series[0]["subject"], series[1]["subject"] = series[1]["subject"], series[0]["subject"]
    elif mode == "members":
        for field in ("membership", "order", "edges"):
            series[0][field], series[1][field] = series[1][field], series[0][field]
    elif mode == "edges":
        order = series[0]["order"]["value"]
        order[1], order[4] = order[4], order[1]
        series[0]["edges"] = [
            {"from": left, "to": right, "refs": series[0]["edges"][0]["refs"]}
            for left, right in zip(order, order[1:])
        ]
    elif mode == "access":
        for field in ("mppt", "terminal", "connection_order"):
            left, right = connections[0][field], connections[1][field]
            left["value"], right["value"] = right["value"], left["value"]
    elif mode == "missing":
        del connections[0]["connection_order"]
    elif mode == "ignore":
        next(row for row in doc["survey"] if "access" in row["roles"]).update(
            roles=["notes"], decision="ignore"
        )
        next(row for row in doc["claims"] if not row.get("inverter_id"))["value"] = "absent"
    elif mode == "omitted":
        subject = series[0]["subject"]
        removed = set(series[0]["membership"]["value"]) | {subject}
        doc["objects"] = [row for row in doc["objects"] if row["id"] not in removed]
        doc["relations"] = [row for row in doc["relations"] if row["subject"] not in {subject}]
    report = validate(json.dumps(doc), context=context, task_id="task")
    assert code in report.blocking


def test_replay_identity_prevents_subject_resigning(program_result):
    doc, outputs, context, initial, _, replay = program_result
    corrupted = deepcopy(outputs)
    path = next(path for path in corrupted if path.endswith("/membership"))
    corrupted[path]["identity"]["code"] = "OTHER-SUBJECT"
    job = doc["computations"][0]
    changed = ReplayRecord(
        replay.task_id,
        replay.inventory_id,
        initial.facts_digest,
        initial.rules,
        replay.scripts_sha256,
        replay.environment,
        {job["id"]: corrupted},
    )
    report = validate(json.dumps(doc), context=context, task_id="task", replay=changed)
    assert "REPLAY_TARGET" in report.blocking
