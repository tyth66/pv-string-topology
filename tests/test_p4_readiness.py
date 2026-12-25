"""Delivery readiness, source-review receipts and cache wiring for P4-5B."""
from copy import deepcopy
import json

import pymupdf
import pytest

from pv_agent.delivery import recover_delivery
from pv_agent.fact_baseline import fact_delivery, persist_fact_baseline
from pv_topology import tools
from pv_topology.contracts.association import associate, validate_mapping
from pv_topology.contracts.bundle import build_bundle, read_bundle
from pv_topology.contracts.fact_snapshot import quality_summary
from pv_topology.contracts.snapshot import StationSnapshot
from pv_topology.workflow.fact_sources import render_original
from pv_topology.workflow.fact_validation import validate
from pv_topology.workflow.source_cache import SourceCache
from pv_topology.workspace.fact_sources import (
    observe_drawing, persist_review, persist_view, review_sources, task_inventory,
)
from pv_topology.workspace.io import read_json, write_json_atomic
from test_agent_gateway import _settings
from test_engineering_verification import PDF, candidate, devices


def _raster_only_pdf():
    with pymupdf.open(stream=PDF) as source, pymupdf.open() as pdf:
        for page in source:
            target = pdf.new_page(width=page.rect.width, height=page.rect.height)
            target.insert_image(target.rect, pixmap=page.get_pixmap())
        return pdf.tobytes()


def _workspace(tmp_path, data):
    root = tmp_path / "work"
    root.mkdir()
    path = root / "drawing.pdf"
    path.write_bytes(data)
    store = tools.TaskStore(root)
    task = tools.discover(store, path)["task_id"]
    context = task_inventory(store.read_task(task))
    return store, task, context, root / "facts"


def _view_ids(fact_root, context, task):
    return [observe_drawing(fact_root, context, task, unit)[0]["view_id"] for unit in context.units()]


def _accepted(tmp_path, data=None, *, cache=None, persist=False):
    store, task, context, fact_root = _workspace(tmp_path, data or PDF)
    doc = candidate()
    doc["inventory_id"] = context.inventory_id
    raw = json.dumps(doc)
    report = validate(raw, context=context, task_id=task)
    views = _view_ids(fact_root, context, task)
    review = review_sources(fact_root, context, raw, task_id=task, view_ids=views,
                            facts_digest=report.facts_digest, basis="核对全册走线和接入",
                            cache=cache, persist=persist)
    assert "review_id" in review, review
    review_id = review["review_id"]
    if not persist:
        assert persist_review(fact_root, review.pop("pending_review")) == review_id
    delivery = fact_delivery(store, task, None, raw, review_id, None,
                             settings=_settings(), cache=cache, persist=False)
    return store, task, context, fact_root, delivery


def test_quality_summary_separates_work_review_and_delivery_states():
    complete = dict(total=16, confirmed=16, unresolved=0, not_checked=0, missing=0, contradicted=0)
    local = quality_summary(complete, checked=["electrical"], not_checked=["source_review", "publication"])
    assert local["classification"] == "local_work"
    assert local["delivery_ready"] is False and local["effective_delivery"] is False

    reviewed = quality_summary(complete, checked=["electrical", "source_review"],
                               not_checked=["publication"], reviewed=True)
    assert reviewed["classification"] == "source_review"
    assert reviewed["delivery_ready"] is True and reviewed["effective_delivery"] is False
    assert reviewed["fields"]["confirmed"] == 16
    assert reviewed["rules"]["not_checked"] == ["publication"]

    complete_delivery = quality_summary(complete, issues=[], checked=["electrical", "source_review"],
                                        not_checked=["publication"], reviewed=True, delivery_status="completed")
    assert complete_delivery["classification"] == "complete_delivery"
    assert complete_delivery["effective_delivery"] is True

    unresolved = dict(total=16, confirmed=14, unresolved=2, not_checked=0, missing=0, contradicted=0)
    qualified = quality_summary(unresolved, issues=[{"severity": "unresolved"}], reviewed=True,
                                delivery_status="completed_with_unresolved")
    assert qualified["classification"] == "qualified_unresolved_delivery"
    assert qualified["delivery_ready"] is True and qualified["effective_delivery"] is True


