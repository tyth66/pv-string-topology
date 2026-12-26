"""P4-1A acceptance checks for compact source observations and DXF reuse."""
from __future__ import annotations

import gc
import json
import math
import struct
from pathlib import Path
from tempfile import TemporaryDirectory
import weakref

import ezdxf
import ezdxf.recover
import pymupdf
import pytest

from pv_topology.extract.sources import pdf_page
from pv_topology.workflow import fact_validation, fact_verification
from pv_topology.workflow.fact_inventory import DrawingInventory
from pv_topology.workflow.fact_validation import ValidationReport, _check_evidence
from pv_topology.workflow.fact_verification import observe_sources
from pv_topology.workflow.source_cache import (
    PageObservation,
    ShapeIndex,
    SourceCache,
    SourceCacheKey,
    estimate_nbytes,
    source_cache_key,
)


def _pdf_bytes() -> bytes:
    with pymupdf.open() as document:
        first = document.new_page(width=200, height=120)
        first.draw_rect(pymupdf.Rect(10, 10, 30, 20))
        first.draw_rect(pymupdf.Rect(40, 30, 80, 60))
        second = document.new_page(width=200, height=120)
        second.draw_rect(pymupdf.Rect(50, 20, 90, 70))
        second.draw_rect(pymupdf.Rect(100, 40, 140, 80))
        return document.tobytes()


def _cache_key(task_id: str = "task") -> SourceCacheKey:
    return SourceCacheKey(
        task_id=task_id,
        source_id="main",
        original_sha256="a" * 64,
        converted_sha256=None,
        location=("page", 1),
        transform=("pdf_display_pt", (0.0, 0.0, 200.0, 120.0), 0),
        parser="pdf-page-observer/1",
        rules="drawing-facts/1",
    )


def _dxf_path(tmp_path, name: str):
    path = tmp_path / name
    document = ezdxf.new()
    model = document.modelspace().add_lwpolyline(
        [(0, 0), (80, 0), (80, 40), (0, 40)], close=True
    )
    second = document.layouts.new("Second")
    detail = second.add_lwpolyline([(10, 10), (30, 10), (30, 20), (10, 20)], close=True)
    document.saveas(path)
    return path, model.dxf.handle, detail.dxf.handle


def test_compact_shape_index_preserves_overwrite_precision_and_missing_failure():
    coordinates = (
        -0.0,
        math.nextafter(1.0, 2.0),
        1.2345678901234567,
        math.nextafter(1.0, 0.0),
    )
    paths = [
        {"seqno": 2**64 - 1, "bbox_pt": [4.0, 5.0, 6.0, 7.0]},
        {"seqno": 7, "bbox_pt": [1.0, 2.0, 3.0, 4.0]},
        {"seqno": 0, "bbox_pt": [0.0, 0.0, 0.0, 0.0]},
        {"seqno": 7, "bbox_pt": coordinates},
        {"seqno": 2**63, "bbox_pt": [8.0, 9.0, 10.0, 11.0]},
    ]

    index = ShapeIndex.from_paths(paths)

    assert len(index) == 4
    assert list(index) == [0, 7, 2**63, 2**64 - 1]
    assert struct.pack("!4d", *index[7]) == struct.pack("!4d", *coordinates)
    assert 2**63 in index
    assert 6 not in index
    with pytest.raises(KeyError):
        index[6]
    assert index.select([7, 6, 2**64 - 1]) == {
        7: coordinates,
        2**64 - 1: (4.0, 5.0, 6.0, 7.0),
    }


def test_compact_shape_index_memory_and_cache_accounting_are_truthful():
    count = 20_000
    paths = [
        {
            "seqno": 3 * number + 1,
            "bbox_pt": [number + 0.125, number + 0.25, number + 10.5, number + 10.75],
        }
        for number in range(count)
    ]
    index = ShapeIndex.from_paths(paths)
    raw_payload = count * (8 + 4 * 8)
    index_bytes = estimate_nbytes(index)

    assert raw_payload <= index_bytes <= raw_payload + 4096

    observation = PageObservation(
        shapes=index,
        words=[],
        routes=[],
        ambiguous=[],
        blocks=[],
        signals=[],
    )
    observation_bytes = estimate_nbytes(observation)
    cache = SourceCache(max_bytes=observation_bytes)
    key = _cache_key()

    assert cache.put(key, observation)
    assert cache.stats()["bytes"] == observation_bytes
    assert cache.stats()["peak_bytes"] == observation_bytes

    rejected = SourceCache(max_bytes=observation_bytes - 1)
    assert not rejected.put(key, observation)
    assert rejected.stats()["bytes"] == 0
    assert rejected.stats()["rejections"] == 1


