"""Page observations, bounded reuse and local validation equivalence."""
from copy import deepcopy
from dataclasses import asdict, replace
import json

import pymupdf

from pv_topology.workflow.fact_inventory import DrawingInventory
from pv_topology.workflow.fact_validation import RULES, diagnose, validate
from pv_topology.workflow.fact_verification import observe_sources
from pv_topology.workflow.source_cache import (
    DXF_OBSERVER_VERSION,
    PDF_OBSERVER_VERSION,
    SourceCache,
    estimate_nbytes,
    source_cache_key,
    stats_delta,
)
from pv_topology.extract.sources import pdf_page
from test_engineering_verification import PDF, candidate, corrupt, rows


def _key(context, unit_id="U1", *, task_id="task", rules=RULES):
    return source_cache_key(context, context.units()[unit_id], task_id=task_id, rules=rules)


def _issue_pairs(report):
    return sorted((issue["code"], tuple(issue["targets"])) for issue in report.issues)


def _authoritative(result):
    data = asdict(result) if not isinstance(result, dict) else result
    return {key: data[key] for key in (
        "scope", "inventory_id", "facts_digest", "rules", "focus", "issues", "requirements",
        "verification", "checked", "not_checked",
    )}


def test_cache_key_isolates_task_source_conversion_location_transform_parser_and_rules():
    context = DrawingInventory.from_bytes(PDF)
    base = _key(context)
    assert base.original_sha256 == context.hashes["main"]
    assert base.converted_sha256 is None
    assert base.location == ("page", 1)
    assert base.transform == ("pdf_display_pt", tuple(float(x) for x in context.units()["U1"]["bbox"]), 0)
    assert base.parser == PDF_OBSERVER_VERSION
    assert base.rules == RULES

    assert _key(context, task_id="other") != base
    assert _key(context, unit_id="U2") != base
    assert _key(context, rules="drawing-facts/next") != base
    assert source_cache_key(
        replace(context, hashes={"main": "1" * 64}), context.units()["U1"], task_id="task", rules=RULES
    ) != base
    assert source_cache_key(
        replace(context, converted={"main": "converted"}), context.units()["U1"], task_id="task", rules=RULES
    ) != base

    units = {name: dict(unit) for name, unit in context.units().items()}
    units["U1"]["bbox"] = [0, 0, 999, 999]
    assert source_cache_key(replace(context, _units=units), units["U1"], task_id="task", rules=RULES) != base
    assert replace(base, parser=PDF_OBSERVER_VERSION + "-next") != base

    layout = dict(unit_id="L1", source_id="main", layout="Model", drawing_unit="mm", bbox=[0, 0, 200, 100])
    layout_key = source_cache_key(context, layout, task_id="task")
    assert layout_key.location == ("layout", "Model")
    assert layout_key.parser == DXF_OBSERVER_VERSION


def test_cache_bounds_memory_and_reports_miss_reasons():
    context = DrawingInventory.from_bytes(PDF)
    base = _key(context)
    cache = SourceCache()
    assert cache.put(base, {"value": 1})

    assert cache.lookup(_key(context, task_id="other")) == (None, "cold")
    assert cache.lookup(source_cache_key(
        replace(context, hashes={"main": "1" * 64}), context.units()["U1"], task_id="task", rules=RULES
    )) == (None, "source_changed")
    assert cache.lookup(source_cache_key(
        replace(context, converted={"main": "converted"}), context.units()["U1"], task_id="task", rules=RULES
    )) == (None, "converted_changed")
    units = {name: dict(unit) for name, unit in context.units().items()}
    units["U1"]["bbox"] = [0, 0, 999, 999]
    assert cache.lookup(source_cache_key(
        replace(context, _units=units), units["U1"], task_id="task", rules=RULES
    )) == (None, "transform_changed")
    assert cache.lookup(replace(base, parser=PDF_OBSERVER_VERSION + "-next")) == (None, "parser_changed")
    assert cache.lookup(_key(context, rules="drawing-facts/next")) == (None, "rules_changed")
    assert cache.lookup(_key(context, unit_id="U2")) == (None, "cold")

    value = {"blob": "x" * 200}
    size = estimate_nbytes(value)
    bounded = SourceCache(max_bytes=size)
    first = _key(context, task_id="evict")
    second = _key(context, unit_id="U2", task_id="evict")
    assert bounded.put(first, value)
    assert bounded.put(second, value)
    assert bounded.lookup(first) == (None, "evicted")
    assert bounded.lookup(second)[0] is value
    bounded.clear()
    assert bounded.lookup(second) == (None, "cleared")
    assert bounded.stats()["peak_bytes"] >= size
    assert bounded.stats()["evictions"] == 1

    rejected = SourceCache(max_bytes=size - 1)
    assert not rejected.put(first, value)
    assert rejected.lookup(first) == (None, "rejected")
    assert rejected.stats()["rejections"] == 1

    before = cache.stats()
    third = _key(context, task_id="metrics")
    cache.put(third, value)
    cache.lookup(third)
    cache.lookup(_key(context, unit_id="U2", task_id="metrics"))
    delta = stats_delta(before, cache.stats())
    assert delta["stores"] == 1
    assert delta["hits"] == 1
    assert delta["misses"] == 1
    assert delta["miss_reasons"] == {"cold": 1}


