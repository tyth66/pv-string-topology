from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
import json
from pathlib import Path

import pytest

from pv_topology.engineering import fact_merge, facts
from pv_topology.workflow.fact_validation import DrawingInventory, validate


FIXTURE = Path(__file__).parent / "fixtures" / "engineering"


def judgment(value, refs, *, basis="按原图核对", method=None):
    row = {
        "value": value,
        "status": "confirmed" if value is not None else "unresolved",
        "refs": list(refs),
        "basis": basis,
    }
    if method is not None:
        row["method"] = method
    return row


def computation(identifier, paths):
    return {
        "id": identifier,
        "source": "program",
        "archive": "scripts",
        "argv": ["python", "solve.py"],
        "lock": "sandbox",
        "inputs": ["drawing.pdf"],
        "outputs": ["computed.json"],
        "fact_paths": list(paths),
    }


def draft_doc(*, second_series=False, second_connection=False, computations=()):
    evidence = [
        {"id": "E-M1", "unit_id": "U1", "bbox": [0, 0, 10, 10], "observation": "M1"},
        {"id": "E-M2", "unit_id": "U1", "bbox": [20, 0, 30, 10], "observation": "M2"},
        {"id": "E-WIRE", "unit_id": "U1", "bbox": [0, 20, 50, 30], "seqnos": [1], "observation": "route"},
        {"id": "E-ACCESS", "unit_id": "U1", "bbox": [60, 0, 90, 20], "observation": "access table"},
    ]
    objects = [
        {"id": "M1", "kind": "module", "refs": ["E-M1"], "polygon": [[0, 0], [10, 0], [10, 10], [0, 10]]},
        {"id": "M2", "kind": "module", "refs": ["E-M2"], "polygon": [[20, 0], [30, 0], [30, 10], [20, 10]]},
        {"id": "S1", "kind": "string", "refs": ["E-WIRE"], "original_code": "7"},
        {"id": "INV1", "kind": "inverter", "refs": ["E-ACCESS"], "original_code": "INV1"},
        {"id": "MPPT1", "kind": "mppt", "refs": ["E-ACCESS"], "original_code": "MPPT1"},
        {"id": "T1", "kind": "terminal", "refs": ["E-ACCESS"], "original_code": "1"},
    ]
    relations = [
        {
            "id": "R1",
            "kind": "series",
            "subject": "S1",
            "membership": judgment(["M1", "M2"], ["E-M1", "E-M2"]),
            "order": judgment(["M1", "M2"], ["E-WIRE"]),
            "edges": [{"from": "M1", "to": "M2", "refs": ["E-WIRE"]}],
        },
        {
            "id": "C1",
            "kind": "string_connections",
            "subject": "S1",
            "inverter": judgment("INV1", ["E-ACCESS"]),
            "mppt": judgment("MPPT1", ["E-ACCESS"]),
            "terminal": judgment("T1", ["E-ACCESS"]),
            "connection_order": dict(judgment(1, ["E-ACCESS"]), direction="端子递增"),
        },
        {
            "id": "P1",
            "kind": "mppt_inverters",
            "subject": "MPPT1",
            "target": judgment("INV1", ["E-ACCESS"]),
        },
        {
            "id": "P2",
            "kind": "terminal_mppts",
            "subject": "T1",
            "target": judgment("MPPT1", ["E-ACCESS"]),
        },
    ]
    if second_series:
        evidence.append(
            {"id": "E-M3", "unit_id": "U2", "bbox": [110, 0, 120, 10], "observation": "M3"}
        )
        objects.extend(
            [
                {"id": "M3", "kind": "module", "refs": ["E-M3"], "polygon": [[110, 0], [120, 0], [120, 10], [110, 10]]},
                {"id": "S2", "kind": "string", "refs": ["E-ACCESS"], "original_code": "8"},
            ]
        )
        relations.append(
            {
                "id": "R2",
                "kind": "series",
                "subject": "S2",
                "membership": judgment(["M3"], ["E-M3"]),
                "order": judgment(["M3"], ["E-M3"]),
                "edges": [],
            }
        )
    if second_connection:
        objects.extend(
            [
                {"id": "S2", "kind": "string", "refs": ["E-ACCESS"], "original_code": "8"},
                {"id": "MPPT2", "kind": "mppt", "refs": ["E-ACCESS"], "original_code": "MPPT2"},
                {"id": "T2", "kind": "terminal", "refs": ["E-ACCESS"], "original_code": "2"},
            ]
        )
        relations.extend(
            [
                {
                    "id": "C2",
                    "kind": "string_connections",
                    "subject": "S2",
                    "inverter": judgment("INV1", ["E-ACCESS"]),
                    "mppt": judgment("MPPT2", ["E-ACCESS"]),
                    "terminal": judgment("T2", ["E-ACCESS"]),
                    "connection_order": dict(judgment(2, ["E-ACCESS"]), direction="端子递增"),
                },
                {
                    "id": "P3",
                    "kind": "mppt_inverters",
                    "subject": "MPPT2",
                    "target": judgment("INV1", ["E-ACCESS"]),
                },
                {
                    "id": "P4",
                    "kind": "terminal_mppts",
                    "subject": "T2",
                    "target": judgment("MPPT2", ["E-ACCESS"]),
                },
            ]
        )
    return {
        "schema": "drawing-facts/2",
        "inventory_id": "inventory-1",
        "parent": None,
        "survey": [
            {
                "unit_id": "U1",
                "roles": ["wiring", "access"],
                "decision": "extract",
                "refs": ["E-WIRE", "E-ACCESS"],
                "basis": "原图核对",
            }
        ],
        "evidence": evidence,
        "objects": objects,
        "relations": relations,
        "claims": [{"field": "access_diagram", "value": "present", "refs": ["E-ACCESS"], "basis": "可见接入表"}],
        "gaps": [],
        "computations": list(computations),
        **({"scripts": ["solve.py"]} if computations else {}),
    }


