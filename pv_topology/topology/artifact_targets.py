"""Address business values by their JSON fields without exposing workspace paths."""

from pv_topology.contracts import ARTIFACT_PATHS
from pv_topology.extract.region_extraction import fingerprint


ROLES = (set(ARTIFACT_PATHS) - {"task"}) | {"settings", "region"}


def artifact_address(address, *, allow_digest=False):
    allowed = {"kind", "role", "path"}
    if allow_digest:
        allowed.add("digest")
    path = address.get("path")
    role = address.get("role")
    if set(address) - allowed or not isinstance(role, str) or role not in ROLES:
        raise ValueError(f"Use a business artifact role from {sorted(ROLES)} and a path.")
    if not isinstance(path, list) or not path:
        raise ValueError("An artifact path must be a non-empty JSON array.")
    for part in path:
        if isinstance(part, str) and part:
            continue
        if type(part) is int and part >= 0:
            continue
        if isinstance(part, dict) and part and all(isinstance(v, str) and v for v in part.values()):
            continue
        raise ValueError("Use field names, nonnegative indices or unique object selectors in path.")
    if "digest" in address and not (isinstance(address["digest"], str) and address["digest"]):
        raise ValueError("Artifact dependency digest must be a non-empty string.")
    return address


def artifact_key(address):
    return address["role"], fingerprint(address["path"])


def value_digest(document, path):
    for part in path:
        if isinstance(document, dict) and isinstance(part, str) and part in document:
            document = document[part]
        elif isinstance(document, list) and type(part) is int and part < len(document):
            document = document[part]
        elif isinstance(document, list) and isinstance(part, dict):
            matches = [row for row in document if isinstance(row, dict)
                       and all(row.get(key) == value for key, value in part.items())]
            if len(matches) != 1:
                return None
            document = matches[0]
        else:
            return None
    return fingerprint(document)


def artifact_addresses(records):
    for record in records:
        if not isinstance(record, dict):
            continue
        targets = record.get("target")
        targets = targets if isinstance(targets, list) else [targets]
        dependencies = record.get("depends_on") or []
        if isinstance(dependencies, list):
            targets = [*targets, *dependencies]
        for item in targets:
            if isinstance(item, dict) and item.get("kind") == "artifact":
                yield artifact_address(item, allow_digest=True)


def bind_artifacts(state, addresses, documents):
    state["artifact_digests"] = {
        artifact_key(address): value_digest(documents.get(address["role"]), address["path"])
        for address in addresses
    }
    return state