def test_page_cache_keeps_full_shapes_and_words_and_slices_per_candidate(monkeypatch):
    context = DrawingInventory.from_bytes(PDF)
    with pymupdf.open(stream=PDF) as pdf:
        records = {f"U{index}": pdf_page(page, True) for index, page in enumerate(pdf, 1)}
    seqnos = [path["seqno"] for path in records["U1"]["paths"]]
    assert len(seqnos) >= 2
    bboxes = {path["seqno"]: tuple(path["bbox_pt"]) for path in records["U1"]["paths"]}

    from pv_topology.workflow import fact_verification

    original = fact_verification.pdf_page
    calls = []

    def counted(page, detailed, *args, **kwargs):
        calls.append(page.number + 1)
        return original(page, detailed, *args, **kwargs)

    monkeypatch.setattr(fact_verification, "pdf_page", counted)
    cache = SourceCache()
    first = observe_sources(
        context, {"E1": {"unit_id": "U1", "seqnos": [seqnos[0]]}}, task_id="task", cache=cache, rules=RULES
    )
    assert calls == [1, 2]
    assert first.words == {unit: record["words"] for unit, record in records.items()}
    assert first.shapes["U1"] == {seqnos[0]: bboxes[seqnos[0]]}
    cached = cache.lookup(_key(context))[0]
    assert cached is not None
    assert set(cached.shapes) == set(bboxes)

    calls.clear()
    second = observe_sources(
        context, {"E1": {"unit_id": "U1", "seqnos": [seqnos[1]]}}, task_id="task", cache=cache, rules=RULES
    )
    assert calls == []
    assert second.shapes["U1"] == {seqnos[1]: bboxes[seqnos[1]]}


def test_validate_is_uncached_diagnose_uses_context_cache_and_can_disable(monkeypatch):
    context = DrawingInventory.from_bytes(PDF)
    raw = json.dumps(candidate())
    from pv_topology.workflow import fact_verification

    original = fact_verification.pdf_page
    calls = []

    def counted(page, detailed, *args, **kwargs):
        calls.append(page.number + 1)
        return original(page, detailed, *args, **kwargs)

    monkeypatch.setattr(fact_verification, "pdf_page", counted)
    validate(raw, context=context, scope="Ser07", task_id="task")
    assert len(calls) == 2
    assert context.source_cache.stats()["hits"] == context.source_cache.stats()["misses"] == 0

    explicit = SourceCache()
    validate(raw, context=context, scope="Ser07", task_id="task", cache=explicit)
    assert explicit.stats()["stores"] == 2

    calls.clear()
    result = diagnose(raw, context=context, scope="Ser07", task_id="task")
    assert len(calls) == 2
    assert result["diagnostics"]["cache_enabled"] is True
    assert result["diagnostics"]["cache"]["stores"] == 2

    calls.clear()
    result = diagnose(raw, context=context, scope="Ser07", task_id="task")
    assert calls == []
    assert result["diagnostics"]["cache"]["hits"] == 2
    assert result["diagnostics"]["previous_ms"] is None
    assert result["diagnostics"]["current_ms"] > 0

    calls.clear()
    result = diagnose(raw, context=context, scope="Ser07", task_id="other")
    assert len(calls) == 2
    assert result["diagnostics"]["cache"]["misses"] == 2
    assert result["diagnostics"]["cache"]["miss_reasons"] == {"cold": 2}

    calls.clear()
    result = diagnose(raw, context=context, scope="Ser07", task_id="other", use_cache=False)
    assert len(calls) == 2
    assert result["diagnostics"]["cache_enabled"] is False
    assert result["diagnostics"]["cache"] is None
    assert replace(context, parent_version="parent").source_cache is context.source_cache


