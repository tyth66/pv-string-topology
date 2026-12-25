import json
from copy import deepcopy
from pathlib import Path
import subprocess
import sys


def judgment(value, refs):
    return {
        "value": value,
        "status": "confirmed" if value is not None else "unresolved",
        "refs": refs,
        "basis": "按原图核对" if value is not None else "证据不足",
    }


def module(identifier, left):
    return {
        "id": identifier,
        "kind": "module",
        "refs": [f"e-{identifier}"],
        "polygon": [[left, 0], [left + 10, 0], [left + 10, 10], [left, 10]],
    }


def facts_doc():
    objects = [
        module("M1", 0),
        module("M2", 20),
        module("M3", 40),
        {"id": "S1", "kind": "string", "refs": ["wire1"]},
        {"id": "S2", "kind": "string", "refs": ["wire2"]},
    ]
    evidence = [
        {"id": "page", "unit_id": "U1", "bbox": [0, 0, 100, 100], "observation": "整页"},
        {"id": "e-M1", "unit_id": "U1", "bbox": [0, 0, 10, 10], "seqnos": [1], "observation": "M1"},
        {"id": "e-M2", "unit_id": "U1", "bbox": [20, 0, 30, 10], "seqnos": [2], "observation": "M2"},
        {"id": "e-M3", "unit_id": "U1", "bbox": [40, 0, 50, 10], "seqnos": [3], "observation": "M3"},
        {"id": "wire1", "unit_id": "U1", "bbox": [0, 5, 30, 5], "seqnos": [4], "observation": "S1"},
        {"id": "sig1", "unit_id": "U1", "bbox": [0, 20, 30, 20], "seqnos": [5], "observation": "S1 极性"},
        {"id": "wire2", "unit_id": "U1", "bbox": [30, 5, 50, 5], "seqnos": [6], "observation": "S2"},
    ]
    return {
        "schema": "drawing-facts/1",
        "inventory_id": "inventory-1",
        "parent": None,
        "survey": [{"unit_id": "U1", "roles": ["wiring"], "decision": "extract",
                    "basis": "接线图", "refs": ["page"]}],
        "evidence": evidence,
        "objects": objects,
        "relations": [
            {
                "id": "R1", "kind": "series", "subject": "S1",
                "membership": judgment(["M1", "M2"], ["e-M1", "e-M2", "wire1"]),
                "order": judgment(["M1", "M2"], ["wire1", "sig1"]),
                "edges": [{"from": "M1", "to": "M2", "refs": ["wire1"]}],
            },
            {
                "id": "R2", "kind": "series", "subject": "S2",
                "membership": judgment(["M3"], ["e-M3", "wire2"]),
                "order": judgment(["M3"], ["wire2"]),
                "edges": [],
            },
        ],
        "claims": [],
        "gaps": [],
        "computations": [
            {
                "id": "order-computation", "source": "program", "archive": "scripts",
                "argv": ["python", "solve.py"], "lock": "sandbox", "inputs": ["drawing.pdf"],
                "outputs": ["computed.json"], "fact_paths": ["/relations/R1/order"],
            }
        ],
        "scripts": ["solve.py"],
    }


def write_facts(path: Path, doc: dict) -> Path:
    path.write_text(json.dumps(doc, ensure_ascii=False))
    return path


def issue_codes(issues):
    return {issue["code"] for issue in issues}