def test_zero_supported_fields_without_gaps_cannot_be_upgraded():
    unsupported = dict(total=16, confirmed=0, unresolved=0, not_checked=16, missing=0, contradicted=0)
    review = quality_summary(unsupported, checked=["electrical", "source_review"],
                             not_checked=["publication"], reviewed=True)
    assert review["classification"] == "source_review"
    assert review["delivery_ready"] is False
    assert review["effective_delivery"] is False

    delivery = quality_summary(unsupported, issues=[], checked=["electrical", "source_review"],
                               not_checked=["publication"], reviewed=True, delivery_status="completed")
    assert delivery["classification"] == "incomplete"
    assert delivery["delivery_ready"] is False
    assert delivery["effective_delivery"] is False

    gaps_only = dict(total=16, confirmed=0, unresolved=16, not_checked=0, missing=0, contradicted=0)
    blocked = quality_summary(gaps_only, issues=[], reviewed=True,
                              delivery_status="completed_with_unresolved")
    assert blocked["classification"] == "incomplete"
    assert blocked["delivery_ready"] is False and blocked["effective_delivery"] is False

    empirical = dict(total=2108, confirmed=0, unresolved=444, not_checked=1664,
                     missing=0, contradicted=0)
    p3 = quality_summary(empirical, issues=[{"severity": "unresolved"}] * 444, reviewed=True,
                         delivery_status="completed_with_unresolved")
    assert p3["classification"] == "incomplete"
    assert p3["delivery_ready"] is False and p3["effective_delivery"] is False
    assert p3["fields"]["confirmed"] == 0 and p3["fields"]["not_checked"] == 1664
    assert p3["issues"] == {"blocking": 0, "unresolved": 444}

    unresolved_with_unchecked = dict(total=18, confirmed=12, unresolved=2, not_checked=4,
                                     missing=0, contradicted=0)
    readable = quality_summary(unresolved_with_unchecked, issues=[{"severity": "unresolved"}], reviewed=True,
                               delivery_status="completed_with_unresolved")
    assert readable["classification"] == "qualified_unresolved_delivery"
    assert readable["delivery_ready"] is True and readable["effective_delivery"] is True
    assert readable["fields"]["confirmed"] == 12 and readable["fields"]["not_checked"] == 4


def test_zero_support_review_keeps_receipt_but_delivery_is_not_qualified(tmp_path):
    data = _raster_only_pdf()
    store, task, context, fact_root = _workspace(tmp_path, data)
    doc = candidate()
    doc["inventory_id"] = context.inventory_id
    for row in doc["evidence"]:
        row.pop("seqnos", None)
        row.pop("entity_handles", None)
    raw = json.dumps(doc)
    report = validate(raw, context=context, task_id=task)
    assert not report.blocking
    assert report.requirements == dict(total=16, confirmed=0, not_checked=16, unresolved=0,
                                       missing=0, contradicted=0)
    assert not [issue for issue in report.issues if issue["severity"] in {"blocking", "unresolved"}]

    review = review_sources(fact_root, context, raw, task_id=task, view_ids=_view_ids(fact_root, context, task),
                            facts_digest=report.facts_digest, basis="复核空白栅格页", persist=False)
    assert review["review_id"]
    assert review["quality"]["classification"] == "source_review"
    assert review["quality"]["delivery_ready"] is False
    assert review["quality"]["effective_delivery"] is False
    assert not (fact_root / "fact-reviews").exists()
    pending = review.pop("pending_review")
    persist_review(fact_root, pending)

    delivery = fact_delivery(store, task, None, raw, review["review_id"], None,
                             settings=_settings(), cache=SourceCache(), persist=False)
    assert delivery.acceptance()["confirmed_fields"] == 0
    assert delivery.acceptance()["not_checked_fields"] == 16
    assert delivery.acceptance()["quality"]["classification"] == "incomplete"
    assert delivery.acceptance()["quality"]["delivery_ready"] is False
    assert delivery.acceptance()["quality"]["effective_delivery"] is False
    assert not (fact_root / "baseline.json").exists()


def test_persist_view_is_the_parent_write_boundary(tmp_path):
    _, task, context, fact_root = _workspace(tmp_path, PDF)
    view, _ = render_original(context, context.units()["U1"], scale=0.5)
    assert not view["can_cite"] and not (fact_root / "fact-views").exists()

    result = persist_view(fact_root, context, task, view)
    saved = read_json(fact_root / "fact-views" / f"{result['view_id']}.json")
    assert saved == dict(task_id=task, inventory_id=context.inventory_id, view=view)
    assert result["view_id"] not in view and result["next_views"]
    assert persist_view(fact_root, context, task, view) == result


