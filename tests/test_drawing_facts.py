"""The autonomous submission path must work without planning or extracting regions."""
from copy import deepcopy
import json
from pathlib import Path
import re
import subprocess
import sys

import pymupdf
import pytest

from test_minimal_pipeline import two_page_pdf, wiring_pdf
from pv_topology.contracts.facts import parse_facts
from pv_topology.workflow.fact_validation import DrawingInventory, validate
from pv_topology.workspace.fact_sources import observe_drawing, review_sources
from pv_agent.fact_baseline import freeze_baseline


def judgment(value, *refs):
    return dict(value=value, status="confirmed" if value is not None else "unresolved",
                refs=list(refs), basis="按原图接线核对" if value is not None else "全页未见接入表")


def read_drawing(path, inventory_id):
    with pymupdf.open(path) as pdf:
        page = pdf[0]
        words, = [word for word in page.get_text("words") if "(" in word[4]]
        code, count = words[4].rstrip(")").split("(")
        first, second, wire = page.get_drawings()
        evidence = [dict(id="page", unit_id="U1", bbox=list(page.rect), observation="全页")]
        objects = []
        for i, item in enumerate((first, second), 1):
            rect = item["rect"]
            evidence.append(dict(id=f"E{i}", unit_id="U1", bbox=list(rect),
                                 seqnos=[item["seqno"]], observation="组件轮廓"))
            objects.append(dict(id=f"M{i}", kind="module", refs=[f"E{i}"],
                                polygon=[list(p) for p in (rect.tl, rect.tr, rect.br, rect.bl)]))
        evidence.append(dict(id="path", unit_id="U1", bbox=[24, 31, 85, 51],
                             seqnos=[wire["seqno"]], observation=words[4]))
        objects.append(dict(id="S1", kind="string", refs=["path"], original_code=code,
                            declared_module_count=int(count)))
        _, start, end = wire["items"][0]
        assert start.x < first["rect"].x0 < second["rect"].x0 < end.x
    return dict(schema="drawing-facts/1", inventory_id=inventory_id, parent=None,
                survey=[dict(unit_id="U1", roles=["wiring"], decision="extract", basis="接线", refs=["page"])],
                evidence=evidence, objects=objects, claims=[], gaps=[], computations=[],
                relations=[dict(id="R1", subject="S1", kind="series",
                                membership=judgment(["M1", "M2"], "E1", "E2", "path"),
                                order=judgment(["M1", "M2"], "path"),
                                edges=[{"from": "M1", "to": "M2", "refs": ["path"]}])])


def explain_access(doc):
    doc["claims"].append(dict(field="access_diagram", value="absent", refs=["page"], basis="已查全页"))
    row = dict(id="R2", kind="string_connections", subject="S1")
    for field in ("inverter", "mppt", "terminal"):
        row[field] = judgment(None, "page")
        doc["gaps"].append(dict(target="R2", field=field, refs=["page"], attempts=["追踪接线至两端"],
                                candidates=[], reason="无接入表或端子标号，无法列出候选"))
    doc["relations"].append(row)


@pytest.fixture
def drawing(tmp_path):
    path = tmp_path / "drawing.pdf"
    wiring_pdf(path)
    inventory = DrawingInventory.from_bytes(path.read_bytes())
    return inventory, read_drawing(path, inventory.inventory_id)


def check(inventory, doc, scope=None):
    return validate(json.dumps(doc), context=inventory, scope=scope)


def original_review(root, inventory, doc, task_id, basis="原图核对", *, replay_id=None):
    view, _ = observe_drawing(root, inventory, task_id, "U1")
    result = review_sources(root, inventory, json.dumps(doc), task_id=task_id, view_ids=[view["view_id"]],
                            facts_digest=check(inventory, doc).facts_digest, basis=basis, replay_id=replay_id)
    return root / "fact-reviews" / (result["review_id"] + ".json")


def codes(report):
    return {issue["code"] for issue in report.issues if issue["severity"] == "blocking"}


