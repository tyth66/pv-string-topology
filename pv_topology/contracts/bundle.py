"""Build one versioned public topology from a selected extraction snapshot."""

import hashlib
import json
from pathlib import Path

from .integrity import validate_references
from .snapshot import StationSnapshot
from .drawing import encode


def build_bundle(job_id, snapshot: StationSnapshot, created_at):
    bodies = snapshot.bodies()
    version = snapshot.version(job_id, created_at)
    common = dict(schema_version="2.0", version=version)
    bundle = {}
    artifacts = []
    for role, body in bodies.items():
        name = role + ".json"
        bundle[name] = {**common, **body}
        raw = encode(bundle[name])
        artifacts.append(dict(file=name, role=role, sha256=hashlib.sha256(raw).hexdigest(), size_bytes=len(raw)))
    bundle["manifest.json"] = dict(
        **common,
        job_id=job_id,
        created_at=created_at,
        source_uids=[s["uid"] for s in bodies["evidence"]["sources"]],
        booklets=[
            {
                "uid": row["uid"],
                "booklet_id": row["booklet_id"],
                "source_uids": list(row["source_uids"]),
                "status": row["status"],
            }
            for row in bodies["topology"].get("booklets", [])
        ],
        artifacts=artifacts,
    )
    return bundle


def read_delivery_directory(directory: Path, *, version=None) -> StationSnapshot:
    files = {name: json.loads((directory / name).read_bytes()) for name in
             ("manifest.json", "topology.json", "issues.json", "evidence.json", "report.json")}
    if version is not None and files["manifest.json"]["version"] != version:
        raise ValueError("Delivery version differs from run report")
    return read_bundle(files)


def read_bundle(bundle, *, preview=False):
    """Verify a downloaded 2.0 snapshot, including the content-derived version."""
    manifest = bundle["manifest.json"]
    version = manifest["version"]
    roles = {"topology", "evidence", "issues", "report"}
    if manifest["schema_version"] != "2.0" or len(manifest["artifacts"]) != len(roles):
        raise ValueError("Invalid 2.0 manifest")
    bodies = {}
    for entry in manifest["artifacts"]:
        role = entry["role"]
        if role not in roles or role in bodies or entry["file"] != role + ".json":
            raise ValueError("Unexpected bundle artifact")
        document = bundle[entry["file"]]
        raw = encode(document)
        if len(raw) != entry["size_bytes"] or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
            raise ValueError("Bundle digest mismatch")
        if document["version"] != version or document["schema_version"] != "2.0":
            raise ValueError("Mixed bundle versions")
        bodies[role] = {k: v for k, v in document.items() if k not in ("version", "schema_version")}
    snapshot = StationSnapshot(**bodies)
    if snapshot.version(manifest["job_id"], manifest["created_at"]) != version:
        raise ValueError("Snapshot version mismatch")
    if manifest["source_uids"] != [s["uid"] for s in bodies["evidence"]["sources"]]:
        raise ValueError("Source list mismatch")
    if manifest.get("booklets", []) != bodies["topology"].get("booklets", []):
        raise ValueError("Booklet list mismatch")
    report = bodies["report"]
    if preview:
        if report["status"] != "preview" or bundle.get("version", version) != version:
            raise ValueError("Invalid preview identity")
    else:
        issues = bodies["issues"]["issues"]
        expected = "completed_with_unresolved" if issues else "completed"
        if (bundle.get("preview") or report["status"] != expected or report["unresolved_count"] != len(issues)
                or any(i["status"] != "unresolved" for i in issues)):
            raise ValueError("Inconsistent delivery quality")
        validate_references(bodies)
    return snapshot
