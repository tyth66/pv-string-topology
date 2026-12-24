"""Cross-page inventory may identify an inverter without adopting its disputed paths."""
import asyncio
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pymupdf = pytest.importorskip("pymupdf")
pytest.importorskip("opensandbox")

from pv_agent import pi_association
from pv_agent.association_review import ReviewIncomplete
from pv_agent.settings import AgentSettings
from pv_topology.contracts.association import associate, project
from pv_topology.contracts.device_snapshot import read_devices
from test_association import drawing, inverter
from test_device_snapshot import _payload


@pytest.fixture
def case(monkeypatch):
    from pv_topology.tools import plan_evidence

    snapshot, _ = drawing({"N01": [["N01-1", "N01-2", "N01-3"]]}, access=False)
    with pymupdf.open() as doc:
        doc.new_page()
        doc.new_page()
        pdf = doc.tobytes()
    evidence = snapshot.evidence
    evidence["sources"] = [dict(uid="file", sha256=sha256(pdf).hexdigest())]
    evidence["units"] = [dict(uid=k, kind="pdf_page", source_uid="file", page=n, layout=None,
                              decision="extract" if n == 1 else "reference")
                         for n, k in enumerate(("wire", "overview"), 1)]
    box = [10, 10, 20, 20]
    evidence["evidence"][0].update(unit_uid="wire", bbox=box)
    evidence["evidence"].append(dict(uid="ref", unit_uid="overview", bbox=box))
    snapshot.topology["inverters"][0]["access_diagram"] = {"status": "absent"}
    snapshot.topology["inverters"][0]["evidence_uids"].append("ref")
    links = snapshot.topology["relations"]["string_connections"]
    for n, row in enumerate(snapshot.topology["relations"]["series"], 1):
        evidence["evidence"][n].update(unit_uid="wire", seqnos=[n], bbox=[10*n, 30, 10*n+5, 35])
        row.update(label_binding_status="supported", membership_reverse_status="supported")
        links[n-1]["inverter"].update(basis="cross_page_inverter_legend", observed_code="N01")
    links[-1]["inverter"].update(status="unresolved", target_uid=None, candidates=["N01"], basis="colour conflict")
    inventory = [inverter("1号逆变器", [[1, -2, 3, 4]]), inverter("2号逆变器", [[1, 2, 3]])]
    devices = read_devices(_payload(inventory), "819")
    mapping = associate(snapshot, devices, drawing_version="v")
    assert mapping["summary"]["confirmed_strings"] == 0
    marks = [dict(code="N01", bbox=box, fill=[0, 1, 0])]
    labels = [dict(code=f"N01-{n}", seqnos=[n], bbox=evidence["evidence"][n]["bbox"]) for n in (1, 2, 3)]
    monkeypatch.setattr(plan_evidence, "boxed_groups", lambda paths: iter(marks))
    monkeypatch.setattr(plan_evidence, "original_labels", lambda page: iter(labels))
    return SimpleNamespace(snapshot=snapshot, original_files={"main.pdf": pdf}, mapping=mapping,
                           devices=devices, drawing_version="v", run_id="run", review_checkpoint={},
                           labels=labels, marks=marks, save_review=Mock(), save_experiment=Mock(return_value={}))


def test_pi_only_selects_verified_original_frames(case, monkeypatch):
    async def experiment(source, output, prompt, settings, *, references, validate_candidate, tools, progress, resume_from):
        item, = json.loads(references["case"][1])["plan_candidates"]
        locator = item["locator"]
        assert item["code"] == "N01" and item["labels"] == 3
        assert set(locator.values()) == {"N01", "ref"}
        for bad in ([dict(locator, device_id="2号逆变器")], [locator, locator], [dict(locator, wiring="ref")], None):
            with pytest.raises(ValueError, match="plan"):
                validate_candidate({"models": [], "plans": bad})
        note = validate_candidate({"plans": []})
        assert "N01" in note and "N01-3" in note and "逆变器身份" in note
        assert validate_candidate({"plans": [locator]}) is None
        case_data = json.loads(references["case"][1])
        spec = case_data["evidence_types"]["plans"]
        assert case_data[spec["targets"]] == [item]
        assert spec["locator"] == "locator"
        assert "inverter_scopes" not in references["case"][1].decode()
        return {"model_calls": 1}

    monkeypatch.setattr(pi_association, "run_experiment", experiment)
    settings = AgentSettings(_env_file=None)
    findings = asyncio.run(pi_association.investigate(case, settings))
    mapping = associate(case.snapshot, case.devices, drawing_version="v", observations=findings)
    assert mapping["inverters"]["N01"]["device_inverter_id"] == "1号逆变器"
    assert mapping["summary"]["confirmed_strings"] == 2
    assert mapping["strings"]["N01-2"]["stringNo"] == 3
    assert mapping["strings"]["N01-3"]["status"] == "candidate"
    assert mapping["strings"]["N01-3"]["module_uids"] is None
    project(mapping, case.snapshot, case.devices)
    case.review_checkpoint = case.save_review.call_args.args[0]
    assert asyncio.run(pi_association.investigate(case, settings)) == findings
    case.save_experiment.assert_called_once()
    state = case.review_checkpoint
    case.review_checkpoint = dict(state, plans=[])
    with pytest.raises(ReviewIncomplete, match="checkpoint"):
        asyncio.run(pi_association.investigate(case, settings))
    case.review_checkpoint = state
    case.labels.pop()
    with pytest.raises(ReviewIncomplete, match="plan"):
        asyncio.run(pi_association.investigate(case, settings))


@pytest.mark.parametrize("change", [
    "duplicate", "wrong_path", "ambiguous", "missing", "idle", "other_parent", "frame",
    "duplicate_active", "same_number", "pending_access", "unverified_path", "wrong_page", "wrong_code",
])
def test_incomplete_or_ambiguous_plans_are_not_offered(case, change):
    if change == "duplicate":
        case.labels.append(case.labels[0])
    elif change == "wrong_path":
        case.labels[0]["seqnos"] = [2]
    elif change == "ambiguous":
        case.marks.append(case.marks[0])
    elif change == "missing":
        case.labels.pop()
    elif change == "idle":
        case.devices.inverters[0]["mppts"][0]["strings"][0]["isMain"] = False
    elif change == "other_parent":
        case.snapshot.topology["relations"]["string_connections"][-1]["inverter"]["candidates"].append("N02")
    elif change == "duplicate_active":
        case.devices.inverters[0]["mppts"][0]["strings"][2]["stringNo"] = 1
    elif change == "same_number":
        case.devices.inverters[1]["name"] = "01号逆变器"
    elif change == "pending_access":
        case.snapshot.topology["inverters"][0]["access_diagram"]["status"] = "pending"
    elif change == "unverified_path":
        case.snapshot.topology["relations"]["series"][0]["membership_reverse_status"] = "insufficient"
    elif change == "wrong_page":
        case.snapshot.evidence["units"][1]["page"] = 1
    elif change == "wrong_code":
        case.labels[-1]["code"] = "N01-4"
    elif change == "frame":
        case.marks[0]["bbox"] = [0, 1, 2, 3]
    assert not json.loads(pi_association._inputs(case)[2]["case"][1])["plan_candidates"]
