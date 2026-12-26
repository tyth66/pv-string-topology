from pathlib import Path
from types import SimpleNamespace

import ezdxf

from pv_topology.contracts.fact_snapshot import FACT_RULES
from pv_topology.engineering import access, cad, cad_access, cad_wiring, wiring
from pv_topology.workflow import cad_corroboration
from pv_topology.workflow.fact_validation import ValidationReport
from pv_topology.workflow.fact_verification import Observations, verify_relations
from pv_topology.workflow.fact_inventory import DrawingInventory
from test_p4_cad_access import _access_table
from test_p4_cad_wiring import _array_and_wire


def _record(**overrides):
    record = dict(
        evidence_id="cad:1",
        kind="cad",
        subject="INV7-01",
        field="module_count",
        value=3,
        status="supported",
        physical_subject="roof-A/INV7-01",
        scope={"unit_id": "L1", "region": "table"},
        origin_sha256="a" * 64,
        converted_sha256=None,
        content_fingerprint=None,
        lineage=None,
    )
    record.update(overrides)
    return record


def test_independent_cad_and_pdf_agree_for_same_subject_and_scope():
    result = cad_corroboration.corroborate([
        _record(),
        _record(evidence_id="pdf:1", kind="pdf", origin_sha256="b" * 64, scope={"page": 2}),
    ])
    field, = result["fields"]
    assert field["status"] == "supported"
    assert field["independent_groups"] == 2


def test_conflicting_values_are_reported_as_conflict():
    result = cad_corroboration.corroborate([
        _record(),
        _record(evidence_id="pdf:1", kind="pdf", value=4, origin_sha256="b" * 64),
    ])
    field, = result["fields"]
    assert field["status"] == "conflict"


def test_original_and_converted_representation_count_once():
    result = cad_corroboration.corroborate([
        _record(),
        _record(evidence_id="cad:converted", converted_sha256="c" * 64),
    ])
    field, = result["fields"]
    assert field["status"] == "unverifiable"
    assert field["independent_groups"] == 1
    assert field["reason"] == "requires_independent_evidence"


def test_two_exports_with_same_content_fingerprint_are_not_independent():
    result = cad_corroboration.corroborate([
        _record(content_fingerprint="same-export"),
        _record(
            evidence_id="pdf:duplicate-export",
            kind="pdf",
            origin_sha256="b" * 64,
            content_fingerprint="same-export",
        ),
    ])
    field, = result["fields"]
    assert field["status"] == "unverifiable"
    assert field["independent_groups"] == 1


def test_engine_and_rerun_sharing_one_lineage_are_not_independent():
    result = cad_corroboration.corroborate([
        _record(lineage="engine-input-1"),
        _record(evidence_id="rerun:1", kind="rerun", origin_sha256="b" * 64, lineage="engine-input-1"),
    ])
    field, = result["fields"]
    assert field["status"] == "unverifiable"
    assert field["independent_groups"] == 1


def test_same_printed_code_on_different_physical_subjects_is_subject_conflict():
    result = cad_corroboration.corroborate([
        _record(),
        _record(
            evidence_id="pdf:other-roof",
            kind="pdf",
            origin_sha256="b" * 64,
            physical_subject="roof-B/INV7-01",
        ),
    ])
    assert result["subject_conflicts"]
    assert all(field["status"] != "supported" for field in result["fields"])


def test_missing_scope_or_subject_cannot_be_corroborated():
    result = cad_corroboration.corroborate([
        _record(scope={}),
        _record(evidence_id="pdf:1", kind="pdf", scope={}),
    ])
    field, = result["fields"]
    assert field["status"] == "unverifiable"
    assert field["reason"] == "missing_scope"


def test_cad_access_table_and_wiring_count_conflict_is_exposed(tmp_path: Path):
    doc = ezdxf.new("R2010")
    _access_table(doc.modelspace(), y0=100, first_count=2)
    _array_and_wire(doc.modelspace(), label="INV7-01(3)", polarities=())
    path = tmp_path / "conflict.dxf"
    doc.saveas(path)
    scene = cad.load_scene(path)
    access = cad_access.observe_access(scene)
    wiring = cad_wiring.observe_wiring(scene)

    conflicts = cad_access.cross_check_wiring(access, wiring.routes)
    assert conflicts
    assert conflicts[0]["field"] == "count"
    assert conflicts[0]["code"] == "INV7-01"


