"""Independent replay of optional program locator hints."""
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pymupdf
import pytest

from pv_topology.contracts.facts import facts_digest, parse_facts, parse_replay_output
from pv_topology.engineering import wiring
from pv_topology.extract.sources import pdf_page
from pv_topology.workflow.fact_hints import apply_program_hints
from pv_topology.workflow.fact_inventory import DrawingInventory
from pv_topology.workflow.fact_replay import ReplayRecord, check_program_identity
from pv_topology.workflow.fact_validation import RULES, ValidationReport, validate
from pv_topology.workflow.fact_verification import observe_sources


FIXTURE = Path(__file__).parent / "fixtures" / "engineering"
PDF = (FIXTURE / "drawing.pdf").read_bytes()
OBSERVATIONS = json.loads((FIXTURE / "observations.json").read_bytes())

PANEL_RECTS = [
    (106, 64, 158, 100), (182, 64, 234, 100), (258, 64, 310, 100),
    (258, 126, 310, 162), (182, 126, 234, 162), (106, 126, 158, 162),
    (258, 226, 310, 262), (182, 226, 234, 262), (106, 226, 158, 262),
    (106, 288, 158, 324), (182, 288, 234, 324), (258, 288, 310, 324),
]


def _draw_wiring(page, *, segmented, polarity="normal", extra_branch=False, duplicate_label=False):
    for rect in PANEL_RECTS:
        page.draw_rect(rect, color=(0.11, 0.26, 0.48), fill=(0.92, 0.95, 0.99), width=0.8)
    red, blue = (0.7, 0.1, 0.1), (0.1, 0.2, 0.8)
    if segmented:
        page.draw_line((76, 82), (150, 82), color=red, width=1.5)
        page.draw_bezier((150, 82), (170, 78), (200, 78), (220, 82), color=blue, width=1.5)
        page.draw_line((220, 82), (340, 82), color=red, width=1.5)
        page.draw_line((340, 82), (340, 144), color=blue, width=1.5)
        page.draw_line((340, 144), (220, 144), color=red, width=1.5)
        page.draw_bezier((220, 144), (200, 148), (170, 148), (150, 144), color=blue, width=1.5)
        page.draw_line((150, 144), (76, 144), color=red, width=1.5)
        if extra_branch:
            page.draw_line((340, 82), (400, 82), color=blue, width=1.5)
    else:
        page.draw_polyline([(76, 82), (340, 82), (340, 144), (76, 144)], color=red, width=1.5)
    page.draw_polyline([(340, 244), (76, 244), (76, 306), (340, 306)], color=red, width=1.5)

    top_sign, bottom_sign = {
        "normal": ("+", "-"),
        "same": ("+", "+"),
        "reversed": ("-", "+"),
    }[polarity]
    page.insert_text((60, 84), top_sign, fontsize=14)
    page.insert_text((60, 146), bottom_sign, fontsize=14)
    page.insert_text((14, 69), "INV3-07(6)", fontsize=10)
    page.insert_text((346, 246), "+", fontsize=14)
    page.insert_text((346, 308), "-", fontsize=14)
    page.insert_text((340, 232), "INV3-08(6)", fontsize=10)
    if duplicate_label:
        page.insert_text((14, 360), "INV3-07(6)", fontsize=10)


def synthetic_pdf(*, polarity="normal", extra_branch=False, duplicate_label=False,
                  duplicate=False, duplicate_reversed=False):
    with pymupdf.open(stream=PDF, filetype="pdf") as source, pymupdf.open() as document:
        page = document.new_page(width=440, height=380)
        _draw_wiring(page, segmented=True, polarity=polarity, extra_branch=extra_branch,
                     duplicate_label=duplicate_label)
        document.insert_pdf(source, from_page=1, to_page=1)
        if duplicate:
            repeat = document.new_page(width=440, height=380)
            _draw_wiring(repeat, segmented=False,
                         polarity="reversed" if duplicate_reversed else "normal")
        data = document.tobytes()
    with pymupdf.open(stream=data, filetype="pdf") as document:
        primary = pdf_page(document[0], True)
        access_page = pdf_page(document[1], True)
        repeat = pdf_page(document[2], True) if duplicate else None
    stroked = [path for path in primary["paths"] if path["type"] == "s"]
    segments = stroked[:7]
    label = next(word for word in primary["words"] if word["text"] == "INV3-07(6)")
    return data, {
        "record": primary,
        "access_record": access_page,
        "repeat_record": repeat,
        "panel_rects": [list(rect) for rect in PANEL_RECTS],
        "segment_seqnos": [path["seqno"] for path in segments],
        "curve_seqno": segments[1]["seqno"],
        "junction_seqnos": [segments[2]["seqno"], segments[3]["seqno"]],
        "route8_seqno": stroked[-1]["seqno"],
        "label_bbox": label["bbox_pt"],
    }