def test_observe_sources_keeps_compact_index_and_filters_selected_shapes(monkeypatch):
    pdf = _pdf_bytes()
    context = DrawingInventory.from_bytes(pdf)
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        records = [pdf_page(page, True) for page in document]
    selected = {}
    for unit, record in zip(("U1", "U2"), records, strict=True):
        path = next(item for item in record["paths"] if item["seqno"] == 1)
        selected[unit] = (path["seqno"], tuple(path["bbox_pt"]))
    assert selected["U1"][1] != selected["U2"][1]

    calls = []
    original = fact_verification.pdf_page

    def counted(page, detailed, *args, **kwargs):
        calls.append(page.number + 1)
        return original(page, detailed, *args, **kwargs)

    monkeypatch.setattr(fact_verification, "pdf_page", counted)
    cache = SourceCache()
    evidence = {
        unit: {"unit_id": unit, "seqnos": [selected[unit][0]]}
        for unit in selected
    }

    first = observe_sources(context, evidence, task_id="task", cache=cache)
    assert calls == [1, 2]
    assert first.shapes == {unit: {seqno: bounds} for unit, (seqno, bounds) in selected.items()}

    keys = [
        source_cache_key(context, context.units()[unit], task_id="task", rules=fact_validation.RULES)
        for unit in ("U1", "U2")
    ]
    cached = [cache.lookup(key)[0] for key in keys]
    assert all(isinstance(observation.shapes, ShapeIndex) for observation in cached)
    assert [len(observation.shapes) for observation in cached] == [2, 2]

    calls.clear()
    second = observe_sources(context, evidence, task_id="task", cache=cache)
    assert calls == []
    assert second.shapes == first.shapes


def test_evidence_replacement_prompt_keeps_same_issue_and_missing_shape_fails():
    context = DrawingInventory.from_bytes(_pdf_bytes())
    shapes = observe_sources(
        context,
        {"E1": {"unit_id": "U1", "seqnos": [1]}},
        task_id="cold",
    )
    actual = list(shapes.shapes["U1"][1])
    evidence = {
        "E1": {"id": "E1", "unit_id": "U1", "bbox": [0.0, 0.0, 20.0, 20.0], "seqnos": [1]}
    }

    def check(task_id, source_shapes, row):
        report = ValidationReport(scope=None, inventory_id=context.inventory_id)
        _check_evidence(
            context,
            {"E1": row},
            report,
            source_shapes.shapes,
            task_id=task_id,
        )
        return report

    cache = SourceCache()
    cached_shapes = observe_sources(
        context,
        {"E1": {"unit_id": "U1", "seqnos": [1]}},
        task_id="warm",
        cache=cache,
    )
    wrong = check("warm", cached_shapes, evidence["E1"])
    cold_wrong = check("cold", shapes, evidence["E1"])
    assert wrong.issues == cold_wrong.issues
    assert len(wrong.issues) == 1
    issue = wrong.issues[0]
    assert issue["code"] == "INVALID_PRIMITIVE"
    assert issue["targets"] == ["E1", "U1"]
    assert issue["observed"] == 1
    assert issue["refs"] == ["E1"]

    corrected = dict(evidence["E1"], bbox=actual)
    assert check("warm", cached_shapes, corrected).issues == []
    missing = dict(evidence["E1"], seqnos=[999_999])
    missing_issue = check("warm", cached_shapes, missing).issues
    assert len(missing_issue) == 1
    assert missing_issue[0]["observed"] == 999_999


