"""Run one isolated local station through the service agent and delivery contract."""
from typing import Any
from pv_topology.contracts.boundary import boundary_adapter

import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
from time import monotonic
from uuid import uuid4

from pv_topology.contracts.bundle import read_delivery_directory
from pv_topology.contracts.drawing import encode
from pv_topology.workspace.store import DRAWING_MEDIA, bind_station
from pv_topology.workspace.io import read_json, write_json_atomic
from pv_topology.extract.sources import source_info
from .budget import BUDGET_FILE
from .runtime import run_station_agent
from .settings import AgentSettings


@boundary_adapter
def run_local(source, references, *, workspace, budget_seconds, expected=None, label_pattern=None):
    started = monotonic()
    job = uuid4().hex
    root = workspace.resolve() / job
    root.mkdir(parents=True)
    report: dict[str, Any] = {"task_id": job, "workspace": str(root)}
    try:
        if expected is not None and (type(expected) is not int or expected < 0):
            raise ValueError("expected must be a non-negative integer")
        if "main" in references:
            raise ValueError("main is reserved for the primary drawing")
        inputs: dict[str, Any] = {"created_at": datetime.now(timezone.utc).isoformat(), "expected": expected, "files": {}}
        names = {}
        for key, path in {"main": source, **references}.items():
            if not key.strip() or Path(key).name != key or key in (".", ".."):
                raise ValueError(f"Invalid source name: {key}")
            suffix = path.suffix.lower()
            if not path.is_file():
                raise FileNotFoundError(f"Drawing not found: {path}")
            if suffix not in DRAWING_MEDIA:
                raise ValueError(f"Unsupported drawing: {path}")
            name = key + suffix
            target = root / name
            shutil.copyfile(path, target)
            names[key] = name
            inputs["files"][name] = dict(filename=path.name, object_key=name, content_type=DRAWING_MEDIA[suffix],
                                         sha256=source_info(target)["sha256"], size=target.stat().st_size)
        bind_station(root, job, inputs)
        settings = AgentSettings(task_timeout_seconds=budget_seconds, label_pattern=label_pattern)
        review = asyncio.run(run_station_agent(root, names.pop("main"), names, settings, expected, job,
                                         lambda phase, data: report.update(phase=phase)))
        if review.delivery is None:
            report.update(status="incomplete", problems=review.problems)
        else:
            bundle = review.delivery.bundle(job, inputs)
            staging = root / ".publishing"
            staging.mkdir()
            for name, body in bundle.items():
                (staging / name).write_bytes(encode(body))
            version = bundle["manifest.json"]["version"]
            read_delivery_directory(staging, version=version)
            staging.rename(root / version)
            report.update(status=review.delivery.status, version=version, bundle_path=str(root / version))
    except Exception as error:
        report.update(status="failed", error=f"{type(error).__name__}: {error}")
    if (root / BUDGET_FILE).exists():
        used = read_json(root / BUDGET_FILE)["used"]
        report.update(vlm_calls=used["model_calls"], tool_calls=used["tool_calls"])
    actions = root / "actions.jsonl"
    if actions.is_file():
        events = [json.loads(line) for line in actions.read_text(encoding="utf-8").splitlines() if line]
        end = next((event for event in reversed(events) if event.get("tool") == "run_end"), None)
        if isinstance(end, dict) and isinstance(end.get("audit"), dict):
            report["audit"] = end["audit"]
    report.update(elapsed_seconds=round(monotonic() - started, 3), report_path=str(root / "run.json"))
    write_json_atomic(root / "run.json", report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--reference", action="append", default=[], metavar="NAME=PATH")
    parser.add_argument("--budget-seconds", type=float, default=900)
    parser.add_argument("--workspace", type=Path, default=Path("runs"))
    parser.add_argument("--label-pattern")
    parser.add_argument("--expected", type=int)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    references = {}
    for value in args.reference:
        name, _, path = value.partition("=")
        if not path or name in references:
            parser.error("Each --reference needs a unique NAME=PATH")
        references[name] = Path(path)
    report = run_local(args.source, references, workspace=args.workspace,
                       budget_seconds=args.budget_seconds, expected=args.expected, label_pattern=args.label_pattern)
    if args.output:
        write_json_atomic(args.output, report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if "bundle_path" in report else 1
