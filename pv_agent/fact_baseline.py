"""Freeze and verify an independent drawing in worker-owned storage."""
from dataclasses import asdict, replace
from hashlib import sha256
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from pv_agent.coverage import fact_count_evidence
from pv_topology.contracts.artifacts import fingerprint
from pv_topology.contracts.bundle import build_bundle, read_bundle
from pv_topology.contracts.drawing import encode
from pv_topology.contracts.fact_snapshot import compile_facts
from pv_topology.contracts.facts import facts_digest, normalized_facts, parse_facts
from pv_topology.contracts.station_job import drawing_inputs
from pv_topology.interfaces.compute import measure_stage
from pv_topology.workflow.fact_validation import DrawingInventory, validate
from pv_topology.workspace.engine_proofs import load_engine_proofs
from pv_topology.workspace.fact_replay import load_replay, save_replay
from pv_topology.workspace.fact_sources import task_inventory, verify_review


def _verify(raw: str | bytes, *, context: DrawingInventory, task_id: str, review: Path | None,
            replay_dir: Path | None = None, expected_count: int | None = None, count_store=None,
            engine_proofs: dict | None = None, cache=None):
    replay = scripts = None
    if replay_dir is not None:
        replay, scripts = load_replay(replay_dir)
    with measure_stage("verification"):
        report = validate(raw, context=context, task_id=task_id, replay=replay, engine_proofs=engine_proofs,
                          cache=cache)
    if report.blocking:
        raise ValueError(", ".join(report.blocking))
    if review is None:
        raise ValueError("SOURCE_REVIEW_REQUIRED")
    facts = parse_facts(raw)
    with measure_stage("receipt"):
        observation = verify_review(review, context, task_id, facts, report,
                                    replay_id=replay.replay_id if replay else None, cache=cache)
    independent = observation["independent"]
    if count_store is not None:
        expected_count, recorded, history = fact_count_evidence(
            count_store, task_id, context, expected_count, independent["observation_id"] if independent else None
        )
        if recorded != independent or history != observation["count_record"]:
            raise ValueError("SOURCE_REVIEW_COUNT_MISMATCH")
    elif independent or observation["count_record"]:
        raise ValueError("SOURCE_REVIEW_COUNT_STORE_REQUIRED")
    if observation["expected_count"] != expected_count:
        raise ValueError("SOURCE_REVIEW_COUNT_MISMATCH")
    receipt = dict(task_id=task_id, inventory_id=context.inventory_id, facts_digest=report.facts_digest,
                   rules=report.rules, review=observation, review_id=review.stem,
                   verification=report.verification, requirements=report.requirements,
                   checked=report.checked, not_checked=report.not_checked)
    if paths := report.diagnostics.get("undirected_paths"):
        receipt["undirected_paths"] = paths
    if references := report.diagnostics.get("plan_references"):
        receipt["plan_references"] = json.loads(encode(references))
    if replay:
        receipt["replay_id"] = replay.replay_id
    return dict(receipt=receipt, facts=facts), replay, scripts


def freeze_baseline(path: Path, raw: str | bytes, *, context: DrawingInventory, task_id: str, review: Path | None,
                    replay_dir: Path | None = None, expected_count: int | None = None, count_store=None,
                    proof_root: Path | None = None):
    engine_proofs = load_engine_proofs(proof_root, raw) if proof_root is not None else None
    record, replay, scripts = _verify(raw, context=context, task_id=task_id, review=review, replay_dir=replay_dir,
                                      expected_count=expected_count, count_store=count_store,
                                      engine_proofs=engine_proofs)
    if replay:
        save_replay(path.parent, replay, scripts)
    _save(path, record)
    return record["receipt"]