def test_dxf_evidence_check_reuses_one_document_per_source_and_releases_it(monkeypatch):
    with TemporaryDirectory() as directory:
        path, model_handle, detail_handle = _dxf_path(Path(directory), "drawing.dxf")
        inventory = DrawingInventory.from_sources({"main": ("drawing.dxf", path.read_bytes(), path)})
        layouts = [
            unit for unit in inventory.units().values()
            if unit.get("layout") in {"Model", "Second"}
        ]
        assert len(layouts) == 2
        handles = {"Model": model_handle, "Second": detail_handle}
        evidence = {
            f"E{index}": {
                "id": f"E{index}",
                "unit_id": unit["unit_id"],
                "bbox": unit["bbox"],
                "entity_handles": [handles[unit["layout"]]],
            }
            for index, unit in enumerate(layouts, 1)
        }

        original = ezdxf.recover.readfile
        documents = []

        def counted(source):
            document, audit = original(source)
            documents.append(weakref.ref(document))
            return document, audit

        monkeypatch.setattr(ezdxf.recover, "readfile", counted)
        cache = SourceCache()
        report = ValidationReport(scope=None, inventory_id=inventory.inventory_id)
        _check_evidence(
            inventory,
            evidence,
            report,
            {},
            task_id="task",
            cache=cache,
        )
        assert report.issues == []
        assert len(documents) == 1
        assert cache.stats()["stores"] == 2
        assert cache.stats()["entries"] == 2
        gc.collect()
        assert all(reference() is None for reference in documents)

        documents.clear()
        second = ValidationReport(scope=None, inventory_id=inventory.inventory_id)
        _check_evidence(
            inventory,
            evidence,
            second,
            {},
            task_id="task",
            cache=cache,
        )
        assert second.issues == []
        assert documents == []

        cold = ValidationReport(scope=None, inventory_id=inventory.inventory_id)
        _check_evidence(inventory, evidence, cold, {}, task_id="cold")
        assert cold.issues == []
        assert len(documents) == 1
        gc.collect()
        assert all(reference() is None for reference in documents)


def test_inventory_loads_each_cad_source_once_without_retaining_documents(tmp_path, monkeypatch):
    paths = [_dxf_path(tmp_path, f"drawing-{index}.dxf")[0] for index in range(2)]
    original = ezdxf.recover.readfile
    documents = []

    def counted(source):
        document, audit = original(source)
        documents.append(weakref.ref(document))
        return document, audit

    monkeypatch.setattr(ezdxf.recover, "readfile", counted)
    sources = {
        key: (path.name, path.read_bytes(), path)
        for key, path in zip(("main", "ref1"), paths, strict=True)
    }
    inventory = DrawingInventory.from_sources(sources)
    layouts = [unit for unit in inventory.units().values() if "layout" in unit]

    assert len(layouts) == 6
    assert len(documents) == 2
    gc.collect()
    assert all(reference() is None for reference in documents)


