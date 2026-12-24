"""Durable Pi turn boundary. The host never unpacks sandbox files."""

import asyncio
from contextlib import AsyncExitStack
from hashlib import sha256
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZipFile

from .pi_sandbox import engine_source


class Checkpoint:
    def __init__(self, root: Path, digest: str, source: str, image: str, references=None):
        self.root = root
        self.binding: dict[str, str | dict[str, str]] = {
            "drawing_sha256": digest, "source": source, "image": image,
            "engine_sha256": sha256(engine_source()).hexdigest(),
        }
        for key, (path, data) in (references or {}).items():
            self.binding["reference:" + key] = {"path": path, "sha256": sha256(data).hexdigest()}

    async def save(self, sandbox) -> dict:
        session, = (self.root / "sessions").glob("*.jsonl")
        transcript = session.read_bytes()
        files = await sandbox.snapshot()
        metadata = dict(self.binding, workspace_sha256=sha256(files).hexdigest(),
                        session_sha256=sha256(transcript).hexdigest())
        with NamedTemporaryFile(dir=self.root, delete=False) as stream:
            temp = Path(stream.name)
        try:
            with ZipFile(temp, "w") as archive:
                archive.writestr("binding.json", json.dumps(metadata))
                archive.writestr("session.jsonl", transcript)
                archive.writestr("workspace.tar.gz", files)
            temp.replace(self.root / "checkpoint.zip")
        finally:
            temp.unlink(missing_ok=True)
        return metadata

    async def restore(self, parent: Path, sandbox) -> dict:
        with ZipFile(parent / "checkpoint.zip") as archive:
            metadata = json.loads(archive.read("binding.json"))
            saved = {k: v for k, v in metadata.items() if k not in {"session_sha256", "workspace_sha256"}}
            if saved != self.binding:
                raise ValueError("Drawing or sandbox environment mismatch")
            transcript = archive.read("session.jsonl")
            files = archive.read("workspace.tar.gz")
        if (sha256(files).hexdigest() != metadata["workspace_sha256"]
                or sha256(transcript).hexdigest() != metadata["session_sha256"]):
            raise ValueError("Checkpoint digest mismatch")
        await sandbox.restore(files)
        (self.root / "parent.jsonl").write_bytes(transcript)
        return metadata


class Workspace:
    """Keep one complete tool-turn snapshot across short-lived sandboxes."""

    def __init__(self, create, records, idle_seconds):
        self.create = create
        self.records = records
        self.idle_seconds = idle_seconds
        self.stack = AsyncExitStack()
        self.live = None
        self.files = b""
        self.dirty = False
        self.timer = None
        self.closing = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self._stop_timer()
        await self.stack.aclose()

    def _release(self):
        self.live = None
        self.closing = asyncio.create_task(self.stack.aclose())

    async def _stop_timer(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.closing:
            await asyncio.shield(self.closing)
            self.closing = None

    async def _acquire(self):
        await self._stop_timer()
        if self.live is None:
            record: dict = {}
            self.records.append(record)
            sandbox = await self.stack.enter_async_context(self.create(record))
            if self.files:
                await sandbox.restore(self.files)
            self.live = sandbox
        return self.live

    async def restore(self, files):
        self.files = files

    async def snapshot(self, *, scripts_only=False):
        if scripts_only:
            sandbox = await self._acquire()
            return await sandbox.snapshot(scripts_only=True)
        if self.dirty:
            sandbox = await self._acquire()
            self.files = await sandbox.snapshot()
            self.dirty = False
        if self.live is not None and self.timer is None:
            self.timer = asyncio.get_running_loop().call_later(self.idle_seconds, self._release)
        return self.files

    async def suspend(self):
        """Release the investigation slot before starting an independent replay."""
        await self.snapshot()
        await self._stop_timer()
        self.live = None
        await self.stack.aclose()

    async def operation(self, request):
        sandbox = await self._acquire()
        if request["op"] in {"bash", "write", "mkdir"}:
            self.dirty = True
        return await sandbox.operation(request)

    async def read(self, path):
        sandbox = await self._acquire()
        return await sandbox.read(path)

    async def export(self, data):
        sandbox = await self._acquire()
        self.dirty = True
        return await sandbox.export(data)
