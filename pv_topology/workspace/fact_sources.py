"""Content-addressed source records kept outside the investigation sandbox."""
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
import re

from pv_topology.contracts.artifacts import fingerprint
from pv_topology.contracts.facts import parse_facts
from pv_topology.workflow.fact_inventory import DrawingInventory
from pv_topology.workflow.fact_sources import check_sources, coverage_gaps, render_original, view_requests
from pv_topology.workflow.fact_validation import RULES, validate
from .engine_proofs import load_engine_proofs
from .fact_replay import load_replay
from .io import read_json, write_json_atomic


def task_inventory(task):
    sources = {}
    names = ["main", *sorted(set(task["sources"]) - {"main"})]
    for index, key in enumerate(names):
        row = task["sources"][key]
        path = Path(row["source"])
        drawing = Path(row["drawing"])
        name = ("drawing" if not index else f"ref{index-1}") + path.suffix.lower()
        data = path.read_bytes()
        if sha256(data).hexdigest() != row["sha256"] or (
            drawing != path and sha256(drawing.read_bytes()).hexdigest() != row["drawing_sha256"]
        ):
            raise ValueError("INVENTORY_MISMATCH")
        sources[key] = (name, data, drawing if drawing.suffix.lower() == ".dxf" else None)
    return DrawingInventory.from_sources(sources)


def observe_drawing(root: Path, context, task_id, unit_id, *, bbox=None, scale=2):
    unit = context.units().get(unit_id)
    if not unit:
        raise ValueError("Unknown drawing unit")
    view, image = render_original(context, unit, bbox=bbox, scale=scale)
    record = dict(task_id=task_id, inventory_id=context.inventory_id, view=view)
    view_id = fingerprint(record)
    write_json_atomic(root / "fact-views" / f"{view_id}.json", record)
    result = dict(view, view_id=view_id)
    if not view["can_cite"] and "page" in view:
        result.update(view_requests(context.units(), {unit_id: [view["bbox"]]}))
    return result, image


def _load_view(root, view_id, task_id, inventory_id):
    if not isinstance(view_id, str) or not re.fullmatch("[a-f0-9]{64}", view_id):
        raise ValueError("SOURCE_VIEW_UNKNOWN")
    path = root / "fact-views" / f"{view_id}.json"
    if not path.is_file():
        raise ValueError("SOURCE_VIEW_UNKNOWN")
    record = read_json(path)
    if fingerprint(record) != view_id or record["task_id"] != task_id or record["inventory_id"] != inventory_id:
        raise ValueError("SOURCE_VIEW_MISMATCH")
    return record["view"]


def _observations(root, context, task_id):
    ids = sorted(path.stem for path in (root / "fact-views").glob("*.json"))
    return {key: view for key in ids if (view := _load_view(root, key, task_id, context.inventory_id))["can_cite"]}


def source_coverage(root: Path, context, task_id):
    observations = _observations(root, context, task_id)
    units = context.units()
    _, gaps = coverage_gaps(units, observations.values())
    result = dict(complete=not gaps, missing_units=len(gaps), view_count=len(observations),
                  **view_requests(units, gaps))
    if not gaps:
        result["coverage_id"] = fingerprint(list(observations))
    return result


def review_sources(root: Path, context, raw, *, task_id, view_ids=None, coverage_id=None, facts_digest, basis,
                   expected_count=None, independent=None, difference_basis="", replay_id=None, count_record=None):
    replay = None
    if replay_id is not None:
        if not re.fullmatch("[a-f0-9]{64}", replay_id):
            raise ValueError("REPLAY_UNKNOWN")
        folder = root / "fact-replays" / replay_id
        if not folder.is_dir():
            raise ValueError("REPLAY_UNKNOWN")
        replay, _ = load_replay(folder)
    engine_proofs = load_engine_proofs(root, raw)
    report = validate(raw, context=context, task_id=task_id, replay=replay, engine_proofs=engine_proofs)
    if set(report.blocking) - {"REPLAY_REQUIRED"}:
        return asdict(report)
    if facts_digest != report.facts_digest:
        raise ValueError("FACTS_CHANGED")
    if not isinstance(basis, str) or not basis.strip():
        raise ValueError("A source review requires an observation")
    if (view_ids is None) == (coverage_id is None):
        raise ValueError("Provide either view_ids or coverage_id")
    if coverage_id is not None:
        observations = _observations(root, context, task_id)
        if fingerprint(list(observations)) != coverage_id:
            raise ValueError("SOURCE_COVERAGE_CHANGED")
        views = list(observations.values())
    else:
        views = [_load_view(root, key, task_id, context.inventory_id) for key in sorted(set(view_ids))]
    review = dict(task_id=task_id, inventory_id=context.inventory_id, rules=RULES, facts_digest=facts_digest,
                  views=views, basis=basis, expected_count=expected_count, independent=independent,
                  difference_basis=difference_basis, count_record=count_record)
    check_sources(report, context, parse_facts(raw), review)
    if set(report.blocking) - {"REPLAY_REQUIRED"}:
        return asdict(report)
    review_id = fingerprint(review)
    write_json_atomic(root / "fact-reviews" / f"{review_id}.json", review)
    result = dict(asdict(report), review_id=review_id)
    if replay:
        result["replay_id"] = replay.replay_id
    return result


def verify_review(path: Path, context, task_id, doc, report):
    review = read_json(path)
    if (fingerprint(review) != path.stem or review["task_id"] != task_id or review["rules"] != RULES
            or review["inventory_id"] != context.inventory_id or review["facts_digest"] != report.facts_digest
            or not review["basis"].strip()):
        raise ValueError("SOURCE_REVIEW_MISMATCH")
    check_sources(report, context, doc, review)
    if report.blocking:
        raise ValueError(", ".join(report.blocking))
    return review
