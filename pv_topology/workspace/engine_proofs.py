"""Content-addressed engine provenance kept in worker-owned fact directories."""
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from pv_topology.contracts.artifacts import fingerprint
from pv_topology.contracts.facts import parse_facts


def save_engine_proof(root: Path, proof: dict) -> str:
    proof_id = fingerprint(proof)
    folder = Path(root) / "engine-proofs"
    folder.mkdir(parents=True, exist_ok=True)
    data = json.dumps(proof, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2).encode("utf-8")
    with TemporaryDirectory(dir=folder) as tmp:
        staged = Path(tmp) / "proof.json"
        staged.write_bytes(data)
        target = folder / f"{proof_id}.json"
        try:
            target.hardlink_to(staged)
        except FileExistsError:
            if target.read_bytes() != data:
                raise ValueError("ENGINE_PROOF_CORRUPTED") from None
    return proof_id


def load_engine_proofs(root: Path, raw) -> dict[str, dict]:
    try:
        doc = parse_facts(raw) if isinstance(raw, (str, bytes)) else raw
    except (ValueError, TypeError):
        return {}
    if not isinstance(doc, dict):
        return {}
    proofs: dict[str, dict] = {}
    for job in doc.get("computations") or []:
        if not isinstance(job, dict) or job.get("source") != "engine":
            continue
        proof_id = job.get("proof_id")
        if not isinstance(proof_id, str) or not re.fullmatch("[0-9a-f]{64}", proof_id):
            continue
        root_path = Path(root)
        candidates = [root_path / "engine-proofs" / f"{proof_id}.json",
                      root_path / f"engine-{proof_id}.json"]
        if root_path.parent.name == "fact-replays":
            candidates.append(root_path.parent.parent / "engine-proofs" / f"{proof_id}.json")
        path = next((item for item in candidates if item.is_file()), None)
        if path is None:
            continue
        try:
            proof = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        proofs[proof_id] = proof
    return proofs
