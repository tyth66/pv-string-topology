"""A drawing experiment runs as an unprivileged user, including all Pi file operations."""

import asyncio
import base64
from typing import Any
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from shlex import quote
from time import monotonic
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pv_topology
from opensandbox import Sandbox
from opensandbox.config.connection import ConnectionConfig
from opensandbox.models.execd import RunCommandOpts
from opensandbox.models.sandboxes import NetworkPolicy

from pv_topology.contracts.boundary import boundary_adapter
from .settings import AgentSettings

WORKSPACE = "/workspace"
MAX_FILE = 4 * 1024 * 1024
MAX_FACT_FILE = 16 * 1024 * 1024
MAX_WORKSPACE = 64 * 1024 * 1024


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


@lru_cache(maxsize=1)
def engine_source() -> bytes:
    root = Path(pv_topology.__file__).parent
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for path in sorted(root.rglob("*.py")):
            if not path.is_symlink():
                archive.writestr(ZipInfo(path.relative_to(root.parent).as_posix()), path.read_bytes(),
                                 compress_type=ZIP_DEFLATED)
    return buffer.getvalue()


class DrawingSandbox:
    def __init__(self, sandbox: Sandbox, timeout: int):
        self.sandbox = sandbox
        self.timeout = timeout

    async def command(self, command: str, timeout: int | None = None, limit: int = 32768) -> tuple[int, str]:
        opts = RunCommandOpts(
            uid=65534, gid=65534, working_directory=WORKSPACE, envs={"HOME": WORKSPACE, "PYTHONPATH": "/opt/pv"},
            timeout=timedelta(seconds=min(timeout or self.timeout, self.timeout)),
        )
        result = await self.sandbox.commands.run(command, opts=opts)
        output = _log_text(result.logs.stdout, limit) + _log_text(result.logs.stderr, 8192)
        if result.error:
            return result.exit_code or 1, output or str(result.error)[:2000]
        return result.exit_code, output

    async def export(self, data: bytes, *, suffix=".json") -> str:
        # The file service writes only to the root-owned inputs directory.
        name = f"result-{sha256(data).hexdigest()[:20]}{suffix}"
        await self.sandbox.files.write_file(f"/inputs/{name}", data, mode=444)
        code, log = await self.command(f"cp --remove-destination /inputs/{name} {WORKSPACE}/{name}")
        if code:
            raise RuntimeError(f"Cannot export tool response: {log}")
        return f"{WORKSPACE}/{name}"

    async def read(self, path: str, *, limit: int = MAX_FILE) -> bytes:
        # The SDK file service runs as root. Keep agent-controlled paths under the same UID as bash.
        name = quote(path)
        code, data = await self.command(
            f'test -f {name} && test ! -L {name} && test "$(stat -c %s -- {name})" -le {limit} '
            f'&& head -c {limit + 1} -- {name} | base64 -w 4096',
            limit=limit * 2,
        )
        if code:
            raise ValueError(f"Expected a regular file up to {limit} bytes: {path}. {data}")
        raw = base64.b64decode("".join(data.split()), validate=True)
        if len(raw) > limit:
            raise ValueError(f"File exceeded {limit} bytes during read: {path}")
        return raw

    async def snapshot(self, *, scripts_only: bool = False) -> bytes:
        pattern = "-name '*.py'" if scripts_only else ""
        command = (
            f"set -o pipefail; find . -type f {pattern} ! -path '*/__pycache__/*' -print0 | "
            "tar --null --no-recursion --hard-dereference -czf - -T - | "
            f"head -c {MAX_WORKSPACE + 1} | base64 -w 4096"
        )
        code, encoded = await self.command(command, limit=MAX_WORKSPACE * 2)
        if code:
            raise RuntimeError("Workspace snapshot failed or exceeded 64 MiB")
        data = base64.b64decode("".join(encoded.split()), validate=True)
        if len(data) > MAX_WORKSPACE:
            raise ValueError("Workspace snapshot exceeded 64 MiB")
        return data

    async def restore(self, data: bytes) -> None:
        await self.sandbox.files.write_file("/inputs/workspace.tar.gz", data, mode=444)
        unpack = """import tarfile
with tarfile.open('/inputs/workspace.tar.gz') as archive:
    for item in archive:
        if item.isfile():
            archive.extract(item, filter='data')
"""
        code, log = await self.command("python -I -c " + quote(unpack))
        if code:
            raise RuntimeError(f"Cannot restore sandbox files: {log}")

    async def operation(self, request: dict) -> dict:
        op = request["op"]
        if op == "bash":
            code, output = await self.command(request["command"], request.get("timeout"), limit=MAX_FILE + 1)
            if len(output) > 8192:
                data = output.encode()
                path = await self.export(data[:MAX_FILE], suffix=".txt")
                label = "first 4 MiB" if len(data) > MAX_FILE else "output"
                output = f"{output[:1024]}\n[… {label} saved to {path} …]\n{output[-1024:]}"
            return {"exitCode": code, "output": output}
        path = request["path"]
        if op == "read":
            try:
                data = await self.read(path)
            except ValueError as exc:
                return {"error": str(exc)}
            return {"data": base64.b64encode(data).decode()}
        name = quote(path)
        if op == "write":
            content = request["content"]
            data = content.encode()
            # Large engineering drafts exceed execve's single-argument limit.
            # Only a worker-chosen staging path is ever written as root.
            if len(data) > 16 * 1024 or "\0" in content:
                temporary = "/inputs/write-" + sha256(data).hexdigest()
                await self.sandbox.files.write_file(temporary, data, mode=444)
                command = f"cat {temporary} > {name}"
            else:
                command = f"printf %s {quote(content)} > {name}"
            if request.get("exclusive"):
                command = "set -C; " + command
        elif op == "mkdir":
            command = f"mkdir -p -- {name}"
        elif op == "access":
            command = f"test -r {name}"
        else:
            raise ValueError(f"Unknown Pi operation: {op}")
        code, output = await self.command(command)
        return {"error": output or f"{op} failed: {path}"} if code else {}


