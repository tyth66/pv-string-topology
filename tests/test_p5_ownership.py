"""P5-3B no-table inverter ownership needs an explicit original drawing chain."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pymupdf
import pytest

from pv_topology.engineering import facts
from pv_topology.extract.sources import pdf_page
from pv_topology.workflow.fact_inventory import DrawingInventory
from pv_topology.workflow.fact_ownership import (
    EquipmentMark,
    PageOwnership,
    PrintedString,
    legend_caption_observations,
    observe_page_ownership,
    verify_sheet_ownership,
)
from pv_topology.workflow.fact_validation import ValidationReport, validate
from pv_topology.workflow.fact_verification import Observations, verify_relations


NO_ACCESS_PDF = Path(__file__).resolve().parent / "fixtures" / "p5" / "no_access_ownership.pdf"


def _page(
    code: str = "N13",
    count: int = 3,
    *,
    unit: str = "U1",
    page: int = 1,
    sha: str = "a" * 64,
    strings: tuple[PrintedString, ...] | None = None,
    symbols: tuple[EquipmentMark, ...] | None = None,
    duplicate_of: str | None = None,
    available: bool = True,
) -> PageOwnership:
    mark = EquipmentMark(
        code=code, bbox=(10.0, 10.0, 24.0, 24.0), seqnos=(1,), kind="boxed_inverter",
        fill=(0.0, 1.0, 0.0), legend_bbox=(50.0, 10.0, 80.0, 22.0),
        legend_seqnos=(2,), legend_pattern="N**", caption="光伏逆变器",
    )
    labels = tuple(
        PrintedString(code=f"{code}-{number}", bbox=(100.0 + number, 100.0, 108.0 + number, 110.0),
                      seqnos=(10 + number,))
        for number in range(1, count + 1)
    )
    return PageOwnership(
        unit_id=unit, page=page, page_bbox=(0.0, 0.0, 400.0, 300.0),
        symbols=(mark,) if symbols is None else symbols,
        strings=labels if strings is None else strings,
        source_id="main", origin_sha256=sha, duplicate_of=duplicate_of, available=available,
    )


@pytest.mark.parametrize("code,subject", [
    ("N13", "N13-2"),
    ("ZC01", "ZC01-02"),
    ("N13", "N13-2"),
])
def test_typed_symbol_and_contiguous_printed_series_support_ownership(code, subject):
    count = 3
    page = _page(code, count)
    if code == "ZC01":
        page = replace(
            page,
            strings=tuple(
                PrintedString(code=f"ZC01-{number:02d}", bbox=(100.0 + number, 100.0, 108.0 + number, 110.0))
                for number in range(1, count + 1)
            ),
        )
    verdict = verify_sheet_ownership(subject, code, [page])
    assert verdict.state == "supported"
    assert verdict.evidence["inverter"]["location"]["unit_id"] == "U1"


@pytest.mark.parametrize("mutation,reason", [
    ("prefix_only", "typed_device_symbol_missing"),
    ("gap", "non_contiguous_string_sequence"),
    ("duplicate_label", "duplicate_string_label"),
    ("leading_zero_duplicate", "duplicate_string_label"),
    ("duplicate_symbol", "duplicate_device_symbol"),
    ("co_located_symbol", "co_located_device_symbols"),
    ("cross_page_symbol", "duplicate_device_symbol"),
    ("cross_page_series", "cross_page_string_series"),
])
def test_ownership_counterexamples_stay_insufficient(mutation, reason):
    page = _page()
    pages = [page]
    if mutation == "prefix_only":
        pages = [replace(page, symbols=())]
    elif mutation == "gap":
        pages = [replace(page, strings=page.strings[:1] + page.strings[2:])]
    elif mutation == "duplicate_label":
        pages = [replace(page, strings=(*page.strings, replace(page.strings[0], bbox=(150.0, 100.0, 158.0, 110.0))))]
    elif mutation == "leading_zero_duplicate":
        label = PrintedString(code="N13-01", bbox=(150.0, 100.0, 158.0, 110.0))
        pages = [replace(page, strings=(*page.strings, label))]
    elif mutation == "duplicate_symbol":
        pages = [replace(page, symbols=(*page.symbols, replace(page.symbols[0], bbox=(30.0, 10.0, 44.0, 24.0))))]
    elif mutation == "co_located_symbol":
        other = replace(page.symbols[0], code="N14", bbox=(12.0, 10.0, 26.0, 24.0))
        pages = [replace(page, symbols=(*page.symbols, other))]
    elif mutation == "cross_page_symbol":
        pages.append(replace(_page(unit="U2", page=2, sha="b" * 64), strings=()))
    elif mutation == "cross_page_series":
        pages.append(replace(
            page, unit_id="U2", page=2, origin_sha256="b" * 64, symbols=(),
            strings=page.strings[2:],
        ))
    verdict = verify_sheet_ownership("N13-1", "N13", pages)
    assert verdict.state == "insufficient"
    assert verdict.reason == reason


def test_duplicate_view_of_same_original_page_is_not_counted_twice():
    page = _page()
    verdict = verify_sheet_ownership("N13-1", "N13", [page, page])
    assert verdict.state == "supported"
    unavailable = verify_sheet_ownership("N13-1", "N13", [replace(page, available=False)])
    duplicate_only = verify_sheet_ownership("N13-1", "N13", [replace(page, duplicate_of="U0")])
    assert unavailable.reason == duplicate_only.reason == "original_page_unavailable"


def test_claimed_inverter_must_match_the_typed_original_symbol():
    verdict = verify_sheet_ownership("N13-1", "N14", [_page()])
    assert verdict.state == "contradicted"
    assert verdict.reason == "inverter_code_mismatch"


def _relation(value: str = "I13", refs: tuple[str, ...] = ("E-L", "E-S")):
    return dict(
        id="C1", kind="string_connections", subject="S1",
        inverter=dict(value=value, status="confirmed", refs=list(refs), basis="原图"),
        mppt=dict(value="MPPT1", status="confirmed", refs=["E-L"], basis="未核验"),
        terminal=dict(value="T1", status="confirmed", refs=["E-L"], basis="未核验"),
    )


def _doc(scope: str = "absent") -> dict:
    return dict(
        survey=[dict(unit_id="U1", roles=["wiring"], decision="extract", refs=["E-L"], basis="接线页")],
        claims=[dict(field="access_diagram", value=scope, refs=["E-L"], basis="核对")],
        relations=[_relation()], gaps=[],
    )


def _objects():
    return {
        "S1": dict(id="S1", kind="string", original_code="N13-1", refs=["E-L"]),
        "I13": dict(id="I13", kind="inverter", original_code="N13", refs=["E-S"]),
        "MPPT1": dict(id="MPPT1", kind="mppt", original_code="MPPT1", refs=["E-L"]),
        "T1": dict(id="T1", kind="terminal", original_code="1", refs=["E-L"]),
    }


def _evidence():
    return {
        "E-L": dict(id="E-L", unit_id="U1", bbox=[99.0, 99.0, 110.0, 112.0]),
        "E-S": dict(id="E-S", unit_id="U1", bbox=[9.0, 9.0, 25.0, 25.0]),
    }


@pytest.mark.parametrize("scope,expected", [("absent", "supported"), ("pending", "not_checked"),
                                            ("present", "not_checked")])
def test_only_absent_access_scope_enables_no_table_ownership(scope, expected):
    page = _page()
    sources = Observations(ownership={"U1": page})
    report = ValidationReport(None, "inventory")
    verify_relations(sources, _doc(scope), _objects(), _evidence(), report, None)
    assert report.verification["C1"]["inverter"] == expected
    assert report.verification["C1"]["mppt"] == "not_checked"
    assert report.verification["C1"]["terminal"] == "not_checked"


def test_submitted_evidence_must_locate_both_annotation_and_device_symbol():
    sources = Observations(ownership={"U1": _page()})
    objects, evidence = _objects(), _evidence()
    for refs, supported in [(("E-L",), False), (("E-S",), False), (("E-L", "E-S"), True)]:
        doc = _doc()
        doc["relations"][0]["inverter"]["refs"] = list(refs)
        report = ValidationReport(None, "inventory")
        verify_relations(sources, doc, objects, evidence, report, None)
        assert (report.verification["C1"]["inverter"] == "supported") is supported


def test_ignored_page_cannot_hide_a_recognized_competing_route():
    first = _page()
    competing = replace(
        _page(unit="U2", page=2, sha="b" * 64, symbols=()),
        strings=(PrintedString(code="N13-3", bbox=(200.0, 150.0, 210.0, 160.0)),),
    )
    route = SimpleNamespace(code="N13-3", bbox=(190.0, 140.0, 220.0, 170.0), seqnos=())
    sources = Observations(ownership={"U1": first, "U2": competing}, routes={"U2": [route]})
    doc = _doc()
    doc["survey"].append(dict(unit_id="U2", roles=["notes"], decision="ignore", refs=["E-L"], basis="草稿忽略"))
    report = ValidationReport(None, "inventory")
    verify_relations(sources, doc, _objects(), _evidence(), report, None)
    assert report.verification["C1"]["inverter"] == "not_checked"
    assert report.diagnostics["ownership"]["C1"]["reason"] == "cross_page_string_series"


def test_duplicate_inverter_objects_with_same_printed_code_do_not_confirm_ownership():
    objects = _objects()
    objects["I13-copy"] = dict(id="I13-copy", kind="inverter", original_code="N13", refs=["E-S"])
    sources = Observations(ownership={"U1": _page()})
    report = ValidationReport(None, "inventory")
    verify_relations(sources, _doc(), objects, _evidence(), report, None)
    assert report.verification["C1"]["inverter"] == "not_checked"
    assert report.diagnostics["ownership"]["C1"]["reason"] == "inverter_object_not_unique"


def _synthetic_ownership_document(context):
    draft = facts.new(context.manifest())
    page_ref = draft.add_evidence(
        "U1", [0, 0, 400, 260], "original page with no access table", identifier="E-PAGE"
    )
    label_ref = draft.add_evidence(
        "U1", [11, 107, 59, 123], "printed string label N13-1", identifier="E-LABEL"
    )
    symbol_ref = draft.add_evidence(
        "U1", [19, 17, 63, 46], "printed equipment symbol N13", identifier="E-SYMBOL"
    )
    route_ref = draft.add_evidence(
        "U1", [11, 107, 133, 145], "printed cable and two module outlines", identifier="E-ROUTE"
    )
    m1_ref = draft.add_evidence(
        "U1", [30, 120, 60, 144], "original module outline M1", identifier="E-M1"
    )
    m2_ref = draft.add_evidence(
        "U1", [90, 120, 120, 144], "original module outline M2", identifier="E-M2"
    )
    m1 = draft.add_module(
        [[30, 120], [60, 120], [60, 144], [30, 144]], refs=[m1_ref], identifier="M1"
    )
    m2 = draft.add_module(
        [[90, 120], [120, 120], [120, 144], [90, 144]], refs=[m2_ref], identifier="M2"
    )
    inverter = draft.add_device(
        "inverter", "N13", refs=[symbol_ref], identifier="I13",
        polygon=[[20, 18], [62, 18], [62, 45], [20, 45]],
    )
    string = draft.add_string("N13-1", refs=[label_ref, route_ref], identifier="S1")
    series = draft.add_series(
        string, membership=[m1, m2], order=None, refs=[route_ref],
        basis="original cable across two modules", identifier="R1",
    )
    draft.add_gap(
        series, "order", [route_ref], [m1, m2], [route_ref],
        "no printed polarity on the original cable",
    )
    connection = draft.connect(
        string, inverter=inverter, mppt=None, terminal=None,
        refs={
            "inverter": [label_ref, symbol_ref],
            "mppt": [route_ref],
            "terminal": [route_ref],
        },
        basis={
            "inverter": "original N13 symbol and complete printed string label",
            "mppt": "no access table or printed MPPT",
            "terminal": "no access table or printed terminal",
        },
        identifier="R2",
    )
    draft.add_gap(
        connection, "mppt", [route_ref], [], [route_ref],
        "no access table or printed MPPT",
    )
    draft.add_gap(
        connection, "terminal", [route_ref], [], [route_ref],
        "no access table or printed terminal",
    )
    draft.add_survey("U1", ["wiring"], "extract", [page_ref], "original wiring page")
    draft.add_access_claim("absent", refs=[page_ref], basis="whole page has no access table")
    return draft.to_dict()


def test_static_synthetic_pdf_validates_no_table_ownership_positively():
    raw = NO_ACCESS_PDF.read_bytes()
    assert raw.startswith(b"%PDF-")
    context = DrawingInventory.from_bytes(raw)

    with pymupdf.open(stream=raw, filetype="pdf") as pdf:
        record = pdf_page(pdf[0], True)
        observed = observe_page_ownership(
            record, "U1", 1,
            legend_captions=legend_caption_observations(pdf[0], record),
            source_id="main", origin_sha256=context.hashes["main"],
        )

    assert [(mark.code, mark.legend_pattern, mark.caption) for mark in observed.symbols] == [
        ("N13", "N**", "光伏逆变器")
    ]
    assert [item.code for item in observed.strings] == ["N13-1", "N13-2", "N13-3"]

    doc = _synthetic_ownership_document(context)
    report = validate(json.dumps(doc, ensure_ascii=False), context=context)

    assert report.blocking == []
    assert report.verification["R1"] == {"membership": "supported", "order": "unresolved"}
    assert report.verification["R2"] == {
        "inverter": "supported",
        "mppt": "unresolved",
        "terminal": "unresolved",
    }
    ownership = report.diagnostics["ownership"]["R2"]
    assert ownership["state"] == "supported"
    assert ownership["reason"] == "typed_symbol_and_contiguous_labels"
    assert ownership["evidence"]["inverter"]["location"]["bbox"] == [20.0, 18.0, 62.0, 45.0]
    assert ownership["evidence"]["inverter"]["legend"]["caption"] == "光伏逆变器"
    assert ownership["evidence"]["sequence"] == ["N13-1", "N13-2", "N13-3"]


def test_static_synthetic_pdf_rejects_wrong_claim_and_missing_symbol_location():
    raw = NO_ACCESS_PDF.read_bytes()
    context = DrawingInventory.from_bytes(raw)
    doc = _synthetic_ownership_document(context)

    wrong = deepcopy(doc)
    next(item for item in wrong["objects"] if item["id"] == "I13")["original_code"] = "N14"
    report = validate(json.dumps(wrong, ensure_ascii=False), context=context)
    assert report.verification["R2"]["inverter"] == "contradicted"
    assert "ACCESS_VALUE_CONFLICT" in report.blocking

    unlocated = deepcopy(doc)
    connection = next(item for item in unlocated["relations"] if item["id"] == "R2")
    connection["inverter"]["refs"] = ["E-LABEL"]
    report = validate(json.dumps(unlocated, ensure_ascii=False), context=context)
    assert report.verification["R2"]["inverter"] == "not_checked"
    assert report.diagnostics["ownership"]["R2"]["reason"] == "submitted_evidence_does_not_locate_proof"
    assert report.diagnostics["ownership"]["R2"]["observed_state"] == "supported"