def fixture_doc(context, details, *, duplicate=False):
    doc = deepcopy(OBSERVATIONS)
    doc["inventory_id"] = context.inventory_id
    doc["parent"] = None
    for row in doc["relations"]:
        if row["kind"] == "string_connections":
            row["connection_order"] = dict(
                value={"S07": 2, "S08": 1}[row["subject"]], status="confirmed",
                direction="端子号递增", refs=["E-T1"], basis="按端子号跳过空位",
            )
    rect_seqnos = {
        tuple(round(value, 3) for value in path["bbox_pt"]): path["seqno"]
        for path in details["record"]["paths"] if path["type"] == "fs"
    }
    for evidence in doc["evidence"]:
        if evidence["id"].startswith("E-m"):
            key = tuple(round(value, 3) for value in evidence["bbox"])
            evidence["seqnos"] = [rect_seqnos[key]]
        elif evidence["id"] == "E-R07":
            evidence["seqnos"] = list(details["segment_seqnos"])
        elif evidence["id"] == "E-R08":
            evidence["seqnos"] = [details["route8_seqno"]]
    if duplicate:
        doc["evidence"].append(dict(
            id="E-DUP", unit_id="U3", bbox=list(context.units()["U3"]["bbox"]),
            observation="duplicate wiring detail",
        ))
        doc["survey"].append(dict(
            unit_id="U3", roles=["wiring"], decision="reference", duplicate_of="U1",
            refs=["E-DUP"], basis="declared duplicate of the primary wiring page",
        ))
    return doc


def route_identity(details, *, seqnos=None):
    return {
        "unit_id": "U1",
        "code": "INV3-07",
        "seqnos": list(details["segment_seqnos"] if seqnos is None else seqnos),
        "outlines": {
            f"m{index:02d}": [float(value) for value in rect]
            for index, rect in enumerate(PANEL_RECTS[:6], 1)
        },
    }


def series_results(parsed, *, identity=None, hints=None):
    results = {}
    for row in parsed["relations"]:
        if row["kind"] != "series":
            continue
        rid = row["id"]
        values = {
            "membership": row["membership"]["value"],
            "order": row["order"]["value"],
            "edges": [[edge["from"], edge["to"]] for edge in row["edges"]],
        }
        for name, value in values.items():
            path = f"/relations/{rid}/{name}"
            if rid == "Ser07" and name == "membership" and hints is not None:
                results[path] = {"value": value, "identity": identity, "hints": hints}
            else:
                results[path] = value
    return results


def replay_record(context, parsed, results):
    return ReplayRecord("job", context.inventory_id, facts_digest(parsed), RULES, "0" * 64, {}, {"C1": results})


def default_hints(details):
    return [
        {"kind": "text", "unit_id": "U1", "bbox": details["label_bbox"], "text": "INV3-07(6)"},
        {"kind": "segment", "unit_id": "U1", "seqno": details["segment_seqnos"][0]},
        {"kind": "curve", "unit_id": "U1", "seqno": details["curve_seqno"],
         "points": [[150, 82], [185, 79], [220, 82]]},
        {"kind": "junction", "unit_id": "U1", "point": [340, 82],
         "seqnos": details["junction_seqnos"]},
        {"kind": "outline", "unit_id": "U1", "bbox": details["panel_rects"][0], "module_id": "m01"},
    ]


def apply_direct(context, doc, details, hints):
    parsed = parse_facts(json.dumps(doc))
    evidence = {row["id"]: row for row in parsed["evidence"]}
    objects = {row["id"]: row for row in parsed["objects"]}
    sources = observe_sources(context, evidence)
    result = {"/relations/Ser07/membership": {
        "value": ["m01", "m02", "m03", "m04", "m05", "m06"],
        "identity": route_identity(details),
        "hints": hints,
    }}
    replay = ReplayRecord("job", context.inventory_id, facts_digest(parsed), RULES, "0" * 64, {}, {"C1": result})
    report = ValidationReport(None, context.inventory_id, facts_digest=facts_digest(parsed))
    apply_program_hints(sources, context=context, doc=parsed, objects=objects,
                        evidence=evidence, replay=replay, report=report)
    return report, sources


