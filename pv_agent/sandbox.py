"""Run generated Python exclusively in an ephemeral OpenSandbox instance."""
from typing import Any
from pv_topology.contracts.boundary import boundary_adapter

import asyncio
from datetime import timedelta
import json
from pathlib import Path
from uuid import uuid4

from opensandbox import Sandbox
from opensandbox.config.connection import ConnectionConfig
from opensandbox.models.execd import RunCommandOpts
from opensandbox.models.sandboxes import NetworkPolicy

from pv_topology.extract.region_extraction import fingerprint
from pv_topology.workspace.io import write_json_atomic

from .settings import AgentSettings


STDOUT_LIMIT = 16000
STDERR_LIMIT = 8000
CLEANUP_TIMEOUT = 15


def _log_text(entries, limit):
    return "".join(getattr(entry, "text", str(entry)) for entry in entries or [])[:limit]


@boundary_adapter
async def _cleanup(sandbox, report):
    """Always attempt close, even if kill fails or is cancelled."""
    cleanup: dict[str, Any] = {"killed": False, "closed": False}
    cancellation = None
    try:
        await asyncio.wait_for(sandbox.kill(), timeout=CLEANUP_TIMEOUT)
        cleanup["killed"] = True
    except asyncio.CancelledError as exc:
        cancellation = exc
        cleanup["kill_error"] = "CancelledError"
    except Exception as exc:
        cleanup["kill_error"] = type(exc).__name__
    try:
        await asyncio.wait_for(sandbox.close(), timeout=CLEANUP_TIMEOUT)
        cleanup["closed"] = True
    except asyncio.CancelledError as exc:
        if cancellation is None:
            cancellation = exc
        cleanup["close_error"] = "CancelledError"
    except Exception as exc:
        cleanup["close_error"] = type(exc).__name__
    report["cleanup"] = cleanup
    return cancellation


@boundary_adapter
async def analyze(root: Path, settings: AgentSettings, code: str, inputs: dict) -> dict:
    if not settings.sandbox_domain:
        return {"error": "OpenSandbox is unavailable. Use drawing tools or report the remaining gap."}
    directory = Path(root).resolve() / "experiments" / uuid4().hex
    directory.mkdir(parents=True, mode=0o700)
    report = {
        "experiment": directory.name,
        "image": settings.sandbox_image,
        "inputs": None,
        "script": None,
        "timeout_seconds": settings.sandbox_timeout,
        "network": "deny",
        "exit_code": None,
    }
    sandbox = None
    cancellation = None
    try:
        report["inputs"] = fingerprint(inputs)
        report["script"] = fingerprint(code)
        (directory / "analysis.py").write_text(code, encoding="utf-8")
        write_json_atomic(directory / "input.json", inputs)
        config = ConnectionConfig(domain=settings.sandbox_domain, protocol=settings.sandbox_protocol,
                                  api_key=settings.sandbox_key.get_secret_value() if settings.sandbox_key else None,
                                  use_server_proxy=True)
        sandbox = await Sandbox.create(
            settings.sandbox_image, connection_config=config, resource={"cpu": "1", "memory": "1Gi"},
            network_policy=NetworkPolicy(default_action="deny"), entrypoint=["sleep", "infinity"],
            timeout=timedelta(seconds=settings.sandbox_timeout + 90),
        )
        report["sandbox_id"] = getattr(sandbox, "id", None)
        await sandbox.files.write_file("/tmp/input.json", json.dumps(inputs, ensure_ascii=False), mode=444)
        await sandbox.files.write_file("/tmp/analysis.py", code, mode=444)
        opts = RunCommandOpts(timeout=timedelta(seconds=settings.sandbox_timeout))
        execution = await asyncio.wait_for(sandbox.commands.run("python -I /tmp/analysis.py", opts=opts),
                                           timeout=settings.sandbox_timeout + 10)
        report.update(exit_code=execution.exit_code,
                      stdout=_log_text(execution.logs.stdout, STDOUT_LIMIT),
                      stderr=_log_text(execution.logs.stderr, STDERR_LIMIT))
        if execution.error:
            report["error"] = str(execution.error)[:2000]
    except asyncio.CancelledError as exc:
        report["error"] = "CancelledError"
        cancellation = exc
    except Exception as exc:
        report["error"] = type(exc).__name__
    finally:
        cleanup_cancelled = None
        if sandbox is not None:
            cleanup_cancelled = await _cleanup(sandbox, report)
        write_json_atomic(directory / "report.json", report)
        if cancellation is not None:
            raise cancellation
        if cleanup_cancelled is not None:
            raise cleanup_cancelled
    return report
