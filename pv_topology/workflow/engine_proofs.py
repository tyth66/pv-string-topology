"""Trusted provenance for engineering values exported from the extraction engine."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import pv_topology
from pv_topology.contracts.artifacts import fingerprint


PROOF_SCHEMA = "engine-proof/2"


def engine_source_sha256() -> str:
    """Identify the installed pv_topology engine implementation without importing the agent."""
    root = Path(pv_topology.__file__).parent
    digest = sha256()
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def build_engine_proof(*, task_id: str, context, candidate_id: str | None, artifacts: dict,
                       decisions: dict, fields: dict, bindings: dict,
                       candidate_snapshot: dict | None = None) -> tuple[str, dict]:
    proof = {
        "schema": PROOF_SCHEMA,
        "task_id": task_id,
        "inventory_id": context.inventory_id,
        "engine_sha256": engine_source_sha256(),
        "inputs": dict(context.hashes),
        "candidate_id": candidate_id,
        "artifacts_digest": fingerprint(artifacts),
        "decisions_digest": fingerprint(decisions),
        "fields": fields,
        "bindings": bindings,
    }
    if candidate_snapshot is not None:
        proof["candidate_snapshot"] = candidate_snapshot
    return fingerprint(proof), proof