def test_import_does_not_load_workflow():
    command = [
        sys.executable,
        "-c",
        "import sys; sys.modules['pydantic'] = None; from pv_topology.engineering import facts; "
        "assert not any(name.startswith(('pv_topology.workflow', 'pv_topology.contracts')) for name in sys.modules)",
    ]
    result = subprocess.run(command, cwd=Path(__file__).parents[1], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_load_copy_and_save_are_independent(tmp_path):
    from pv_topology.engineering import facts

    source = write_facts(tmp_path / "facts.json", facts_doc())
    draft = facts.load(source)
    trial = draft.copy()
    trial.series("S1").replace_order(["M2", "M1"], refs=["wire1"])

    assert draft.to_dict()["relations"][0]["order"]["value"] == ["M1", "M2"]
    assert trial.to_dict()["relations"][0]["order"]["value"] == ["M2", "M1"]
    target = tmp_path / "trial.json"
    trial.save(target)
    assert facts.load(target).to_dict() == trial.to_dict()


def test_replace_order_invalidates_proof_and_reports_lost_evidence():
    from pv_topology.engineering import facts

    draft = facts.load(facts_doc())
    trial = draft.copy()
    result = facts.replace_order(trial, "S1", ["M2", "M1"], refs=["wire1"])

    assert result is trial
    series = trial.to_dict()["relations"][0]
    assert series["order"]["value"] == ["M2", "M1"]
    assert series["order"]["status"] == "confirmed"
    assert series["edges"] == [{"from": "M2", "to": "M1", "refs": ["wire1"]}]
    assert trial.to_dict()["computations"] == []

    changes = facts.diff(draft, trial)
    assert changes["order"]["changed"][0]["subject"] == "S1"
    assert changes["edges"]["changed"][0]["subject"] == "S1"
    assert changes["evidence"]["lost"] == ["sig1"]
    assert changes["proof"]["invalidated"][0]["id"] == "order-computation"
    assert changes["affected"]["series"] == ["S1"]
    assert draft.to_dict()["computations"][0]["id"] == "order-computation"


def test_unique_geometry_rename_maps_identity_without_false_order_change():
    from pv_topology.engineering import facts

    before = facts.load(facts_doc())
    changed = deepcopy(facts_doc())
    for obj in changed["objects"]:
        if obj["id"] == "M1":
            obj["id"] = "M1-renamed"
            obj["refs"] = ["e-M1"]
    for relation in changed["relations"]:
        if relation["id"] == "R1":
            relation["membership"]["value"] = ["M1-renamed", "M2"]
            relation["order"]["value"] = ["M1-renamed", "M2"]
            relation["edges"][0]["from"] = "M1-renamed"
    after = facts.load(changed)

    changes = facts.diff(before, after)
    assert changes["objects"]["renamed"] == [
        {"kind": "module", "from": "M1", "to": "M1-renamed", "basis": "unique_geometry"}
    ]
    assert changes["objects"]["incomparable"] == []
    assert changes["ownership"]["moved"] == []
    assert changes["order"]["changed"] == []
    assert changes["edges"]["changed"] == []


def test_unmatched_identity_without_unique_geometry_is_incomparable():
    from pv_topology.engineering import facts

    before_doc = facts_doc()
    before_doc["objects"] = [obj for obj in before_doc["objects"] if obj["id"] not in {"M1", "M3"}]
    before_doc["relations"][0]["membership"]["value"] = ["M2"]
    before_doc["relations"][0]["order"]["value"] = ["M2"]
    before_doc["relations"][0]["edges"] = []
    after_doc = deepcopy(before_doc)
    after_doc["objects"] = [
        obj for obj in after_doc["objects"] if obj["kind"] != "module"
    ] + [module("N1", 70), module("N2", 90)]

    changes = facts.diff(facts.load(before_doc), facts.load(after_doc))
    assert changes["objects"]["renamed"] == []
    assert changes["objects"]["incomparable"] == [
        {"kind": "module", "before": ["M2"], "after": ["N1", "N2"],
         "reason": "no unique geometry match"}
    ]


def test_confirmed_judgment_degraded_to_unresolved_is_reported_and_checked():
    from pv_topology.engineering import facts

    draft = facts.load(facts_doc())
    trial = draft.copy()
    trial.series("S1").replace_order(None, refs=["wire1"], basis="方向无法确认")

    changes = facts.diff(draft, trial)
    assert changes["unresolved"]["degraded"] == [
        {"relation": "R1", "subject": "S1", "field": "order",
         "from": "confirmed", "to": "unresolved"}
    ]
    server_issue = {"issue_id": "server-gap", "code": "MISSING_GAP", "severity": "blocking",
                    "targets": ["R1", "order"], "fields": ["/relations/0/order"]}
    local = facts.local_validate(trial, previous=draft, issues=[server_issue])
    assert local["issues"] == [server_issue]


def test_membership_revision_reports_owner_order_and_neighbor_impact():
    from pv_topology.engineering import facts

    doc = facts_doc()
    doc["relations"][0]["membership"]["value"] = ["M1", "M2"]
    doc["relations"][1]["membership"]["value"] = ["M3", "M2"]
    draft = facts.load(doc)
    trial = draft.copy()
    trial.series("S1").replace_membership(["M1"], refs=["e-M1", "wire1"])

    changes = facts.diff(draft, trial)
    assert changes["ownership"]["moved"] == [
        {"object": "M2", "from": ["S1", "S2"], "to": ["S2"]}
    ]
    assert changes["unresolved"]["degraded"][0]["field"] == "order"
    assert changes["affected"]["strings"] == ["S1", "S2"]
    assert changes["affected"]["neighbors"] == ["S2"]
    local = facts.local_validate(trial, previous=draft)
    assert "MODULE_MULTIPLE_MEMBERSHIP" not in issue_codes(local["issues"])


def test_local_validate_filters_full_station_issues_by_affected_scope():
    from pv_topology.engineering import facts

    doc = facts_doc()
    doc["relations"][0]["membership"]["value"] = ["M1", "M2"]
    doc["relations"][1]["membership"]["value"] = ["M3", "M2"]
    full_issues = [
        {
            "issue_id": "duplicate-m2", "code": "MODULE_MULTIPLE_MEMBERSHIP",
            "severity": "blocking", "targets": ["M2", "S1", "S2"],
            "fields": ["/relations/0/membership", "/relations/1/membership"],
            "refs": ["e-M2"],
        },
        {
            "issue_id": "unrelated", "code": "MISSING_SURVEY", "severity": "blocking",
            "targets": ["U9"], "fields": ["/survey"],
        },
    ]
    draft = facts.load(doc)
    trial = draft.copy()
    trial.series("S1").replace_order(["M2", "M1"], refs=["wire1"])

    local = facts.local_validate(trial, previous=draft, issues=full_issues)
    assert [issue["issue_id"] for issue in local["issues"]] == ["duplicate-m2"]
    assert local["issues"][0] is full_issues[0]


def test_local_validate_detects_cross_series_duplicate_without_full_issues():
    from pv_topology.engineering import facts

    doc = facts_doc()
    doc["relations"][1]["membership"]["value"] = ["M3"]
    draft = facts.load(doc)
    trial = draft.copy()
    trial.series("S2").replace_membership(["M3", "M2"], refs=["e-M3", "e-M2", "wire2"])

    local = facts.local_validate(trial, previous=draft)
    duplicate, = [i for i in local["issues"] if i["code"] == "MODULE_MULTIPLE_MEMBERSHIP"]
    assert duplicate["targets"] == ["M2", "S1", "S2"]
    assert duplicate["fields"] == ["/relations/R1/membership", "/relations/R2/membership"]