def test_independent_pdf_baseline_without_engine(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("autonomous facts must not invoke the extraction engine")

    for name in ("tools.planning.prepare_plan", "tools.regions.measure_regions", "tools.station.merge_wiring",
                 "tools.station.match_access", "contracts.station.compile_station"):
        monkeypatch.setattr("pv_topology." + name, forbidden)
    path = tmp_path / "drawing.pdf"
    wiring_pdf(path)
    inventory = DrawingInventory.from_bytes(path.read_bytes())
    doc = read_drawing(path, inventory.inventory_id)
    local = check(inventory, doc, "R1")
    assert not codes(local) and "station_coverage" in local.not_checked
    assert "MISSING_STRING_CONNECTIONS" in codes(check(inventory, doc))
    location = tmp_path / "trusted" / "baseline.json"
    with pytest.raises(ValueError, match="MISSING_STRING_CONNECTIONS"):
        freeze_baseline(location, json.dumps(doc), context=inventory, task_id="station1", review=None)
    assert not location.exists()

    explain_access(doc)
    full = check(inventory, doc)
    assert not codes(full) and len(full.issues) == 3
    assert all(issue["severity"] == "unresolved" for issue in full.issues)
    review = original_review(tmp_path, inventory, doc, "station1")
    receipt = freeze_baseline(location, json.dumps(doc), context=inventory, task_id="station1", review=review)
    assert receipt["inventory_id"] == inventory.inventory_id
    assert json.loads(location.read_text())["facts"]["gaps"] == doc["gaps"]
    doc["objects"].reverse()
    doc["relations"][0]["membership"]["value"].reverse()
    assert freeze_baseline(location, json.dumps(doc), context=inventory, task_id="station1", review=review) == receipt
    doc["relations"][0]["order"]["basis"] = "新的极性观察"
    with pytest.raises(ValueError, match="SOURCE_REVIEW"):
        freeze_baseline(location, json.dumps(doc), context=inventory, task_id="station1", review=review)
    other = original_review(tmp_path, inventory, doc, "station1", "new-observation")
    with pytest.raises(ValueError, match="BASELINE_CONFLICT"):
        freeze_baseline(location, json.dumps(doc), context=inventory, task_id="station1", review=other)
    assert json.loads(location.read_text())["receipt"] == receipt


def test_competing_owner_visible_during_local_check(drawing):
    inventory, doc = drawing
    doc["objects"].append(dict(id="S2", kind="string", refs=["path"]))
    second = deepcopy(doc["relations"][0])
    second.update(id="R3", subject="S2", membership=judgment(["M2"], "E2"),
                  order=judgment(["M2"], "E2"), edges=[])
    doc["relations"].append(second)
    for scope in ("R1", None):
        report = check(inventory, doc, scope)
        issue, = [i for i in report.issues if i["code"] == "MODULE_MULTIPLE_MEMBERSHIP"]
        assert issue["targets"] == ["M2", "S1", "S2"]
        assert issue["locations"][0] == dict(unit_id="U1", bbox=[60, 40, 80, 50])
        assert issue["fields"] == ["/relations/0/membership", "/relations/1/membership"]


@pytest.mark.parametrize(("mutate", "code"), [
    (lambda d: d["relations"][0].update(edges=[]), "SERIES_EDGE_MISMATCH"),
    (lambda d: d["relations"][0]["order"].update(value=["M1", "M1"]), "INVALID_SERIES_ORDER"),
    (lambda d: d["relations"][0]["membership"].update(value=["M1", "M1"]), "DUPLICATE_MEMBER"),
    (lambda d: d["objects"][2].update(declared_module_count=3), "MODULE_COUNT_MISMATCH"),
    (lambda d: d["evidence"][1].update(seqnos=[1]), "INVALID_PRIMITIVE"),
    (lambda d: d["evidence"][1].update(bbox=[32, 40, 150, 50]), "INVALID_EVIDENCE_BOUNDS"),
    (lambda d: d["objects"][0].update(polygon=d["objects"][1]["polygon"]), "MODULE_OUTSIDE_EVIDENCE"),
    (lambda d: d["objects"][0].update(refs=["ghost"]), "UNKNOWN_EVIDENCE"),
    (lambda d: d["gaps"].pop(), "MISSING_GAP"),
    (lambda d: d["survey"].clear(), "MISSING_SURVEY"),
    (lambda d: d.update(inventory_id="another"), "INVENTORY_MISMATCH"),
    (lambda d: d["objects"][0].update(id="R1"), "DUPLICATE_ID"),
])
def test_blocking_mutations(drawing, mutate, code):
    inventory, doc = drawing
    explain_access(doc)
    mutate(doc)
    assert code in codes(check(inventory, doc))


def test_full_survey_uses_original_bytes(tmp_path):
    path = tmp_path / "drawing.pdf"
    two_page_pdf(path)
    inventory = DrawingInventory.from_bytes(path.read_bytes())
    doc = read_drawing(path, inventory.inventory_id)
    explain_access(doc)
    assert "MISSING_SURVEY" in codes(check(inventory, doc))
    assert not codes(check(inventory, doc, "R1"))


def test_closed_schema(drawing):
    _, doc = drawing
    for raw in (json.dumps(dict(doc, accepted=True)), json.dumps(doc).replace('"parent": null', '"parent": null, "parent": null'),
                json.dumps(doc).replace("32.0", "NaN"), json.dumps(doc).replace('"seqnos": [0]', '"seqnos": [false]')):
        with pytest.raises(ValueError):
            parse_facts(raw)


def test_cli_cold_start_on_design_example(tmp_path):
    path = tmp_path / "drawing.pdf"
    wiring_pdf(path)
    command = [sys.executable, "-B", "-m", "pv_topology.interfaces.facts", str(path)]
    inventory = json.loads(subprocess.check_output(command))
    assert inventory["units"] == [{"unit_id": "U1", "source_id": "main", "page": 1, "bbox": [0, 0, 140, 90], "rotation_deg": 0}]
    design = (Path(__file__).parents[1] / "ENGINEERING_FACTS.md").read_text()
    doc = json.loads(re.findall(r"```json\n(.*?)\n```", design, re.S)[0])
    doc["inventory_id"] = inventory["inventory_id"]
    candidate = tmp_path / "facts.json"
    candidate.write_text(json.dumps(doc))
    local = json.loads(subprocess.check_output([*command, str(candidate), "--scope", "R1"]))
    assert local["issues"] == [] and "station_coverage" in local["not_checked"]
    result = subprocess.run([*command, str(candidate)], capture_output=True)
    assert result.returncode == 1
    assert "MISSING_STRING_CONNECTIONS" in [i["code"] for i in json.loads(result.stdout)["issues"]]


def test_scope_never_passes_an_unexamined_string(drawing):
    inventory, doc = drawing
    doc["relations"].clear()
    assert "MISSING_SERIES" in codes(check(inventory, doc, "S1"))


def test_no_freeze_without_trusted_observation_or_replay(drawing, tmp_path):
    inventory, doc = drawing
    explain_access(doc)
    path = tmp_path / "baseline.json"
    for review in (None, original_review(tmp_path, inventory, doc, "other")):
        with pytest.raises(ValueError, match="SOURCE_REVIEW"):
            freeze_baseline(path, json.dumps(doc), context=inventory, task_id="A", review=review)
    doc["computations"] = [dict(id="C1", archive="scripts", argv=["python", "analysis.py"], lock="environment",
                                inputs=["U1"], outputs=["members.json"], fact_paths=["/relations/0/membership"])]
    with pytest.raises(ValueError, match="REPLAY_REQUIRED"):
        freeze_baseline(path, json.dumps(doc), context=inventory, task_id="A", review=None)
    assert not path.exists()


def test_cannot_clone_module_to_conceal_conflict(drawing):
    inventory, doc = drawing
    explain_access(doc)
    doc["objects"][1] = dict(doc["objects"][0], id="M2")
    assert "DUPLICATE_MODULE_GEOMETRY" in codes(check(inventory, doc))


def test_partial_order_cannot_contain_cycle(drawing):
    inventory, doc = drawing
    explain_access(doc)
    series = doc["relations"][0]
    series["order"] = judgment(None, "path")
    series["edges"] = []
    doc["gaps"].append(dict(target="R1", field="order", refs=["path"],
                             candidates=["M1", "M2"], attempts=["沿线追踪"], reason="走向无法判定"))
    assert not codes(check(inventory, doc))
    series["edges"] = [{"from": "M1", "to": "M2", "refs": ["path"]},
                       {"from": "M2", "to": "M1", "refs": ["path"]}]
    assert "INVALID_SERIES_SEGMENTS" in codes(check(inventory, doc))


def test_access_table_constraints(drawing):
    inventory, doc = drawing
    doc["objects"].extend(dict(id=oid, kind=kind, refs=["page"]) for oid, kind in
                          [("I", "inverter"), ("I2", "inverter"), ("P", "mppt"), ("T", "terminal")])
    doc["claims"] = [dict(field="access_diagram", value="absent", refs=["page"], basis="全页")]
    doc["relations"].extend([
        dict(id="C", kind="string_connections", subject="S1", terminal=judgment("T", "page"),
             inverter=judgment("I", "page"), mppt=judgment("P", "page"),
             connection_order=dict(judgment(1, "page"), direction="自上而下")),
        dict(id="TP", kind="terminal_mppts", subject="T", target=judgment("P", "page")),
        dict(id="PI", kind="mppt_inverters", subject="P", target=judgment("I", "page")),
    ])
    assert "ACCESS_SURVEY_CONFLICT" in codes(check(inventory, doc))
    doc["claims"][0]["value"] = "present"
    doc["survey"][0]["roles"].append("access")
    assert not codes(check(inventory, doc))
    doc["relations"][-1]["target"]["value"] = "I2"
    assert "PARENT_MISMATCH" in codes(check(inventory, doc, "C"))
    doc["relations"][-1]["target"]["value"] = "I"
    doc["objects"].append(dict(id="S2", kind="string", refs=["path"]))
    doc["relations"].append(dict(doc["relations"][1], id="C2", subject="S2"))
    assert {"DUPLICATE_CONNECTION_ORDER", "TERMINAL_OCCUPIED"} <= codes(check(inventory, doc, "C"))


def test_wrong_page_cannot_support_wiring(tmp_path):
    path = tmp_path / "book.pdf"
    two_page_pdf(path)
    inventory = DrawingInventory.from_bytes(path.read_bytes())
    doc = read_drawing(path, inventory.inventory_id)
    explain_access(doc)
    doc["evidence"].append(dict(doc["evidence"][0], unit_id="U2", id="blank"))
    doc["survey"].append(dict(unit_id="U2", decision="ignore", roles=["notes"], refs=["blank"], basis="空白"))
    assert not codes(check(inventory, doc))
    doc["relations"][0]["edges"][0]["refs"] = ["blank"]
    assert "EDGE_SOURCE_MISMATCH" in codes(check(inventory, doc))


def test_first_baseline_is_exclusive_and_rechecked(drawing, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    inventory, doc = drawing
    explain_access(doc)
    path = tmp_path / "trusted" / "baseline.json"

    def attempt(label):
        candidate = deepcopy(doc)
        candidate["relations"][0]["membership"]["basis"] = label
        raw = json.dumps(candidate)
        review = original_review(tmp_path, inventory, candidate, "job", label)
        return freeze_baseline(path, raw, context=inventory, task_id="job", review=review)

    with ThreadPoolExecutor(2) as pool:
        results = [pool.submit(attempt, label) for label in ("A", "B")]
    assert sum(f.exception() is None for f in results) == 1
    loser, = [f.exception() for f in results if f.exception()]
    assert str(loser) == "BASELINE_CONFLICT"
    record = json.loads(path.read_bytes())
    winner = record["receipt"]["review"]["basis"]
    record["facts"]["objects"][-1]["original_code"] = "modified"
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="BASELINE_CORRUPTED"):
        attempt(winner)


def test_cannot_claim_an_uninvestigated_wiring_page_as_ignored(tmp_path):
    path = tmp_path / "book.pdf"
    two_page_pdf(path)
    inventory = DrawingInventory.from_bytes(path.read_bytes())
    doc = read_drawing(path, inventory.inventory_id)
    explain_access(doc)
    doc["evidence"].append(dict(doc["evidence"][0], unit_id="U2", id="page2"))
    doc["survey"].append(dict(unit_id="U2", decision="ignore", roles=["wiring"], refs=["page2"], basis="待查"))
    assert "EMPTY_EXTRACTION" in codes(check(inventory, doc))
    doc["survey"][-1]["duplicate_of"] = "U2"
    assert "INVALID_DUPLICATE" in codes(check(inventory, doc))


def test_structured_contract_diagnostics(drawing):
    inventory, doc = drawing
    doc["relations"][0]["order"]["value"] = None
    report = check(inventory, doc)
    issue, = report.issues
    assert issue["code"] == "INVALID_FACTS" and issue["fields"] == ["/relations/0/order"]
    assert report.inventory_id == inventory.inventory_id
    assert "evidence" in report.not_checked


def test_cli_issue_delta_retains_conflicting_counts_and_current_exit_code(tmp_path):
    pdf = tmp_path / "book.pdf"
    wiring_pdf(pdf)
    doc = read_drawing(pdf, DrawingInventory.from_bytes(pdf.read_bytes()).inventory_id)
    previous = tmp_path / "before.json"
    current = tmp_path / "facts.json"
    doc["objects"][2]["declared_module_count"] = 5
    previous.write_text(json.dumps(doc))
    cmd = [sys.executable, "-B", "-m", "pv_topology.interfaces.facts", str(pdf), str(current),
           "--scope", "R1", "--previous", str(previous)]
    doc["objects"][2]["declared_module_count"] = 3
    current.write_text(json.dumps(doc))
    result = subprocess.run(cmd, capture_output=True)
    assert result.returncode == 1
    report = json.loads(result.stdout)
    issue, = report["issues"]
    assert issue["fields"] == ["/objects/2/declared_module_count", "/relations/0/membership"]
    assert report["delta"]["persisting"] == [issue["issue_id"]]
    assert report["delta"]["changed"][issue["issue_id"]] == {
        "before": {"expected": 5, "observed": 2}, "after": {"expected": 3, "observed": 2}}
    doc["objects"][2]["declared_module_count"] = 2
    current.write_text(json.dumps(doc))
    fixed = json.loads(subprocess.check_output(cmd))
    assert fixed["summary"]["blocking"] == 0 and fixed["delta"]["absent"] == [issue["issue_id"]]
    assert "publication" in fixed["not_checked"]


def test_bad_evidence_bounds_offer_only_valid_source_views(drawing):
    inventory, doc = drawing
    doc["evidence"][1]["bbox"] = [-1, 40, 30, 50]
    issue, = [i for i in check(inventory, doc).issues if i["code"] == "INVALID_EVIDENCE_BOUNDS"]
    view, = issue["next_views"]
    assert view["unit_id"] == "U1" and view["bbox"] == inventory.units()["U1"]["bbox"]
    assert issue["observed"] == [-1, 40, 30, 50]
    doc["evidence"][1]["unit_id"] = "foreign"
    report = check(inventory, doc)
    assert "UNKNOWN_UNIT" in codes(report)
    assert all(v["unit_id"] != "foreign" for i in report.issues for v in i.get("next_views", []))