def test_review_reuses_original_pixels_but_rechecks_coverage_and_metadata(tmp_path, monkeypatch):
    from pv_topology.workflow import fact_sources
    from pv_topology.workspace.fact_sources import observe_drawing, review_sources, verify_review
    from pv_topology.contracts.facts import facts_digest
    from pv_topology.workflow.fact_validation import validate
    from test_engineering_verification import PDF, candidate

    context = DrawingInventory.from_bytes(PDF)
    cache = context.source_cache
    doc = candidate()
    raw = json.dumps(doc)
    view_ids = [observe_drawing(tmp_path, context, "task", unit)[0]["view_id"] for unit in context.units()]
    render = fact_sources.render_original
    renders = []

    def counted(ctx, unit, **kwargs):
        renders.append(unit["unit_id"])
        return render(ctx, unit, **kwargs)

    monkeypatch.setattr(fact_sources, "render_original", counted)
    kwargs = dict(task_id="task", facts_digest=facts_digest(doc), basis="全册对照", cache=cache)
    reviewed = review_sources(tmp_path, context, raw, view_ids=view_ids, **kwargs)
    assert sorted(renders) == ["U1", "U2"]
    path = tmp_path / "fact-reviews" / (reviewed["review_id"] + ".json")
    report = validate(raw, context=context, task_id="task", cache=cache)
    receipt = verify_review(path, context, "task", doc, report, cache=cache)
    assert len(renders) == 2
    partial = review_sources(tmp_path, context, raw, view_ids=view_ids[:1], **kwargs)
    assert "review_id" not in partial
    assert any(issue["code"] == "INCOMPLETE_PAGE_VIEW" for issue in partial["issues"])
    receipt["views"][0]["png_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="SOURCE_REVIEW_IMAGE_MISMATCH"):
        fact_sources.check_sources(report, context, doc, receipt, cache=cache)
    cache.clear()
    report = validate(raw, context=context, task_id="task", cache=cache)
    verify_review(path, context, "task", doc, report, cache=cache)
    assert len(renders) == 4


def test_worker_view_reuses_only_its_own_unmodified_render_receipt(monkeypatch):
    from pv_topology.workflow import fact_sources
    from test_engineering_verification import PDF

    context = DrawingInventory.from_bytes(PDF)
    cache = context.source_cache
    doc = {"objects": [], "evidence": []}
    views = [fact_sources.render_review_view(context, unit, bbox=None, scale=1, task_id="A", cache=cache)[0]
             for unit in context.units().values()]
    review = dict(views=views, task_id="A", expected_count=None, independent=None, count_record=None)
    renders = []
    original = fact_sources.render_original

    def render(ctx, unit, **kwargs):
        renders.append(unit["unit_id"])
        return original(ctx, unit, **kwargs)

    monkeypatch.setattr(fact_sources, "render_original", render)

    def verify(receipt):
        report = ValidationReport(None, context.inventory_id)
        fact_sources.check_sources(report, context, doc, receipt, cache=cache)
        assert not report.issues

    verify(review)
    assert not renders
    view = views[0]
    digest = view["png_sha256"]
    view["png_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="SOURCE_REVIEW_IMAGE_MISMATCH"):
        verify(review)
    assert not renders
    view["png_sha256"] = digest
    verify(dict(review, task_id="B"))
    assert renders == ["U1", "U2"]
    view["bbox"][2] /= 2
    with pytest.raises(ValueError, match="SOURCE_REVIEW_IMAGE_MISMATCH"):
        verify(review)
    assert renders == ["U1", "U2", "U1"]
    view["bbox"][2] *= 2
    cache.clear()
    verify(review)
    assert renders[-2:] == ["U1", "U2"]


def test_evicting_live_entry_after_miss_history_rollover(monkeypatch):
    from dataclasses import replace
    from pv_topology.workflow import source_cache
    from test_engineering_verification import PDF

    monkeypatch.setattr(source_cache, "_KNOWN_LIMIT", 2)
    ctx = DrawingInventory.from_bytes(PDF)
    cache = source_cache.SourceCache(max_bytes=1)
    page = source_cache.source_cache_key(ctx, ctx.units()["U1"])
    cache.put(page, "old", nbytes=1)
    for crop in ("a", "b", "c"):
        key = replace(page, location=("image", crop))
        assert cache.get(key) is None
    cache.put(key, "new", nbytes=1)
    assert cache.get(key) == "new"
    assert cache.get(page) is None


@pytest.mark.parametrize("units", [["L1"], ["U1", "L1", "U2"]])
def test_oversize_batch_does_not_rerender_unscaled_layouts(monkeypatch, units):
    from pv_topology.interfaces import operations

    draws = []
    monkeypatch.setattr(operations, "task_store", lambda: None)
    monkeypatch.setattr(operations, "VIEW_IMAGE_BUDGET", 800)

    def render(store, task_id, name, bbox, scale, overlay):
        draws.append(name)
        if name == "L1":
            return {"unit_id": name, "meta": {"kind": "layout"},
                    "data": bytes(800 if len(units) == 1 else 300)}
        return {"unit_id": name, "meta": {"kind": "page", "scale": scale}, "data": bytes(int(400*scale))}

    monkeypatch.setattr(operations, "render_unit", render)
    records = operations._fit_views("task", units, None, 2, False)
    assert [item["unit_id"] for item in records] == units
    assert draws.count("L1") == 1
    if len(units) == 1:
        with pytest.raises(ValueError, match="Image exceeds"):
            operations.view_unit("task", "L1")
    else:
        assert draws.count("U1") > 1
        assert operations._image_size(records) <= operations.VIEW_IMAGE_BUDGET