def test_review_and_delivery_persist_split_and_share_cache(tmp_path):
    store, task, context, fact_root = _workspace(tmp_path, PDF)
    cache = SourceCache()
    doc = candidate()
    doc["inventory_id"] = context.inventory_id
    raw = json.dumps(doc)
    report = validate(raw, context=context, task_id=task)
    views = _view_ids(fact_root, context, task)

    reviewed = review_sources(fact_root, context, raw, task_id=task, view_ids=views,
                              facts_digest=report.facts_digest, basis="整站复核", cache=cache, persist=False)
    assert "pending_review" in reviewed and reviewed["quality"]["classification"] == "source_review"
    assert reviewed["quality"]["delivery_ready"] is True
    assert reviewed["quality"]["effective_delivery"] is False
    assert "source_review" in reviewed["quality"]["rules"]["checked"]
    assert "publication" in reviewed["quality"]["rules"]["not_checked"]
    assert cache.stats()["stores"] == len(context.units()) + len(views)

    pending = reviewed.pop("pending_review")
    review_id = persist_review(fact_root, pending)
    assert review_id == reviewed["review_id"]
    record = read_json(fact_root / "fact-reviews" / f"{review_id}.json")
    assert record == pending["record"]
    assert persist_review(fact_root, pending) == review_id
    with pytest.raises(ValueError, match="SOURCE_REVIEW_MISMATCH"):
        persist_review(fact_root, {"review_id": "0" * 64, "record": pending["record"]})

    before_paths = {path.relative_to(fact_root) for path in fact_root.rglob("*") if path.is_file()}
    stores_before = cache.stats()["stores"]
    delivery = fact_delivery(store, task, None, raw, review_id, None,
                             settings=_settings(), cache=cache, persist=False)
    after_paths = {path.relative_to(fact_root) for path in fact_root.rglob("*") if path.is_file()}
    assert after_paths == before_paths
    assert not (fact_root / "baseline.json").exists()
    assert cache.stats()["stores"] == stores_before
    assert cache.stats()["hits"] >= len(context.units()) + len(views)
    assert delivery.pending_baseline is not None
    assert "pending_baseline" not in delivery.model_dump()
    assert delivery.snapshot.report["quality"] == delivery.acceptance()["quality"]
    assert delivery.acceptance()["quality"]["classification"] == "complete_delivery"
    assert delivery.acceptance()["quality"]["effective_delivery"] is True

    tampered = deepcopy(delivery.pending_baseline)
    tampered["facts"]["relations"][0]["subject"] = "changed"
    with pytest.raises(ValueError, match="BASELINE_CORRUPTED"):
        persist_fact_baseline(store, tampered)
    assert not (fact_root / "baseline.json").exists()
    persist_fact_baseline(store, delivery.pending_baseline)
    persist_fact_baseline(store, delivery.pending_baseline)
    assert (fact_root / "baseline.json").is_file()
    write_json_atomic(store.root / "accepted.json", delivery.model_dump(mode="json"))
    restored, errors = recover_delivery(store.root, task, None, _settings())
    assert not errors
    assert restored is not None and restored.snapshot == delivery.snapshot


def test_zero_supported_snapshot_never_attaches_components(tmp_path):
    _, _, _, _, delivery = _accepted(tmp_path, persist=True)
    snapshot = deepcopy(delivery.snapshot)
    for rows in snapshot.topology["relations"].values():
        for row in rows:
            if "source_checks" in row:
                row["source_checks"] = {name: "not_checked" for name in row["source_checks"]}
            if "membership_reverse_status" in row:
                row["membership_reverse_status"] = "insufficient"
    proof = snapshot.evidence["source_reviews"][0]
    proof["requirements"] = dict(total=16, confirmed=0, not_checked=16, unresolved=0,
                                 missing=0, contradicted=0)
    summary = quality_summary(proof["requirements"], issues=snapshot.issues["issues"],
                              checked=proof.get("checked", ()), not_checked=proof.get("not_checked", ()),
                              reviewed=True, delivery_status=snapshot.report["status"])
    assert summary["classification"] == "incomplete"
    assert summary["effective_delivery"] is False

    mapping = associate(snapshot, devices(), drawing_version=delivery.version)
    validate_mapping(mapping, snapshot, devices())
    assert mapping["summary"]["attached_modules"] == 0
    assert all(not row["module_uids"] for row in mapping["strings"].values())


def test_legacy_station_one_snapshot_remains_readable(tmp_path):
    _, task, _, _, delivery = _accepted(tmp_path, persist=True)
    bodies = deepcopy(delivery.snapshot.bodies())
    for rows in bodies["topology"]["relations"].values():
        for row in rows:
            row.pop("source_checks", None)
            row.pop("membership_reverse_status", None)
    proof = bodies["evidence"]["source_reviews"][0]
    proof["rules"] = "drawing-facts/station-1"
    for key in ("requirements", "checked", "not_checked"):
        proof.pop(key, None)
    bodies["report"].pop("quality", None)
    bundle = build_bundle(task, StationSnapshot(**bodies), "2026-12-22T00:00:00Z")
    restored = read_bundle(bundle)
    assert restored.topology == bodies["topology"]
    assert "quality" not in restored.report
    legacy = delivery.model_copy(update={"snapshot": restored})
    acceptance = legacy.acceptance()
    assert acceptance["confirmed_fields"] == 16
    assert acceptance["quality"]["classification"] == "complete_delivery"