def test_cad_inventory_reuses_only_layout_metadata_for_unchanged_content(tmp_path: Path, monkeypatch):
    from pv_topology.workflow import fact_inventory

    path = tmp_path / "converted.dxf"
    doc = ezdxf.new()
    doc.modelspace().add_line((0, 0), (40, 20))
    doc.saveas(path)
    calls = []
    original = fact_inventory.open_dxf_document

    def opened(source):
        calls.append(source)
        return original(source)

    monkeypatch.setattr(fact_inventory, "open_dxf_document", opened)
    sources = {"main": ("sheet.dwg", b"original", path)}
    first = DrawingInventory.from_sources(sources)
    initial = list(first.units()["L1"]["bbox"])
    first.units()["L1"]["bbox"][0] = 999
    again = DrawingInventory.from_sources(sources)
    assert again.units()["L1"]["bbox"] == initial
    assert len(calls) == 1
    doc.modelspace().add_line((0, 0), (80, 40))
    doc.saveas(path)
    changed = DrawingInventory.from_sources(sources)
    assert changed.inventory_id != again.inventory_id
    assert changed.units()["L1"]["bbox"][2] > initial[2]
    assert len(calls) == 2


def test_cad_observation_loads_each_dxf_once_and_preloads_layout_cache(tmp_path: Path, monkeypatch):
    from pv_topology.workflow import fact_validation, source_cache
    from pv_topology.workflow.fact_validation import ValidationReport
    from pv_topology.workflow.fact_verification import observe_sources

    doc = ezdxf.new("R2010")
    model_line = doc.modelspace().add_line((0, 0), (2, 1))
    sheet_line = doc.layouts.get("Layout1").add_line((0, 0), (3, 1))
    path = tmp_path / "source.dxf"
    doc.saveas(path)
    inventory = DrawingInventory.from_sources({"main": ("source.dxf", path.read_bytes(), path)})
    model, sheet = inventory.units().values()
    evidence = {
        "E1": dict(id="E1", unit_id=model["unit_id"], bbox=model["bbox"], entity_handles=[model_line.dxf.handle]),
        "E2": dict(id="E2", unit_id=sheet["unit_id"], bbox=sheet["bbox"], entity_handles=[sheet_line.dxf.handle]),
    }

    opened = []
    real_open = source_cache.open_dxf_document

    def counted_open(value):
        opened.append(Path(value))
        return real_open(value)

    monkeypatch.setattr(source_cache, "open_dxf_document", counted_open)
    cache = source_cache.SourceCache()
    sources = observe_sources(inventory, evidence, task_id="task", cache=cache, rules=FACT_RULES)
    monkeypatch.setattr(
        source_cache,
        "build_layout_observation",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("cache miss reopened DXF")),
    )
    report = ValidationReport(None, inventory.inventory_id)
    fact_validation._check_evidence(inventory, evidence, report, sources.shapes, task_id="task", cache=cache)

    assert len(opened) == 1
    assert "INVALID_PRIMITIVE" not in report.blocking
    assert cache.stats()["stores"] >= 2


def _judgment(value, *refs):
    return dict(
        value=value,
        status="confirmed" if value is not None else "unresolved",
        refs=list(refs),
        basis="对照原件核实",
    )


def _pdf_route():
    return wiring.Route(
        code="INV7-01",
        bbox=(-1.0, 0.0, 14.0, 8.0),
        panels=[(0.0, 0.0, 4.0, 8.0), (5.0, 0.0, 9.0, 8.0), (10.0, 0.0, 14.0, 8.0)],
        directed=True,
        seqnos=[],
        label_bbox=(5.0, 4.45, 8.0, 4.95),
        polyline=[(-1.0, 4.0), (14.0, 4.0)],
    )


def _cad_route(*, reverse=False):
    panels = [
        (10.0, 20.0, 18.0, 36.0),
        (20.0, 20.0, 28.0, 36.0),
        (30.0, 20.0, 38.0, 36.0),
    ]
    if reverse:
        panels.reverse()
    return cad_wiring.CadWiringRoute(
        code="INV7-01",
        bbox=(8.0, 20.0, 38.0, 36.0),
        panels=panels,
        directed=True,
        label_bbox=(20.0, 27.0, 26.0, 28.0),
        polyline=[(8.0, 28.0), (38.0, 28.0)],
    )