def test_legacy_and_hinted_replay_wrappers_preserve_identity_contract():
    hints = [{"kind": "segment", "unit_id": "U1", "seqno": 3}]
    raw = json.dumps({
        "/relations/R1/membership": ["M1", "M2"],
        "/relations/R1/order": {"value": ["M1", "M2"], "identity": {"code": "S1"}},
        "/relations/R1/edges": {"value": [["M1", "M2"]], "identity": {"code": "S1"}, "hints": hints},
    }).encode()
    parsed = parse_replay_output(raw)
    assert parsed["/relations/R1/membership"] == ["M1", "M2"]
    assert parsed["/relations/R1/order"]["identity"] == {"code": "S1"}

    for bad in (
        {"/p": {"value": 1, "hints": hints}},
        {"/p": {"value": 1, "identity": {}, "hints": hints, "extra": True}},
        {"/p": {"value": 1, "identity": {}, "hints": [{"kind": "segment", "unit_id": "U1", "seqno": True}]}},
        {"/p": {"value": 1, "identity": {}, "hints": []}},
    ):
        with pytest.raises(ValueError, match="REPLAY_HINT_INVALID"):
            parse_replay_output(json.dumps(bad).encode())

    report = ValidationReport(None, "inventory")
    replay = ReplayRecord("job", "inventory", "digest", RULES, "0" * 64, {}, {
        "C1": {
            "/a": {"value": 1, "identity": {"x": 1}},
            "/b": {"value": 2, "identity": {"x": 2}, "hints": hints},
            "/c": {"value": 3, "identity": {"x": 9}, "hints": hints},
            "/d": {"value": 4, "identity": {"x": 4}, "hints": hints, "extra": 0},
        }
    })
    check_program_identity(report, replay, "/a", {"x": 1})
    check_program_identity(report, replay, "/b", {"x": 2})
    check_program_identity(report, replay, "/c", {"x": 3})
    check_program_identity(report, replay, "/d", {"x": 4})
    assert [issue["code"] for issue in report.issues] == ["REPLAY_TARGET", "REPLAY_TARGET"]


def test_segmented_hint_route_passes_preflight_replay_and_independent_validation(tmp_path, monkeypatch):
    data, details = synthetic_pdf()
    context = DrawingInventory.from_bytes(data)
    doc = fixture_doc(context, details)
    raw = json.dumps(doc)
    before = validate(raw, context=context, task_id="job")
    assert {"REPLAY_REQUIRED", "SERIES_OWNER_UNRESOLVED"} <= set(before.blocking)
    observation = wiring.inspect_record(details["record"], 1)
    assert [route.code for route in observation.routes] == ["INV3-08"]

    from pv_agent import fact_replay

    executed = []

    async def fake_execute(settings, context, raw, report, scripts, task_id, budget, **kwargs):
        executed.append((task_id, scripts, kwargs))
        return {"executed": True}

    monkeypatch.setattr(fact_replay, "_execute", fake_execute)
    workspace = AsyncMock()
    workspace.read.return_value = b"print('program')"
    result = __import__("asyncio").run(fact_replay.replay_facts(
        Mock(), workspace, context, raw, task_id="job", output=tmp_path, budget=Mock(),
    ))
    assert result == {"executed": True}
    assert executed and executed[0][0] == "job"
    workspace.suspend.assert_awaited_once()

    parsed = parse_facts(raw)
    results = series_results(parsed, identity=route_identity(details), hints=default_hints(details))
    replay = replay_record(context, parsed, results)
    report = validate(raw, context=context, task_id="job", replay=replay)
    assert not report.blocking
    assert report.verification["Ser07"] == {"membership": "supported", "order": "supported"}
    assert report.verification["Ser08"] == {"membership": "supported", "order": "supported"}
    assert "replay" in report.checked


@pytest.mark.parametrize("corruption,code", [("members", "SERIES_OWNER_CONFLICT"),
                                             ("order", "SERIES_EDGE_CONFLICT")])
def test_hints_cannot_override_wrong_members_or_reversed_order(corruption, code):
    data, details = synthetic_pdf()
    context = DrawingInventory.from_bytes(data)
    doc = fixture_doc(context, details)
    rows = [item for item in doc["relations"] if item["kind"] == "series"]
    row = next(item for item in rows if item["id"] == "Ser07")
    if corruption == "members":
        other = next(item for item in rows if item["id"] == "Ser08")
        for name in ("membership", "order", "edges"):
            row[name], other[name] = other[name], row[name]
    else:
        row["order"]["value"].reverse()
        row["edges"] = [
            dict({"from": start, "to": end, "refs": ["E-R07"]})
            for start, end in zip(row["order"]["value"], row["order"]["value"][1:])
        ]
    parsed = parse_facts(json.dumps(doc))
    results = series_results(parsed, identity=route_identity(details), hints=default_hints(details))
    report = validate(json.dumps(doc), context=context, task_id="job", replay=replay_record(context, parsed, results))
    assert code in report.blocking
    assert report.verification["Ser07"]["order"] != "supported"