def _save(path, record):
    receipt = record["receipt"]
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / "record.json"
        staged.write_text(json.dumps(record, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        try:
            path.hardlink_to(staged)
        except FileExistsError:
            previous = json.loads(path.read_bytes())
            if previous["receipt"] != receipt:
                raise ValueError("BASELINE_CONFLICT") from None
            if facts_digest(previous["facts"]) != receipt["facts_digest"]:
                raise ValueError("BASELINE_CORRUPTED") from None


def persist_fact_baseline(store, pending) -> Path:
    if (not isinstance(pending, dict) or not isinstance(pending.get("receipt"), dict)
            or not isinstance(pending.get("facts"), dict)
            or facts_digest(pending["facts"]) != pending["receipt"].get("facts_digest")):
        raise ValueError("BASELINE_CORRUPTED")
    path = store.root / "facts" / "baseline.json"
    _save(path, pending)
    return path


def revision_inventory(context, settings):
    parent = settings._fact_parent
    if not parent:
        return context
    if parent.facts["inventory_id"] != context.inventory_id:
        raise ValueError("REVISION_SOURCE_MISMATCH")
    return replace(context, parent_version=parent.version)


def fact_delivery(store, task_id, expected, raw, review_id, replay_id, *, settings, recovering=False,
                  cache=None, persist=True):
    from .delivery import AcceptedFacts

    task = store.read_task(task_id)
    inputs = store.station_inputs(task_id, task)
    source = Path(task["sources"]["main"]["source"])
    parent = settings._fact_parent
    if settings.revision_finding and parent is None:
        raise ValueError("REVISION_REQUIRES_PARENT")
    with measure_stage("inventory"):
        context = revision_inventory(task_inventory(task), settings)
    files = drawing_inputs(inputs)["files"]
    if {Path(k).stem: row["sha256"] for k, row in files.items()} != context.hashes:
        raise ValueError("INCOMPLETE_SOURCE_SET")
    root = store.root / "facts"
    for token in (review_id, replay_id) if replay_id is not None else (review_id,):
        if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token):
            raise ValueError("INVALID_EVIDENCE_ID")
    review = root / "fact-reviews" / f"{review_id}.json"
    if not review.is_file():
        raise ValueError("SOURCE_REVIEW_REQUIRED")
    folder = root / "fact-replays" / replay_id if replay_id else None
    if folder and not folder.is_dir():
        raise ValueError("REPLAY_UNKNOWN")
    engine_proofs = load_engine_proofs(root, raw)
    record, replay, scripts = _verify(raw, context=context, task_id=task_id, review=review, replay_dir=folder,
                                      expected_count=expected, count_store=store, engine_proofs=engine_proofs,
                                      cache=cache)
    from pv_topology.workflow.engine_facts import verify_engine_proof_state

    for proof in engine_proofs.values():
        with measure_stage("engine_replay"):
            problem = verify_engine_proof_state(store, task_id, proof)
        if problem:
            raise ValueError(f"ENGINE_PROOF_STALE: {problem}")
    receipt = record["receipt"]
    record["facts"] = normalized_facts(record["facts"])
    snapshot = compile_facts(dict(inputs, files=files), context.units(), record["facts"], receipt,
                             namespace=parent.namespace if parent else None)
    if parent:
        revision = parent.verify(snapshot, receipt["review"]["difference_basis"])
        receipt["revision"] = snapshot.evidence["source_reviews"][0]["revision"] = revision
    archive = {"baseline.json": encode(record)}
    for proof_id, proof in sorted(engine_proofs.items()):
        archive[f"engine-{proof_id}.json"] = encode(proof)
    if replay:
        archive.update({"replay.json": encode(asdict(replay)), "scripts.tar.gz": scripts})
    snapshot.evidence["source_reviews"][0]["archive"] = {
        name: dict(sha256=sha256(data).hexdigest(), size=len(data)) for name, data in archive.items()
    }
    with measure_stage("bundle"):
        bundle = build_bundle(inputs["job_id"], snapshot, inputs["created_at"])
        read_bundle(bundle)
    path = root / "baseline.json"
    pending = None
    if recovering:
        if json.loads(path.read_bytes()) != record:
            raise ValueError("BASELINE_CORRUPTED")
    elif persist:
        _save(path, record)
    else:
        pending = record
    return AcceptedFacts(
        inputs_digest=fingerprint(inputs), snapshot=snapshot, version=bundle["manifest.json"]["version"],
        status=snapshot.report["status"], input_hashes=context.hashes,
        result=dict(task_id=task_id, source=source.name), decision=receipt["review"]["basis"],
        provenance=dict(baseline=fingerprint(receipt), review_id=review_id, replay_id=replay_id),
        archive={f"{review_id}/{name}": data for name, data in archive.items()},
        pending_baseline=pending,
    )