def _mixed_sources(*, cad_route, origin="b" * 64):
    sources = Observations(
        routes={"U1": [_pdf_route()], "L1": [cad_route]},
        provenance={
            "U1": dict(kind="pdf", source_id="main", origin_sha256="a" * 64,
                       converted_sha256=None),
            "L1": dict(kind="cad", source_id="ref", origin_sha256=origin,
                       converted_sha256=origin),
        },
    )
    sources.cad["L1"] = SimpleNamespace(layout="Model")
    return sources


def _mixed_document():
    evidence = {
        "E1": dict(id="E1", unit_id="U1", bbox=[-1.0, 0.0, 14.0, 8.0], observation="接线"),
    }
    polygons = {
        "M1": [[0.0, 0.0], [4.0, 0.0], [4.0, 8.0], [0.0, 8.0]],
        "M2": [[5.0, 0.0], [9.0, 0.0], [9.0, 8.0], [5.0, 8.0]],
        "M3": [[10.0, 0.0], [14.0, 0.0], [14.0, 8.0], [10.0, 8.0]],
    }
    objects = {
        **{key: dict(id=key, kind="module", refs=["E1"], polygon=polygon)
           for key, polygon in polygons.items()},
        "S1": dict(id="S1", kind="string", refs=["E1"], original_code="INV7-01"),
    }
    doc = dict(
        survey=[dict(unit_id="U1", roles=["wiring"], decision="extract", refs=["E1"], basis="接线")],
        claims=[dict(field="access_diagram", value="pending", refs=["E1"], basis="本期只核接线")],
        relations=[dict(
            id="R1", kind="series", subject="S1",
            membership=_judgment(["M1", "M2", "M3"], "E1"),
            order=_judgment(["M1", "M2", "M3"], "E1"),
            edges=[
                {"from": "M1", "to": "M2", "refs": ["E1"]},
                {"from": "M2", "to": "M3", "refs": ["E1"]},
            ],
        )],
        gaps=[],
    )
    return doc, objects, evidence


def test_mixed_pdf_and_cad_observations_are_corroborated_by_real_verifier():
    sources = _mixed_sources(cad_route=_cad_route())
    doc, objects, evidence = _mixed_document()
    report = ValidationReport(None, "inventory")

    verify_relations(sources, doc, objects, evidence, report, replay=None)

    result = report.diagnostics["cad_corroboration"]
    fields = {(item["subject"], item["field"]): item for item in result["fields"]}
    assert fields["INV7-01", "membership"]["status"] == "supported"
    assert fields["INV7-01", "membership"]["independent_groups"] == 2
    assert fields["INV7-01", "order"]["status"] == "supported"
    assert "CAD_CORROBORATION_CONFLICT" not in report.blocking


def test_mixed_source_conflict_blocks_supported_claim_in_real_verifier():
    sources = _mixed_sources(cad_route=_cad_route(reverse=True))
    doc, objects, evidence = _mixed_document()
    report = ValidationReport(None, "inventory")

    verify_relations(sources, doc, objects, evidence, report, replay=None)

    result = report.diagnostics["cad_corroboration"]
    order = next(item for item in result["fields"] if item["field"] == "order")
    assert order["status"] == "conflict"
    assert "CAD_CORROBORATION_CONFLICT" in report.blocking


def test_duplicate_origin_does_not_count_as_independent_mixed_evidence():
    sources = _mixed_sources(cad_route=_cad_route(), origin="a" * 64)
    doc, objects, evidence = _mixed_document()
    report = ValidationReport(None, "inventory")

    verify_relations(sources, doc, objects, evidence, report, replay=None)

    result = report.diagnostics["cad_corroboration"]
    membership = next(item for item in result["fields"] if item["field"] == "membership")
    assert membership["status"] == "unverifiable"
    assert membership["independent_groups"] == 1
    assert membership["reason"] == "requires_independent_evidence"


