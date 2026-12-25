"""Compare declared engineering values to clean-run outputs without executing user code."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import re

from pv_topology.contracts.artifacts import fingerprint
from pv_topology.contracts.facts import parse_replay_output
from .engine_proofs import PROOF_SCHEMA, engine_source_sha256


@dataclass(frozen=True)
class ReplayRecord:
    task_id: str
    inventory_id: str
    facts_digest: str
    rules: str
    scripts_sha256: str
    environment: dict
    results: dict[str, dict]

    @property
    def replay_id(self):
        return fingerprint(asdict(self))


_FIELDS = {
    "relations": ("membership", "order", "inverter", "mppt", "terminal", "connection_order", "target", "edges"),
    "objects": ("polygon", "declared_module_count", "original_code", "inferred_code", "label_status",
                "label_basis", "name", "model", "usage_status"),
    "evidence": ("bbox", "seqnos", "entity_handles"),
}

_RELATION_JUDGMENTS = ("membership", "order", "inverter", "mppt", "terminal", "connection_order", "target")


def workspace_file(name, extension):
    return isinstance(name, str) and bool(re.fullmatch(r"(?:\w[\w.-]*/)*\w[\w.-]*\." + extension, name))


def fact_targets(doc):
    values = {}
    for section, names in _FIELDS.items():
        for row in doc[section]:
            key = row["id"].replace("~", "~0").replace("/", "~1")
            for name in names:
                value = row.get(name)
                if isinstance(value, dict):
                    value = value["value"]
                if name == "edges" and value is not None:
                    value = [[e["from"], e["to"]] for e in value]
                if value is not None:
                    values[f"/{section}/{key}/{name}"] = value
    return values


def _path_part(value):
    return value.replace("~", "~0").replace("/", "~1")


def fact_bindings(doc):
    """Bind each targetable field to its owning object identity and evidence dependencies."""
    bindings = {}
    for row in doc["relations"]:
        rid = _path_part(row["id"])
        for name in _FIELDS["relations"]:
            raw = row.get(name)
            value = raw.get("value") if isinstance(raw, dict) else raw
            if name == "edges":
                if value is None:
                    continue
                bindings[f"/relations/{rid}/{name}"] = {
                    "kind": row["kind"], "subject": row["subject"],
                    "refs": sorted(([edge["from"], edge["to"], sorted(edge.get("refs") or [])]
                                    for edge in value), key=lambda item: (item[0], item[1], item[2])),
                }
                continue
            if value is None:
                continue
            binding = {"kind": row["kind"], "subject": row["subject"]}
            if isinstance(raw, dict):
                binding.update(status=raw.get("status"), method=raw.get("method"),
                               refs=sorted(set(raw.get("refs") or [])))
                if "direction" in raw:
                    binding["direction"] = raw.get("direction")
            bindings[f"/relations/{rid}/{name}"] = binding
    for row in doc["objects"]:
        oid = _path_part(row["id"])
        for name in _FIELDS["objects"]:
            if row.get(name) is None:
                continue
            bindings[f"/objects/{oid}/{name}"] = {
                "kind": row["kind"], "refs": sorted(set(row.get("refs") or [])),
            }
    for row in doc["evidence"]:
        eid = _path_part(row["id"])
        for name in _FIELDS["evidence"]:
            if row.get(name) is None:
                continue
            bindings[f"/evidence/{eid}/{name}"] = {"unit_id": row["unit_id"]}
    return bindings


def output_value(result):
    return result.get("value") if isinstance(result, dict) else result


def check_program_identity(report, replay, path, identity):
    """An optional location is emitted by the program, never supplied by the fact author."""
    if replay is None:
        return
    for job, fields in replay.results.items():
        if path not in fields:
            continue
        result = fields[path]
        if identity is None:
            report.issue("REPLAY_LOCATION_REQUIRED", job, fields=[path], identity=path)
        elif isinstance(result, dict):
            allowed = {"value", "identity"} | ({"hints"} if "hints" in result else set())
            if (result.keys() != allowed or "identity" not in result
                    or fingerprint(result["identity"]) != fingerprint(identity)):
                report.issue("REPLAY_TARGET", job, fields=[path], identity=path,
                             expected=identity, observed=result.get("identity"))


def _invalid_fields(job, targets, filenames):
    argv = job["argv"]
    paths = job["fact_paths"]
    outputs = job["outputs"]
    valid = {
        "archive": job["archive"] == "scripts",
        "lock": job["lock"] == "sandbox",
        "inputs": job["inputs"] == filenames,
        "argv": (len(argv) >= 2 and argv[0] == "python" and workspace_file(argv[1], "py")
                 and not any("\0" in arg for arg in argv)),
        "outputs": (len(outputs) == 1 and re.fullmatch(r"\w[\w.-]*\.json", outputs[0])
                    and outputs[0] != "facts.json"),
        "fact_paths": len(paths) == len(set(paths)) and set(paths) <= targets.keys(),
    }
    return [name for name, ok in valid.items() if not ok]


def _matches(path, expected, observed):
    if isinstance(expected, list):
        if not isinstance(observed, list) or len(expected) != len(observed):
            return False
        if path.endswith(("/membership", "/seqnos", "/edges", "/entity_handles")):
            return sorted(map(fingerprint, expected)) == sorted(map(fingerprint, observed))
        return all(_matches(path, a, b) for a, b in zip(expected, observed))
    if path.endswith(("/bbox", "/polygon")) and type(expected) in (float, int):
        return type(observed) in (float, int) and observed == expected
    return type(expected) is type(observed) and expected == observed


def compare_outputs(left_raw, right_raw):
    left, right = parse_replay_output(left_raw), parse_replay_output(right_raw)
    for path in sorted(left.keys() | right.keys()):
        parts = path.split("/")
        if (len(parts) != 4 or parts[0] or not parts[2] or re.search(r"~(?![01])", parts[2])
                or parts[3] not in _FIELDS.get(parts[1], ())):
            raise ValueError(f"Unknown computation fact path: {path}")
    shared = left.keys() & right.keys()
    changed = {p: dict(left=left[p], right=right[p]) for p in sorted(shared)
               if not _matches(p, left[p], right[p])}
    return dict(unchanged=len(shared) - len(changed), changed=changed,
                removed={p: left[p] for p in sorted(left.keys() - right.keys())},
                added={p: right[p] for p in sorted(right.keys() - left.keys())})


def _check_engine_computations(jobs, report, task_id, context, engine_proofs, targets, bindings_current):
    ok = True
    for index, job in jobs:
        proof_id = job.get("proof_id")
        proof = engine_proofs.get(proof_id) if isinstance(engine_proofs, dict) else None
        fields_path = [f"/computations/{index}/proof_id"]
        if not isinstance(proof, dict):
            report.issue("ENGINE_PROOF_UNKNOWN", job["id"], fields=fields_path, proof_id=proof_id)
            ok = False
            continue
        if proof.get("schema") != PROOF_SCHEMA or fingerprint(proof) != proof_id:
            report.issue("ENGINE_PROOF_CORRUPTED", job["id"], fields=fields_path)
            ok = False
            continue
        if proof.get("task_id") != task_id or proof.get("inventory_id") != context.inventory_id:
            report.issue("ENGINE_PROOF_BINDING", job["id"], fields=fields_path, reason="Task or inventory differs")
            ok = False
            continue
        if proof.get("engine_sha256") != engine_source_sha256():
            report.issue("ENGINE_PROOF_STALE", job["id"], fields=fields_path, reason="Engine implementation changed")
            ok = False
            continue
        if proof.get("inputs") != context.hashes:
            report.issue("ENGINE_PROOF_BINDING", job["id"], fields=fields_path, reason="Original inputs changed")
            ok = False
            continue
        fields = proof.get("fields")
        if not isinstance(fields, dict) or not all(isinstance(name, str) for name in fields):
            report.issue("ENGINE_PROOF_CORRUPTED", job["id"], fields=fields_path)
            ok = False
            continue
        bindings = proof.get("bindings")
        if not isinstance(bindings, dict) or not all(
                isinstance(name, str) and isinstance(value, dict) for name, value in bindings.items()):
            report.issue("ENGINE_PROOF_CORRUPTED", job["id"], fields=fields_path)
            ok = False
            continue
        paths = job["fact_paths"]
        unknown = sorted(path for path in paths if path not in fields or path not in bindings)
        if unknown:
            report.issue("ENGINE_PROOF_FIELDS", job["id"], fields=[f"/computations/{index}/fact_paths"], unknown=unknown)
            ok = False
            continue
        for path in paths:
            if path not in targets:
                report.issue("ENGINE_PROOF_FIELDS", job["id"], identity=path, fields=[path],
                             reason="Field is not present in submitted facts")
                ok = False
                continue
            if not _matches(path, fields[path], targets[path]):
                report.issue("ENGINE_PROOF_MISMATCH", job["id"], identity=path, fields=[path],
                             expected=fields[path], observed=targets[path])
                ok = False
            if bindings[path] != bindings_current.get(path):
                report.issue("ENGINE_PROOF_TARGET", job["id"], identity=path, fields=[path],
                             expected=bindings[path], observed=bindings_current.get(path))
                ok = False
    return ok


def check_computed_methods(doc, report):
    supported = {path for job in doc["computations"] for path in job.get("fact_paths") or []}
    for row in doc["relations"]:
        if not isinstance(row, dict):
            continue
        rid = _path_part(row["id"])
        for name in _RELATION_JUDGMENTS:
            value = row.get(name)
            if isinstance(value, dict) and value.get("method") == "computed" and value.get("value") is not None:
                path = f"/relations/{rid}/{name}"
                if path not in supported:
                    report.issue("COMPUTED_WITHOUT_PROOF", row["id"], fields=[path], identity=path,
                                 reason="A computed judgment requires a verified computation covering this field")


def check_replay(doc, report, task_id, replay: ReplayRecord | None, filenames, *, context=None, engine_proofs=None):
    jobs = doc["computations"]
    program = [job for job in jobs if (job.get("source") or "program") == "program"]
    engines = [(index, job) for index, job in enumerate(jobs) if job.get("source") == "engine"]
    if scripts := doc.get("scripts"):
        entries = {job["argv"][1] for job in program if len(job["argv"]) >= 2}
        invalid = [name for name in scripts if not workspace_file(name, "py")]
        selected = set(scripts)
        missing = sorted(entries - selected)
        duplicate = len(selected) != len(scripts)
        if not program or invalid or duplicate or missing:
            report.issue("INVALID_SCRIPT_SELECTION", fields=["/scripts"], invalid=invalid, missing=missing,
                         duplicate=duplicate, no_computations=not program)
    if not jobs:
        if replay is not None:
            report.issue("REPLAY_BINDING")
        return
    targets = fact_targets(doc)
    bindings_current = fact_bindings(doc)
    for index, job in enumerate(jobs):
        if (job.get("source") or "program") == "program":
            invalid = _invalid_fields(job, targets, filenames)
            if invalid:
                report.issue("INVALID_COMPUTATION", job["id"],
                             fields=[f"/computations/{index}/{name}" for name in invalid])
    engine_ok = True
    if engines:
        if context is None or engine_proofs is None:
            report.issue("ENGINE_PROOF_REQUIRED", fields=["/computations"])
            engine_ok = False
        else:
            engine_ok = _check_engine_computations(engines, report, task_id, context, engine_proofs, targets,
                                                   bindings_current)
    if not program:
        if replay is not None:
            report.issue("REPLAY_BINDING")
        elif engine_ok and not report.blocking:
            report.checked_rules("replay")
        return
    if replay is None:
        report.issue("REPLAY_REQUIRED")
        return
    if (replay.task_id != task_id or replay.inventory_id != report.inventory_id
            or replay.facts_digest != report.facts_digest or replay.rules != report.rules
            or replay.results.keys() != {job["id"] for job in program}):
        report.issue("REPLAY_BINDING")
        return
    if report.blocking:
        return
    report.checked_rules("replay")
    for job in program:
        result = replay.results[job["id"]]
        paths = set(job["fact_paths"])
        if paths != result.keys():
            report.issue("REPLAY_FIELDS", job["id"], expected=sorted(paths), observed=sorted(result))
            continue
        for path in sorted(paths):
            value = result[path]
            if path.startswith("/relations/") and not path.endswith("/target"):
                value = output_value(value)
            if not _matches(path, targets[path], value):
                report.issue("REPLAY_MISMATCH", job["id"], identity=path, fields=[path],
                             expected=targets[path], observed=value)
