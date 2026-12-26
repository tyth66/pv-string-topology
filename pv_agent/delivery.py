"""Delivery receipts and recovery for verified drawing-facts baselines."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from pv_topology import tools
from pv_topology.contracts.artifacts import fingerprint
from pv_topology.contracts.bundle import build_bundle
from pv_topology.contracts.confirmations import required_relation_decisions
from pv_topology.contracts.fact_snapshot import quality_summary, relation_statuses
from pv_topology.contracts.snapshot import StationSnapshot
from pv_topology.workspace.store import station_inputs

from .settings import AgentSettings


class DeliveryReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    inputs_digest: str
    version: str
    status: Literal["completed", "completed_with_unresolved"]
    input_hashes: dict[str, str]
    result: dict
    decision: str
    provenance: dict


class AcceptedStation(DeliveryReceipt):
    snapshot: StationSnapshot = Field(exclude=True)

    def acceptance(self):
        return None

    def bundle(self, job_id, inputs):
        if fingerprint(station_inputs(job_id, inputs)) != self.inputs_digest:
            raise ValueError("Delivery inputs differ from the accepted job")
        bundle = build_bundle(job_id, self.snapshot, inputs["created_at"])
        if bundle["manifest.json"]["version"] != self.version:
            raise ValueError("Station changed after acceptance")
        return bundle


class AcceptedFacts(AcceptedStation):
    archive: dict[str, bytes] = Field(exclude=True)
    pending_baseline: dict | None = Field(default=None, exclude=True)

    def acceptance(self):
        proofs = self.snapshot.evidence.get("source_reviews", [])
        proof = next((row for row in proofs if isinstance(row.get("requirements"), dict)),
                     proofs[0] if proofs else {})
        counts = proof.get("requirements")
        if not isinstance(counts, dict):
            statuses = relation_statuses(self.snapshot.topology)
            counts = dict(total=sum(statuses.values()), confirmed=statuses.get("confirmed", 0),
                          unresolved=statuses.get("unresolved", 0), missing=0, contradicted=0)
        quality = quality_summary(
            counts, issues=self.snapshot.issues["issues"], checked=proof.get("checked", ()),
            not_checked=proof.get("not_checked", ()), reviewed=True,
            delivery_status=self.snapshot.report.get("status"),
        )
        topology = self.snapshot.topology
        rows = {r["uid"]: r for group in topology["relations"].values() for r in group}
        inferred = 0
        affected = set()
        for key, field in required_relation_decisions(topology):
            row = rows[key]
            judgment = row[field]
            if judgment["status"] != "confirmed" or row.get("source_checks", {}).get(field) == "not_checked":
                if "string_uid" in row:
                    affected.add(row["string_uid"])
            elif judgment["method"] == "reasoned":
                inferred += 1
        # A signed station review can include fields the source verifier could not check.
        checked = counts["total"] - counts.get("not_checked", 0) - counts.get("missing", 0)
        return dict(required_fields=counts["total"], reviewed_fields=counts["total"],
                    source_checked_fields=checked,
                    confirmed_fields=counts["confirmed"], unresolved_fields=counts["unresolved"],
                    not_checked_fields=counts.get("not_checked", 0), inferred_fields=inferred,
                    inferred_labels=sum(s.get("label_status") == "inferred" for s in topology["strings"]),
                    missing_fields=counts.get("missing", 0), review_complete=True,
                    affected_strings=len(affected),
                    open_issues=len(self.snapshot.issues["issues"]), missing=[], missing_group_count=0,
                    quality=quality)


@dataclass(frozen=True)
class Review:
    problems: list[dict]
    delivery: AcceptedStation | None = None


_PUBLIC_PATH_FIELDS = frozenset({"file", "drawing", "original_source"})
_PUBLIC_REF_FIELDS = frozenset({"ref", "refs"})


def _public_input_name(value: str, source_id: str, root: Path | None) -> str:
    path = Path(value)
    if not path.is_absolute():
        return path.as_posix()
    if root is None:
        return source_id
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        return source_id
    return resolved.relative_to(root).as_posix()


def _public_path(value: str, bindings: Mapping[str, str]) -> str:
    if value in bindings:
        return bindings[value]
    if not Path(value).is_absolute():
        return value
    raise ValueError("Unbound absolute path in delivery source field")


def public_delivery_data(
    data: Mapping[str, Any],
    *,
    task: Mapping[str, Any] | None = None,
    root: Path | str | None = None,
) -> dict[str, Any]:
    """Copy delivery data with known source locations bound to task inputs."""
    root_path = Path(root).resolve() if root is not None else None
    bindings: dict[str, str] = {}
    sources = task.get("sources") if isinstance(task, Mapping) else None
    if isinstance(sources, Mapping):
        for source_id, info in sources.items():
            if not isinstance(source_id, str) or not isinstance(info, Mapping):
                continue
            raw = info.get("source") or info.get("drawing")
            if not isinstance(raw, str) or not raw:
                continue
            public_name = _public_input_name(raw, source_id, root_path)
            for field in ("source", "drawing"):
                value = info.get(field)
                if isinstance(value, str) and value:
                    bindings[value] = public_name
                    if task is not None and "recorded_sources" in task:
                        bindings[task["recorded_sources"][source_id][field]] = public_name

    def walk(value: Any, context: str | None = None) -> Any:
        if isinstance(value, Mapping):
            result: dict[Any, Any] = {}
            for key, item in value.items():
                name = key if isinstance(key, str) else ""
                if name == "source":
                    if isinstance(item, str):
                        result[key] = _public_path(item, bindings)
                    else:
                        result[key] = walk(item, "source")
                elif name in _PUBLIC_REF_FIELDS or name.endswith(("_ref", "_refs")):
                    result[key] = walk(item, "ref")
                elif name in _PUBLIC_PATH_FIELDS and isinstance(item, str):
                    if context is not None:
                        result[key] = _public_path(item, bindings)
                    else:
                        result[key] = item
                else:
                    result[key] = walk(item, context)
            return result
        if isinstance(value, (list, tuple)):
            return [walk(item, context) for item in value]
        return value

    return walk(data)


def recover_delivery(
    root: Path,
    task_id: str,
    expected: int | None,
    settings: AgentSettings,
) -> tuple[AcceptedStation | None, list[dict[str, Any]]]:
    path = root / "accepted.json"
    if not path.is_file():
        return None, []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("accepted.json must contain an object")
        delivery = DeliveryReceipt.model_validate(raw)
    except (OSError, ValueError, TypeError) as exc:
        return None, [{"type": "invalid_accepted", "detail": str(exc)[:500]}]

    store = tools.TaskStore(root)
    if "baseline" not in delivery.provenance:
        return None, [{
            "type": "stale_accepted",
            "detail": "Only drawing-facts deliveries can be recovered",
        }]
    try:
        from .fact_baseline import fact_delivery

        baseline = json.loads((root / "facts" / "baseline.json").read_bytes())
        restored = fact_delivery(store, task_id, expected, json.dumps(baseline["facts"]),
                                 delivery.provenance["review_id"], delivery.provenance["replay_id"],
                                 settings=settings, recovering=True)
        if restored.model_dump() != delivery.model_dump():
            raise ValueError("Frozen drawing differs from the accepted version")
        return restored, []
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return None, [{
            "type": "stale_accepted",
            "detail": f"Persisted accepted delivery cannot bind to this task: {exc}"[:500],
        }]