@pytest.mark.parametrize("variant,expected", [
    ("branch", "REPLAY_HINT_AMBIGUOUS"),
    ("duplicate_label", "REPLAY_HINT_AMBIGUOUS"),
])
def test_competing_branch_and_duplicate_subject_are_not_confirmed(variant, expected):
    data, details = synthetic_pdf(extra_branch=variant == "branch",
                                  duplicate_label=variant == "duplicate_label")
    context = DrawingInventory.from_bytes(data)
    doc = fixture_doc(context, details)
    parsed = parse_facts(json.dumps(doc))
    results = series_results(parsed, identity=route_identity(details), hints=default_hints(details))
    report = validate(json.dumps(doc), context=context, task_id="job",
                      replay=replay_record(context, parsed, results))
    assert expected in report.blocking
    assert report.verification["Ser07"]["membership"] == "insufficient"


def test_polarity_is_rebuilt_from_original_signs_without_inventing_direction():
    data, details = synthetic_pdf(polarity="same")
    context = DrawingInventory.from_bytes(data)
    doc = fixture_doc(context, details)
    parsed = parse_facts(json.dumps(doc))
    results = series_results(parsed, identity=route_identity(details), hints=default_hints(details))
    report = validate(json.dumps(doc), context=context, task_id="job",
                      replay=replay_record(context, parsed, results))
    assert "SERIES_DIRECTION_REQUIRED" in report.blocking
    assert report.verification["Ser07"]["membership"] == "supported"
    assert report.verification["Ser07"]["order"] == "insufficient"

    data, details = synthetic_pdf(polarity="reversed")
    context = DrawingInventory.from_bytes(data)
    doc = fixture_doc(context, details)
    row = next(item for item in doc["relations"] if item["id"] == "Ser07")
    row["order"]["value"].reverse()
    row["edges"] = [
        dict({"from": start, "to": end, "refs": ["E-R07"]})
        for start, end in zip(row["order"]["value"], row["order"]["value"][1:])
    ]
    parsed = parse_facts(json.dumps(doc))
    reversed_seqnos = list(reversed(details["segment_seqnos"]))
    results = series_results(parsed, identity=route_identity(details, seqnos=reversed_seqnos),
                             hints=default_hints(details))
    report = validate(json.dumps(doc), context=context, task_id="job",
                      replay=replay_record(context, parsed, results))
    assert not report.blocking
    assert report.verification["Ser07"] == {"membership": "supported", "order": "supported"}


@pytest.mark.parametrize("reversed_duplicate,conflict", [(False, False), (True, True)])
def test_declared_duplicate_page_is_checked_against_hint_rebuilt_route(reversed_duplicate, conflict):
    data, details = synthetic_pdf(duplicate=True, duplicate_reversed=reversed_duplicate)
    context = DrawingInventory.from_bytes(data)
    doc = fixture_doc(context, details, duplicate=True)
    parsed = parse_facts(json.dumps(doc))
    results = series_results(parsed, identity=route_identity(details), hints=default_hints(details))
    report = validate(json.dumps(doc), context=context, task_id="job",
                      replay=replay_record(context, parsed, results))
    assert ("DUPLICATE_SOURCE_CONFLICT" in report.blocking) is conflict
    if not conflict:
        assert not report.blocking
        assert report.verification["Ser07"] == {"membership": "supported", "order": "supported"}


