"""Run drawing-only extraction in fresh workspaces without a model or device snapshot."""
import argparse
import asyncio
import hashlib
from pathlib import Path
import shutil

from pv_topology.contracts.access_order import confirmed_connection_order
from pv_topology.interfaces.local import LocalTools
from pv_topology.workspace.io import write_json_atomic

from .gateway import Gateway
from .settings import AgentSettings


def measure(result, topology):
    summary = result["topology_summary"]
    relations = topology.get("relations", {})
    series = relations.get("series", [])
    connections = relations.get("string_connections", [])
    compilation = result.get("quality_metrics", {}).get("relation_compile", {})
    blocked = (compilation.get("status") == "blocked" and compilation["blocked_by"]
               and "relations" not in topology and compilation["formal_string_count"] == 0
               and len(topology["strings"]) == compilation["work_string_count"] == summary["string_count"])
    if not blocked and not len(series) == len(connections) == summary["string_count"]:
        raise ValueError("Drawing relation counts disagree with the string inventory")
    return {
        **{key: result[key] for key in ("status", "open_issues", "unresolved_issues")},
        **{key: summary[key] for key in ("module_count", "assigned_module_count", "string_count")},
        "relation_blockers": compilation.get("blocked_by", []),
        "membership_supported": result["reverse_check"]["membership_supported"],
        "confirmed_series_orders": sum(row["order"]["status"] == "confirmed" for row in series),
        "confirmed_connection_orders": sum(confirmed_connection_order(row) is not None for row in connections),
    }


async def run(sources, output):
    output.mkdir(parents=True, exist_ok=False)
    settings = AgentSettings(_env_file=None, otel_enabled=False, vlm_api_key=None)
    rows = []
    for index, source in enumerate(sources, 1):
        root = output / str(index)
        root.mkdir()
        copied = root / source.name
        shutil.copyfile(source, copied)
        async with LocalTools(root) as tools:
            gateway = Gateway(root, tools, settings, None, lambda *_: None)
            booklet = await gateway.bind(copied.name, {})
            extracted = await gateway.extract_automatically()
            if "error" in extracted:
                raise ValueError(f"{source}: {extracted['error']}")
            metrics = measure(tools.store.read_artifact(gateway.task, "result"),
                              tools.store.read_artifact(gateway.task, "topology"))
        with copied.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        rows.append(dict(source=str(source.resolve()), source_sha256=digest, task_id=gateway.task,
                         total_units=len(booklet["units"]), pending_units=booklet["investigation"]["pending"],
                         **metrics))
        write_json_atomic(output / "matrix.json", {"booklets": rows, "expected_booklets": len(sources)})
        print(source.name, metrics["status"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="New directory for all run artifacts")
    parser.add_argument("sources", nargs="+", type=Path)
    args = parser.parse_args()
    asyncio.run(run(args.sources, args.output.resolve()))