def test_diagnose_dual_draft_reuses_cache_and_matches_independent_validation():
    before_doc = candidate()
    after_doc = candidate()
    corrupt(after_doc, "edges")
    before_raw = json.dumps(before_doc)
    after_raw = json.dumps(after_doc)
    context = DrawingInventory.from_bytes(PDF)
    result = diagnose(after_raw, context=context, scope="Ser07", task_id="task", previous=before_raw)
    assert result["diagnostics"]["cache"]["misses"] == 2
    assert result["diagnostics"]["cache"]["hits"] == 2
    assert result["diagnostics"]["previous_ms"] > 0
    assert result["diagnostics"]["elapsed_ms"] >= max(
        result["diagnostics"]["current_ms"], result["diagnostics"]["previous_ms"]
    )

    independent_before = validate(before_raw, context=DrawingInventory.from_bytes(PDF), scope="Ser07")
    independent_after = validate(after_raw, context=DrawingInventory.from_bytes(PDF), scope="Ser07")
    assert _authoritative(result) == _authoritative(independent_after)
    left = {issue["issue_id"] for issue in independent_before.issues}
    right = {issue["issue_id"] for issue in independent_after.issues}
    assert result["delta"]["added"] == sorted(right - left)
    assert result["delta"]["absent"] == sorted(left - right)
    assert result["delta"]["persisting"] == sorted(left & right)


def test_cold_warm_cleared_and_new_context_authoritative_fields_match():
    raw = json.dumps(candidate())
    context = DrawingInventory.from_bytes(PDF)
    cold = diagnose(raw, context=context, scope="Ser07", task_id="task")
    warm = diagnose(raw, context=context, scope="Ser07", task_id="task")
    context.source_cache.clear()
    cleared = diagnose(raw, context=context, scope="Ser07", task_id="task")
    restored = diagnose(raw, context=DrawingInventory.from_bytes(PDF), scope="Ser07", task_id="task")

    authority = _authoritative(cold)
    for result in (warm, cleared, restored):
        assert _authoritative(result) == authority
    assert cold["diagnostics"]["cache"]["miss_reasons"] == {"cold": 2}
    assert warm["diagnostics"]["cache"]["hits"] == 2
    assert cleared["diagnostics"]["cache"]["miss_reasons"] == {"cleared": 2}
    assert restored["diagnostics"]["cache"]["miss_reasons"] == {"cold": 2}


def test_scoped_validation_keeps_global_uniqueness_and_focus_denominator():
    doc = candidate()
    series = rows(doc, "series")
    connections = rows(doc, "string_connections")
    doc["objects"].append(dict(id="S09", kind="string", refs=["E-R08"], original_code="INV3-09"))
    doc["relations"].append(dict(
        id="Ser09", subject="S09", kind="series",
        membership=dict(deepcopy(series[1]["membership"]), value=["m07"]),
        order=dict(deepcopy(series[1]["order"]), value=["m07"]),
        edges=[],
    ))
    duplicate = deepcopy(connections[1])
    duplicate.update(id="C09", subject="S09")
    doc["relations"].append(duplicate)

    context = DrawingInventory.from_bytes(PDF)
    report = validate(json.dumps(doc), context=context, scope="Ser07")
    codes = {issue["code"] for issue in report.issues}
    assert report.diagnostics["mode"] == "local"
    assert {"MODULE_MULTIPLE_MEMBERSHIP", "TERMINAL_OCCUPIED", "DUPLICATE_CONNECTION_ORDER"} <= codes
    assert report.requirements["total"] == 6
    for code in ("MODULE_MULTIPLE_MEMBERSHIP", "TERMINAL_OCCUPIED", "DUPLICATE_CONNECTION_ORDER"):
        issue = next(item for item in report.issues if item["code"] == code)
        assert {"S08", "S09"} <= set(issue["targets"])

    missing_order = candidate()
    del rows(missing_order, "string_connections")[0]["connection_order"]
    report = validate(json.dumps(missing_order), context=context, scope="Ser07")
    assert report.requirements["total"] == 6
    assert report.requirements["missing"] == 1
    assert "MISSING_CONNECTION_ORDER" in {issue["code"] for issue in report.issues}