@pytest.mark.parametrize("case,expected", [
    ("missing_seqno", "REPLAY_HINT_PRIMITIVE"),
    ("bad_curve_sample", "REPLAY_HINT_PRIMITIVE"),
    ("bad_junction", "REPLAY_HINT_PRIMITIVE"),
    ("bad_outline", "REPLAY_HINT_PRIMITIVE"),
    ("wrong_module_outline", "REPLAY_HINT_PRIMITIVE"),
    ("malicious_text", "REPLAY_HINT_PRIMITIVE"),
    ("continuation", "REPLAY_HINT_CONTINUATION"),
    ("no_geometry", "REPLAY_HINT_INCOMPLETE"),
])
def test_claimed_locations_are_rechecked_against_original_geometry(case, expected, tmp_path):
    data, details = synthetic_pdf()
    context = DrawingInventory.from_bytes(data)
    doc = fixture_doc(context, details)
    hints = default_hints(details)
    if case == "missing_seqno":
        hints = [{"kind": "segment", "unit_id": "U1", "seqno": 9999}]
    elif case == "bad_curve_sample":
        hints = [{"kind": "curve", "unit_id": "U1", "seqno": details["curve_seqno"],
                  "points": [[150, 82], [185, 120], [220, 82]]}]
    elif case == "bad_junction":
        hints = [{"kind": "junction", "unit_id": "U1", "point": [180, 180],
                  "seqnos": details["junction_seqnos"]}]
    elif case == "bad_outline":
        hints = [{"kind": "segment", "unit_id": "U1", "seqno": details["segment_seqnos"][0]},
                 {"kind": "outline", "unit_id": "U1", "bbox": [500, 500, 520, 520]}]
    elif case == "wrong_module_outline":
        hints = [{"kind": "segment", "unit_id": "U1", "seqno": details["segment_seqnos"][0]},
                 {"kind": "outline", "unit_id": "U1", "bbox": details["panel_rects"][1],
                  "module_id": "m01"}]
    elif case == "malicious_text":
        target = tmp_path / "must-not-exist"
        code = f"__import__('pathlib').Path({str(target)!r}).write_text('executed')"
        hints = [{"kind": "text", "unit_id": "U1", "bbox": details["label_bbox"], "text": code},
                 {"kind": "segment", "unit_id": "U1", "seqno": details["segment_seqnos"][0]}]
    elif case == "continuation":
        hints = [{"kind": "continuation", "unit_ids": ["U1", "U2"],
                  "points": [[76, 82], [340, 82]]}]
    elif case == "no_geometry":
        hints = [{"kind": "text", "unit_id": "U1", "bbox": details["label_bbox"],
                  "text": "INV3-07(6)"}]
    report, sources = apply_direct(context, doc, details, hints)
    assert expected in report.blocking
    assert all(route.code != "INV3-07" for route in sources.routes["U1"])
    if case == "malicious_text":
        assert not target.exists()


def test_terminal_hint_maps_to_independently_observed_access_row_and_cross_page_stays_unsupported():
    context = DrawingInventory.from_bytes(PDF)
    doc = deepcopy(OBSERVATIONS)
    for row in doc["relations"]:
        if row["kind"] == "string_connections":
            row["connection_order"] = dict(
                value={"S07": 2, "S08": 1}[row["subject"]], status="confirmed",
                direction="端子号递增", refs=["E-T1"], basis="按端子号跳过空位",
            )
    with pymupdf.open(stream=PDF, filetype="pdf") as document:
        access_record = pdf_page(document[1], True)
    word = next(word for word in access_record["words"]
                if word["text"] == "1" and word["bbox_pt"][0] > 100)
    hint = {"kind": "terminal", "unit_id": "U2", "bbox": word["bbox_pt"], "text": "1"}
    parsed = parse_facts(json.dumps(doc))
    path = "/relations/C08/terminal"
    row = next(item for item in observe_sources(context, {r["id"]: r for r in parsed["evidence"]}).tables["U2"]
               if item.code == "INV3-08")
    identity = dict(unit_id="U2", bbox=list(row.bbox), code=row.code, inverter=row.inverter,
                    mppt=row.mppt, terminal=row.terminal)
    doc["computations"] = [dict(
        id="C1", source="program", archive="scripts", argv=["python", "analysis.py"], lock="sandbox",
        inputs=["drawing.pdf"], outputs=["computed.json"], fact_paths=[path],
    )]
    raw = json.dumps(doc)
    parsed = parse_facts(raw)
    results = {path: {"value": "T1", "identity": identity, "hints": [hint]}}
    report = validate(raw, context=context, task_id="job",
                      replay=replay_record(context, parsed, results))
    assert not report.blocking
    assert report.verification["C08"]["terminal"] == "supported"

    wrong = {**hint, "text": "2"}
    report = validate(raw, context=context, task_id="job", replay=replay_record(
        context, parsed, {path: {"value": "T1", "identity": identity, "hints": [wrong]}},
    ))
    assert "REPLAY_HINT_PRIMITIVE" in report.blocking
    continuation = [{"kind": "continuation", "unit_ids": ["U1", "U2"],
                     "points": [[76, 82], [340, 82]]}]
    report = validate(raw, context=context, task_id="job", replay=replay_record(
        context, parsed, {path: {"value": "T1", "identity": identity, "hints": continuation}},
    ))
    assert "REPLAY_HINT_UNSUPPORTED" in report.blocking