def _refs(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "refs":
                yield from item
            else:
                yield from _refs(item)
    elif isinstance(value, list):
        for item in value:
            yield from _refs(item)


def _object_ids(relation):
    found = {relation["subject"]}
    for field in ("membership", "order", "inverter", "mppt", "terminal", "target"):
        item = relation.get(field)
        if not isinstance(item, dict):
            continue
        value = item.get("value")
        if isinstance(value, str):
            found.add(value)
        elif isinstance(value, list):
            found.update(value)
    for edge in relation.get("edges") or []:
        found.update((edge["from"], edge["to"]))
    return found


def fixture_drafts():
    full = json.loads((FIXTURE / "observations.json").read_text(encoding="utf-8"))
    full["computations"] = []
    full.pop("scripts", None)
    evidence = {row["id"]: row for row in full["evidence"]}
    units = {
        row["id"]: {evidence[ref]["unit_id"] for ref in _refs(row)}
        for row in full["relations"]
    }

    def for_unit(unit):
        relations = [row for row in full["relations"] if units[row["id"]] == {unit}]
        object_ids = set().union(*(_object_ids(row) for row in relations))
        selected_objects = [row for row in full["objects"] if row["id"] in object_ids]
        surveys = [row for row in full["survey"] if row["unit_id"] == unit]
        refs = set(_refs(relations)) | set(_refs(selected_objects)) | set(_refs(surveys))
        claims = [row for row in full["claims"] if {evidence[ref]["unit_id"] for ref in row["refs"]} == {unit}]
        gaps = [row for row in full["gaps"] if row["target"] in object_ids or row["target"] in {r["id"] for r in relations}]
        return {
            "schema": full["schema"],
            "inventory_id": full["inventory_id"],
            "parent": full["parent"],
            "survey": surveys,
            "evidence": [row for row in full["evidence"] if row["id"] in refs],
            "objects": selected_objects,
            "relations": relations,
            "claims": claims,
            "gaps": gaps,
            "computations": [],
        }

    return full, for_unit("U1"), for_unit("U2")


def conflict(report, code):
    matches = [row for row in report["conflicts"] if row["code"] == code]
    assert matches, report["conflicts"]
    return matches[0]


def test_merge_two_independent_page_drafts_is_commutative_and_validates_like_full():
    full, first, second = fixture_drafts()

    left = fact_merge.apply_merge(first, second)[0]
    right = fact_merge.apply_merge(second, first)[0]
    expected = facts.load(full)

    assert fact_merge.normalized(left) == fact_merge.normalized(expected)
    assert fact_merge.normalized(left) == fact_merge.normalized(right)
    assert facts.digest(left) == facts.digest(expected) == facts.digest(right)

    context = DrawingInventory.from_bytes((FIXTURE / "drawing.pdf").read_bytes())
    full_report = validate(json.dumps(full), context=context)
    left_report = validate(json.dumps(left.to_dict()), context=context)
    right_report = validate(json.dumps(right.to_dict()), context=context)
    assert full_report.facts_digest == facts.digest(left)
    assert left_report.blocking == full_report.blocking
    assert right_report.blocking == full_report.blocking
    for field in ("requirements", "issues", "checked", "not_checked"):
        assert asdict(left_report)[field] == asdict(full_report)[field]
        assert asdict(right_report)[field] == asdict(full_report)[field]


def test_repeated_merge_is_idempotent_and_preserves_stable_records():
    base = facts.load(draft_doc())
    incoming = facts.load(draft_doc())
    merged, first = fact_merge.apply_merge(base, incoming)
    before = merged.to_dict()

    again, second = fact_merge.apply_merge(merged, incoming)

    assert merged.to_dict() == before == again.to_dict()
    assert second["applicable"] is True
    assert second["counts"]["added"] == {"survey": 0, "evidence": 0, "objects": 0, "relations": 0, "claims": 0, "gaps": 0, "computations": 0}
    assert first["counts"]["identical"]["objects"] == len(base.to_dict()["objects"])
    assert len(again.to_dict()["objects"]) == len(base.to_dict()["objects"])
    assert len({row["id"] for row in again.to_dict()["evidence"]}) == len(again.to_dict()["evidence"])


def test_merge_rejects_stale_digest_inventory_mismatch_and_keeps_base_unchanged():
    base = facts.load(draft_doc())
    incoming = facts.load(draft_doc(second_series=True))
    before = base.to_dict()

    stale = fact_merge.preview_merge(base, incoming, expected_base_digest="0" * 64)
    assert stale["applicable"] is False
    assert conflict(stale, "BASE_DIGEST_MISMATCH")["fields"] == ["/base_digest"]
    with pytest.raises(fact_merge.StaleDraftError) as caught:
        fact_merge.apply_merge(base, incoming, expected_base_digest="0" * 64)
    assert caught.value.report["conflicts"]
    assert base.to_dict() == before

    other_inventory = incoming.to_dict()
    other_inventory["inventory_id"] = "inventory-2"
    mismatch = fact_merge.preview_merge(base, other_inventory)
    assert mismatch["applicable"] is False
    assert conflict(mismatch, "INVENTORY_MISMATCH")["fields"] == ["/inventory_id"]


def test_merge_returns_identity_candidates_and_preserves_cross_page_competition():
    first = draft_doc()
    second = draft_doc()
    first["objects"].append(
        {"id": "S-A", "kind": "string", "refs": ["E-WIRE"], "original_code": "9"}
    )
    second["evidence"].append(
        {"id": "E-OTHER", "unit_id": "U2", "bbox": [200, 0, 210, 10], "observation": "other page"}
    )
    second["objects"].append(
        {"id": "S-B", "kind": "string", "refs": ["E-OTHER"], "original_code": "9"}
    )
    merged, report = fact_merge.apply_merge(first, second)
    assert report["applicable"] is True
    assert {"S-A", "S-B"} <= {row["id"] for row in merged.to_dict()["objects"]}

    ambiguous_left = draft_doc()
    ambiguous_right = draft_doc()
    ambiguous_left["objects"] = ambiguous_left["objects"][:2]
    ambiguous_right["objects"] = ambiguous_right["objects"][:2]
    ambiguous_left["objects"].append(
        {"id": "S-ONE", "kind": "string", "refs": ["E-WIRE"], "original_code": "7"}
    )
    ambiguous_right["objects"].append(
        {"id": "S-TWO", "kind": "string", "refs": ["E-WIRE"], "original_code": "7"}
    )
    ambiguous_left["relations"] = []
    ambiguous_right["relations"] = []
    ambiguous = fact_merge.preview_merge(ambiguous_left, ambiguous_right)
    row = conflict(ambiguous, "OBJECT_IDENTITY_AMBIGUOUS")
    assert set(row["candidates"]) == {"S-ONE", "S-TWO"}
    assert row["paths"] == ["/objects/S-TWO"]

    same_id_left = draft_doc()
    same_id_right = deepcopy(same_id_left)
    same_id_right["evidence"].append(
        {"id": "E-ELSEWHERE", "unit_id": "U2", "bbox": [300, 0, 310, 10], "observation": "same code elsewhere"}
    )
    next(row for row in same_id_right["objects"] if row["id"] == "S1")["refs"] = ["E-ELSEWHERE"]
    identity = fact_merge.preview_merge(same_id_left, same_id_right)
    row = conflict(identity, "OBJECT_ID_CONFLICT")
    assert row["id"] == "S1"
    assert "/objects/S1" in row["paths"]

    module_left = draft_doc()
    module_right = deepcopy(module_left)
    module_right["evidence"][0]["id"] = "E-M1-U2"
    module_right["evidence"][0]["unit_id"] = "U2"
    next(row for row in module_right["objects"] if row["id"] == "M1")["refs"] = ["E-M1-U2"]
    module_identity = fact_merge.preview_merge(module_left, module_right)
    row = conflict(module_identity, "OBJECT_ID_CONFLICT")
    assert row["id"] == "M1"


def test_opposite_direction_and_missing_page_are_reported_without_false_completion():
    base = draft_doc()
    incoming = draft_doc()
    next(row for row in incoming["relations"] if row["id"] == "R1")["membership"]["value"] = ["M2", "M1"]
    next(row for row in incoming["relations"] if row["id"] == "R1")["order"]["value"] = ["M2", "M1"]

    preview = fact_merge.preview_merge(base, incoming, expected_units=["U1", "U2"])

    assert preview["applicable"] is False
    row = conflict(preview, "RELATION_FIELD_CONFLICT")
    assert row["id"] == "R1"
    assert row["field"] == "order"
    assert row["paths"] == ["/relations/R1/order"]
    assert row["base"]["value"] == ["M1", "M2"]
    assert row["incoming"]["value"] == ["M2", "M1"]
    assert not any(item["field"] == "membership" for item in preview["conflicts"])
    assert preview["coverage"] == {
        "expected": ["U1", "U2"],
        "covered": ["U1"],
        "missing": ["U2"],
        "complete": False,
    }


def test_merge_invalidates_only_changed_proofs_and_keeps_unaffected_field_sources():
    computations = [
        computation("C-order1", ["/relations/R1/order"]),
        computation("C-membership1", ["/relations/R1/membership"]),
        computation("C-order2", ["/relations/R2/order"]),
    ]
    base = draft_doc(second_series=True, computations=computations)
    incoming = deepcopy(base)
    incoming["evidence"].append(
        {"id": "E-WIRE-2", "unit_id": "U1", "bbox": [0, 20, 50, 31], "seqnos": [9], "observation": "second route check"}
    )
    next(row for row in incoming["relations"] if row["id"] == "R1")["order"]["refs"] = ["E-WIRE-2"]

    merged, report = fact_merge.apply_merge(base, incoming)

    r1 = next(row for row in merged.to_dict()["relations"] if row["id"] == "R1")
    assert r1["order"]["refs"] == ["E-WIRE", "E-WIRE-2"]
    assert [row["id"] for row in merged.to_dict()["computations"]] == ["C-membership1", "C-order2"]
    invalidated = {row["id"]: row for row in report["proofs"]["invalidated"]}
    assert set(invalidated) == {"C-order1"}
    assert invalidated["C-order1"]["fact_paths"] == ["/relations/R1/order"]
    assert set(report["proofs"]["valid"]) == {"C-membership1", "C-order2"}


def test_revision_preview_is_pure_and_apply_is_digest_guarded():
    draft = facts.load(
        draft_doc(computations=[computation("C-order1", ["/relations/R1/order"])])
    )
    operations = [
        {
            "op": "replace_field",
            "relation": "C1",
            "field": "connection_order",
            "value": 2,
            "direction": "端子递增",
            "refs": ["E-ACCESS"],
            "basis": "重新核对物理端子",
            "method": "observed",
        },
        {
            "op": "replace_field",
            "relation": "R1",
            "field": "order",
            "value": ["M2", "M1"],
            "refs": ["E-WIRE"],
            "basis": "反向复核",
        },
        {
            "op": "update_evidence",
            "id": "E-WIRE",
            "bbox": [0, 20, 50, 31],
            "observation": "复核后的走线框",
        },
    ]
    before = draft.to_dict()
    base_digest = facts.digest(draft)

    preview = fact_merge.preview_revision(draft, operations)

    assert preview["applicable"] is True
    assert preview["base_digest"] == base_digest
    assert draft.to_dict() == before
    assert preview["changes"]["order"]["changed"][0]["relation"] == "R1"
    assert preview["changes"]["access"]["changed"][0]["fields"] == ["connection_order"]
    assert preview["changes"]["evidence"]["changed"][0]["id"] == "E-WIRE"
    assert preview["proofs"]["invalidated"][0]["id"] == "C-order1"

    applied, report = fact_merge.apply_revision(draft, operations, expected_digest=base_digest)
    assert draft.to_dict() == before
    assert report["result_digest"] == facts.digest(applied)
    assert next(row for row in applied.to_dict()["relations"] if row["id"] == "R1")["order"]["value"] == ["M2", "M1"]
    assert applied.to_dict()["computations"] == []

    with pytest.raises(fact_merge.StaleDraftError) as caught:
        fact_merge.apply_revision(draft, operations, expected_digest="0" * 64)
    assert caught.value.report["base_digest"] == base_digest
    assert draft.to_dict() == before


def test_batch_revision_failure_rolls_back_and_groups_locatable_errors():
    draft = facts.load(draft_doc())
    before = draft.to_dict()
    operations = [
        {"op": "replace_field", "relation": "R1", "field": "order", "value": ["M2", "M1"], "refs": ["E-WIRE"]},
        {"op": "replace_field", "relation": "C1", "field": "inverter", "value": "M1", "refs": ["E-ACCESS"]},
        {"op": "replace_field", "relation": "C1", "field": "terminal", "refs": ["MISSING-EVIDENCE"]},
    ]

    preview = fact_merge.preview_revision(draft, operations)

    assert preview["applicable"] is False
    assert draft.to_dict() == before
    assert [(row["operation"], row["code"]) for row in preview["errors"]] == [
        (1, "INVALID_TARGET"),
        (2, "UNKNOWN_EVIDENCE"),
    ]
    clusters = preview["diagnostics"]["clusters"]
    assert {row["reason"] for row in clusters} == {"INVALID_TARGET", "UNKNOWN_EVIDENCE"}
    assert all(row["relation_type"] == "string_connections" for row in clusters)
    assert all(row["relation_id"] == "C1" for row in clusters)

    with pytest.raises(fact_merge.RevisionError) as caught:
        fact_merge.apply_revision(draft, operations)
    assert caught.value.report["errors"]
    assert draft.to_dict() == before


def test_unresolved_gap_semantics_and_membership_change_do_not_inflate_progress():
    draft = facts.load(
        draft_doc(
            computations=[
                computation("C-order1", ["/relations/R1/order"]),
                computation("C-membership1", ["/relations/R1/membership"]),
            ]
        )
    )
    operations = [
        {
            "op": "set_unresolved",
            "relation": "C1",
            "field": "terminal",
            "refs": ["E-ACCESS"],
            "basis": "接入表端子栏不可辨",
            "gap": {
                "candidates": ["T1"],
                "refs": ["E-ACCESS"],
                "attempts": ["复查接入表原图"],
                "reason": "端子标记被遮挡",
            },
        },
        {
            "op": "replace_field",
            "relation": "R1",
            "field": "membership",
            "value": ["M1"],
            "refs": ["E-M1"],
            "basis": "复核后仅保留可证成员",
        },
        {
            "op": "replace_gap",
            "target": "R1",
            "field": "order",
            "candidates": ["M1"],
            "refs": ["E-WIRE"],
            "attempts": ["重新检查端点极性"],
            "reason": "成员变化后顺序失去证明",
        },
    ]

    applied, report = fact_merge.apply_revision(draft, operations)

    relations = {row["id"]: row for row in applied.to_dict()["relations"]}
    assert relations["R1"]["order"]["value"] is None
    assert relations["R1"]["order"]["status"] == "unresolved"
    assert relations["R1"]["edges"] == []
    assert relations["C1"]["terminal"]["value"] is None
    assert {(row["target"], row["field"]) for row in applied.to_dict()["gaps"]} == {
        ("C1", "terminal"),
        ("R1", "order"),
    }
    assert report["progress"]["after"]["confirmed"] < report["progress"]["before"]["confirmed"]
    assert report["progress"]["after"]["unresolved"] > report["progress"]["before"]["unresolved"]
    assert {row["id"] for row in report["proofs"]["invalidated"]} == {"C-order1", "C-membership1"}

    removal = fact_merge.preview_revision(
        applied, [{"op": "remove_gap", "target": "R1", "field": "order"}]
    )
    assert removal["applicable"] is False
    assert any(row["code"] == "MISSING_GAP" for row in removal["errors"])


def test_revision_rejects_access_occupancy_conflict_and_rolls_back():
    draft = facts.load(draft_doc(second_connection=True))
    before = draft.to_dict()

    position = fact_merge.preview_revision(
        draft,
        [{"op": "replace_field", "relation": "C2", "field": "connection_order", "value": 1, "direction": "端子递增"}],
    )
    assert position["applicable"] is False
    assert conflict(position, "DUPLICATE_CONNECTION_ORDER")["subjects"] == ["S1", "S2"]

    terminal = fact_merge.preview_revision(
        draft,
        [{"op": "replace_field", "relation": "C2", "field": "terminal", "value": "T1"}],
    )
    assert terminal["applicable"] is False
    assert conflict(terminal, "TERMINAL_OCCUPIED")["subjects"] == ["S1", "S2"]

    with pytest.raises(fact_merge.RevisionError):
        fact_merge.apply_revision(
            draft,
            [{"op": "replace_field", "relation": "C2", "field": "terminal", "value": "T1"}],
        )
    assert draft.to_dict() == before


def test_revision_preview_reports_resolved_conflict_and_gap_changes():
    conflict_doc = draft_doc(second_connection=True)
    c2 = next(row for row in conflict_doc["relations"] if row["id"] == "C2")
    c2["terminal"] = judgment("T1", ["E-ACCESS"])
    draft = facts.load(conflict_doc)
    operation = {
        "op": "set_unresolved",
        "relation": "C2",
        "field": "terminal",
        "refs": ["E-ACCESS"],
        "basis": "端子标注不清",
        "gap": {
            "candidates": ["T2"],
            "refs": ["E-ACCESS"],
            "attempts": ["复查接入表端子号"],
            "reason": "端子标记被遮挡",
        },
    }

    preview = fact_merge.preview_revision(draft, [operation])

    assert preview["applicable"] is True
    assert [row["code"] for row in preview["conflicts_removed"]] == ["TERMINAL_OCCUPIED"]
    assert "/relations/C2/terminal" in preview["field_changes"]
    assert "/gaps/C2/terminal" in preview["field_changes"]


def test_diagnostics_recovers_relation_context_from_unparseable_document():
    raw = {
        "schema": "drawing-facts/2",
        "inventory_id": "inventory-1",
        "parent": None,
        "survey": [],
        "evidence": [{"id": "E1", "unit_id": "U1", "bbox": [0, 0, 10, 10], "observation": "obs"}],
        "objects": [{"id": "S1", "kind": "string", "refs": ["E1"]}],
        "relations": [
            {"id": "R1", "kind": "series", "subject": "S1", "order": {"value": "bad"}},
            {"id": "C1", "kind": "string_connections", "subject": "S1", "connection_order": {"refs": ["E1"]}},
        ],
        "claims": [],
        "gaps": [],
        "computations": [],
    }
    issues = [
        {
            "issue_id": "order-1",
            "code": "INVALID_FACTS",
            "severity": "blocking",
            "fields": ["/relations/0/order"],
            "refs": ["E1"],
            "reason": "Input should be a valid dictionary",
            "expected": {"status": "confirmed|unresolved", "value": "array"},
        },
        {
            "issue_id": "order-2",
            "code": "INVALID_FACTS",
            "severity": "blocking",
            "fields": ["/relations/0/order/value"],
            "refs": ["E1"],
            "reason": "Input should be a valid list",
        },
        {
            "issue_id": "position-1",
            "code": "INVALID_FACTS",
            "severity": "blocking",
            "fields": ["/relations/1/connection_order/refs"],
            "refs": ["E1"],
            "reason": "Field required",
        },
        {
            "issue_id": "raw-ref",
            "code": "INVALID_FACTS",
            "severity": "blocking",
            "fields": ["/unrecoverable/9"],
            "reason": "Unknown structure",
        },
    ]
    report = {"issues": issues, "blocking": [row["code"] for row in issues], "not_checked": []}

    result = facts.diagnostics(report, doc=raw, limit=1)

    assert result["issues"] == issues
    assert len(result["issues"]) == 4
    clusters = result["clusters"]
    order_cluster = next(
        row for row in clusters
        if row["relation_type"] == "series" and row["field"] == "order"
    )
    assert order_cluster["relation_id"] == "R1"
    assert order_cluster["subject"] == "S1"
    assert order_cluster["sample_issues"] == [issues[0]]
    assert order_cluster["locations"] == [{"unit_id": "U1", "bbox": [0, 0, 10, 10]}]
    assert order_cluster["expected_structure"] == [{"status": "confirmed|unresolved", "value": "array"}]

    position_cluster = next(
        row for row in clusters
        if row["relation_type"] == "string_connections" and row["field"] == "connection_order.refs"
    )
    assert position_cluster["relation_id"] == "C1"
    assert position_cluster["subject"] == "S1"
    raw_cluster = next(row for row in clusters if row["reason"] == "INVALID_FACTS" and row["relation_type"] is None)
    assert raw_cluster["pointers"] == ["/unrecoverable/9"]
    assert raw_cluster["location_recovered"] is False


def test_new_draft_omits_empty_scripts_and_passes_contract_validation():
    context = DrawingInventory.from_bytes((FIXTURE / "drawing.pdf").read_bytes())
    draft = facts.new({"inventory_id": context.inventory_id, "units": []})

    assert "scripts" not in draft.to_dict()
    report = validate(json.dumps(draft.to_dict()), context=context)
    assert "INVALID_FACTS" not in report.blocking
    assert report.facts_digest == facts.digest(draft)