def test_scoped_validation_falls_back_when_dependency_boundary_is_unclear():
    context = DrawingInventory.from_bytes(PDF)
    shared = candidate()
    next(obj for obj in shared["objects"] if obj["id"] == "S08")["original_code"] = "INV3-07"
    report = validate(json.dumps(shared), context=context, scope="Ser07")
    full = validate(json.dumps(shared), context=context)
    counts = {"U1": {"routes": 2, "members": 12}, "U2": {"access_rows": 2, "declared_modules": 12}}
    assert report.diagnostics == {"mode": "full", "fallback_reason": "shared_string_label", "source_counts": counts}
    assert report.focus is None
    assert _issue_pairs(report) == _issue_pairs(full)

    duplicate = candidate()
    duplicate["survey"][1].update(decision="reference", duplicate_of="U1")
    report = validate(json.dumps(duplicate), context=context, scope="Ser07")
    full = validate(json.dumps(duplicate), context=context)
    assert report.diagnostics == {
        "mode": "full", "fallback_reason": "duplicate_source_declared", "source_counts": counts,
    }
    assert report.focus is None
    assert _issue_pairs(report) == _issue_pairs(full)


def test_layout_observation_cache_reuses_bounds_and_invalidates(tmp_path, monkeypatch):
    import ezdxf
    from test_fact_delivery import access_pdf

    path = tmp_path / "main.dxf"
    cad = ezdxf.new()
    frame = cad.modelspace().add_lwpolyline([(0, 0), (200, 0), (200, 100), (0, 100)], close=True)
    cad.saveas(path)
    inventory = DrawingInventory.from_sources({"main": ("drawing.dxf", path.read_bytes(), path)})
    model = next(unit for unit in inventory.units().values() if unit.get("layout") == "Model")
    assert source_cache_key(inventory, model, task_id="task").location == ("layout", "Model")

    doc = access_pdf(tmp_path / "book.pdf")
    doc["inventory_id"] = inventory.inventory_id
    doc["evidence"] = [
        dict(id=row["id"], unit_id=model["unit_id"], bbox=model["bbox"], observation="模型空间")
        for row in doc["evidence"]
    ]
    doc["evidence"][0]["entity_handles"] = [frame.dxf.handle]
    raw = json.dumps(doc)

    calls = []
    from pv_topology.workflow import source_cache
    original = source_cache.build_layout_observation

    def counted(path, layout, *, document):
        calls.append(layout)
        return original(path, layout, document=document)

    monkeypatch.setattr(source_cache, "build_layout_observation", counted)
    cache = SourceCache()
    first = validate(raw, context=inventory, scope="S1", task_id="task", cache=cache)
    second = validate(raw, context=inventory, scope="S1", task_id="task", cache=cache)
    assert "INVALID_PRIMITIVE" not in first.blocking
    assert "INVALID_PRIMITIVE" not in second.blocking
    layouts = [unit["layout"] for unit in inventory.units().values()]
    assert calls == layouts

    changed = replace(inventory, converted={"main": "changed"})
    validate(raw, context=changed, scope="S1", task_id="task", cache=cache)
    assert calls == layouts * 2
    assert cache.stats()["miss_reasons"].get("converted_changed") == len(layouts)