def sandbox_references(context):
    """Use the same verified drawing paths in investigation and clean replay."""
    refs = {}
    sources = {}
    for key, name in context.filenames.items():
        path = "/inputs/" + name
        if key != "main":
            refs[key] = (path, context.originals[key])
        meta = dict(path=path, original_path=path, sha256=context.hashes[key])
        if name.endswith(".dwg"):
            data = context.layouts[key].read_bytes()
            converted = path + ".dxf"
            refs["converted:" + key] = (converted, data)
            if sha256(data).hexdigest() != context.converted[key]:
                raise ValueError("INVENTORY_MISMATCH")
            meta.update(path=converted, drawing_sha256=context.converted[key])
        sources[key] = meta
    units = []
    for uid, row in context.units().items():
        source = sources[row["source_id"]]
        units.append(dict(unit_id=uid, path=source["path"], source_ref={**row, **source}))
    manifest = dict(inventory_id=context.inventory_id, units=units)
    refs["inventory"] = ("/inputs/inventory.json", json.dumps(manifest, sort_keys=True).encode())
    return refs


@asynccontextmanager
async def drawing_sandbox(settings: AgentSettings, drawing: bytes, source: str, record: dict, *, references=None):
    config = ConnectionConfig(
        domain=settings.sandbox_domain, protocol=settings.sandbox_protocol, use_server_proxy=True,
        api_key=settings.sandbox_key.get_secret_value() if settings.sandbox_key else None,
    )
    started = monotonic()
    sandbox = await Sandbox.create(
        settings.sandbox_image, connection_config=config, resource={"cpu": "1", "memory": "1Gi"},
        network_policy=NetworkPolicy(default_action="deny"), entrypoint=["sleep", "infinity"],
        timeout=timedelta(seconds=settings.task_timeout_seconds + 90),
    )
    try:
        record["id"] = sandbox.id
        setup = await sandbox.commands.run("mkdir -p /workspace /inputs && chown 65534:65534 /workspace")
        if setup.error or setup.exit_code != 0:
            raise RuntimeError(f"Cannot prepare drawing sandbox: {setup.error}")
        await sandbox.files.write_file(source, drawing, mode=444)
        for path, data in (references or {}).values():
            await sandbox.files.write_file(path, data, mode=444)
        engine = engine_source()
        await sandbox.files.write_file("/inputs/engine.zip", engine, mode=444)
        installed = await sandbox.commands.run(
            "python -I -m zipfile -e /inputs/engine.zip /opt/pv && chmod -R a-w /opt/pv")
        if installed.error or installed.exit_code != 0:
            raise RuntimeError(f"Cannot install drawing tools: {installed.error}")
        record["engine_sha256"] = sha256(engine).hexdigest()
        record["startup_seconds"] = round(monotonic() - started, 4)
        yield DrawingSandbox(sandbox, settings.sandbox_timeout)
    finally:
        cancelled = await _cleanup(sandbox, record)
        if cancelled:
            raise cancelled
        if not all(record["cleanup"][key] for key in ("killed", "closed")):
            raise RuntimeError(f"Sandbox cleanup failed: {record['cleanup']}")