def test_route_and_table_on_same_subject_do_not_create_false_subject_conflict():
    row = dict(
        inverter="INV7",
        code="INV7-01",
        mppt="MPPT1",
        terminal="DC1",
        count=3,
        order=1,
        bbox=(20.0, 20.0, 38.0, 40.0),
        unit_id="L1",
        page=None,
        order_status="supported",
        order_scope=(("L1", None, (20.0, 20.0, 38.0, 40.0)),),
    )
    sources = Observations(
        routes={"U1": [_pdf_route()]},
        tables={"U1": [access.Row(**row)], "L1": [access.Row(**row)]},
        provenance={
            "U1": dict(kind="pdf", source_id="main", origin_sha256="a" * 64,
                       converted_sha256=None),
            "L1": dict(kind="cad", source_id="ref", origin_sha256="b" * 64,
                       converted_sha256="b" * 64),
        },
    )
    sources.cad["L1"] = SimpleNamespace(layout="Model")
    doc, objects, evidence = _mixed_document()
    report = ValidationReport(None, "inventory")
    report.diagnostics["fragment"] = dict(eligible_for_delivery=False)

    verify_relations(sources, doc, objects, evidence, report, replay=None)

    result = report.diagnostics["cad_corroboration"]
    fields = {(item["subject"], item["field"]): item for item in result["fields"]}
    assert result["subject_conflicts"] == []
    assert "CAD_SUBJECT_CONFLICT" not in report.blocking
    for field in ("inverter", "mppt", "terminal", "count", "connection_order"):
        assert fields["INV7-01", field]["status"] == "supported"


def test_verify_relations_uses_cad_unresolved_polylines_for_gap_competition():
    competing = cad_wiring.CadUnresolvedRoute(
        reason="duplicate_subject",
        bbox=(0.0, 0.0, 10.0, 10.0),
        panels=[(0.0, 0.0, 4.0, 8.0), (5.0, 0.0, 9.0, 8.0)],
        code="INV7-01",
        label_bboxes=[(0.0, 2.0, 10.0, 4.0)],
        polylines=[[(0.0, 5.0), (10.0, 5.0)]],
        details={"subjects": 2},
    )
    sources = Observations(ambiguous={"L1": [competing]})
    doc, objects, _ = _mixed_document()
    evidence = {
        "E1": dict(id="E1", unit_id="L1", bbox=[0.0, 0.0, 10.0, 10.0], observation="看到候选"),
        "E2": dict(id="E2", unit_id="L1", bbox=[0.0, 20.0, 10.0, 30.0], observation="未覆盖路线"),
    }
    doc["relations"] = [dict(
        id="R1", kind="series", subject="S1",
        membership=_judgment(None, "E1", "E2"),
        order=_judgment(None, "E1"),
        edges=[],
    )]
    doc["gaps"] = [dict(
        target="R1", field="membership", refs=["E2"], candidates=[],
        attempts=["追踪候选路线"], reason="存在同号候选",
    )]
    objects["S1"]["refs"] = ["E1"]
    report = ValidationReport(None, "inventory")

    verify_relations(sources, doc, objects, evidence, report, replay=None)

    assert "GAP_COVERAGE_INCOMPLETE" in report.blocking
    assert "CAD_CORROBORATION_CONFLICT" not in report.blocking


def test_cad_access_rows_supply_valid_occurrence_evidence(tmp_path: Path):
    from pv_topology.workflow import fact_validation
    from pv_topology.workflow.cad_observation import observe_cad_units

    doc = ezdxf.new("R2010")
    _access_table(doc.modelspace(), y0=100, terminal=True, first_count=3)
    path = tmp_path / "access-evidence.dxf"
    doc.saveas(path)
    inventory = DrawingInventory.from_sources({"main": (path.name, path.read_bytes(), path)})
    observations = observe_cad_units(inventory, task_id="evidence")
    observation = observations["L1"]
    table, = observation.access.tables
    evidence = {
        "table": dict(
            id="table", unit_id="L1", bbox=list(table.bbox),
            entity_handles=list(table.evidence["occurrence_ids"]), observation="整张接入表",
        ),
    }
    for index, row in enumerate(table.rows, 1):
        evidence[f"row-{index}"] = dict(
            id=f"row-{index}", unit_id="L1", bbox=list(row.bbox),
            entity_handles=list(row.evidence["occurrence_ids"]), observation="接入表行",
        )
    report = ValidationReport(None, inventory.inventory_id)

    fact_validation._check_evidence(inventory, evidence, report, {}, cad=observations)

    assert report.issues == []
    assert all(table.evidence["title"]["handle"] not in row.evidence["handles"]
               for row in table.rows)
