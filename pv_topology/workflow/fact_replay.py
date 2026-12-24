"""Compare declared engineering values to clean-run outputs without executing user code."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import re

from pv_topology.contracts.artifacts import fingerprint
from pv_topology.contracts.facts import parse_replay_output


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
    "objects": ("polygon", "declared_module_count", "original_code"),
    "evidence": ("bbox", "seqnos"),
}


def workspace_file(name, extension):
    return isinstance(name, str) and bool(re.fullmatch(r"(?:\w[\w.-]*/)*\w[\w.-]*\." + extension, name))


def _targets(doc):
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
        if path.endswith(("/membership", "/seqnos", "/edges")):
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


def check_replay(doc, report, task_id, replay: ReplayRecord | None, filenames):
    jobs = doc["computations"]
    if scripts := doc.get("scripts"):
        entries = {job["argv"][1] for job in jobs if len(job["argv"]) >= 2}
        invalid = [name for name in scripts if not workspace_file(name, "py")]
        selected = set(scripts)
        missing = sorted(entries - selected)
        duplicate = len(selected) != len(scripts)
        if not jobs or invalid or duplicate or missing:
            report.issue("INVALID_SCRIPT_SELECTION", fields=["/scripts"], invalid=invalid, missing=missing,
                         duplicate=duplicate, no_computations=not jobs)
    if not jobs and replay is None:
        return
    targets = _targets(doc)
    for index, job in enumerate(jobs):
        invalid = _invalid_fields(job, targets, filenames)
        if invalid:
            report.issue("INVALID_COMPUTATION", job["id"],
                         fields=[f"/computations/{index}/{name}" for name in invalid])
    if replay is None:
        report.issue("REPLAY_REQUIRED")
        return
    if (not jobs or replay.task_id != task_id or replay.inventory_id != report.inventory_id
            or replay.facts_digest != report.facts_digest or replay.rules != report.rules
            or replay.results.keys() != {job["id"] for job in jobs}):
        report.issue("REPLAY_BINDING")
        return
    if report.blocking:
        return
    report.checked_rules("replay")
    for job in jobs:
        result = replay.results[job["id"]]
        paths = set(job["fact_paths"])
        if paths != result.keys():
            report.issue("REPLAY_FIELDS", job["id"], expected=sorted(paths), observed=sorted(result))
            continue
        for path in sorted(paths):
            if not _matches(path, targets[path], result[path]):
                report.issue("REPLAY_MISMATCH", job["id"], identity=path, fields=[path], expected=targets[path], observed=result[path])
