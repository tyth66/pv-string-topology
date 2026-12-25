"""Durable Pi turn boundary. The host never unpacks sandbox files."""

import asyncio
from contextlib import AsyncExitStack
from hashlib import sha256
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
import zlib
from zipfile import BadZipFile, LargeZipFile, ZipFile

from .pi_sandbox import engine_source


CHECKPOINT_NAME = "checkpoint.zip"
PREVIOUS_CHECKPOINT_NAME = "checkpoint.prev.zip"


class CheckpointBindingError(ValueError):
    pass


class CheckpointCorruptError(ValueError):
    pass


class Checkpoint:
    def __init__(self, root: Path, digest: str, source: str, image: str, references=None):
        self.root = root
        self.restore_seconds: float | None = None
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
        current = self.root / CHECKPOINT_NAME
        previous = self.root / PREVIOUS_CHECKPOINT_NAME
        with NamedTemporaryFile(dir=self.root, delete=False) as stream:
            temp = Path(stream.name)
        try:
            with ZipFile(temp, "w") as archive:
                archive.writestr("binding.json", json.dumps(metadata))
                archive.writestr("session.jsonl", transcript)
                archive.writestr("workspace.tar.gz", files)
            if current.exists():
                current.replace(previous)
            temp.replace(current)
        finally:
            temp.unlink(missing_ok=True)
        return metadata

    def _read(self, parent: Path) -> tuple[dict, bytes, bytes]:
        try:
            with ZipFile(parent) as archive:
                metadata = json.loads(archive.read("binding.json"))
                if not isinstance(metadata, dict):
                    raise CheckpointCorruptError("Checkpoint metadata is corrupt")
                saved = {k: v for k, v in metadata.items()
                         if k not in {"session_sha256", "workspace_sha256"}}
                if saved != self.binding:
                    raise CheckpointBindingError("Drawing or sandbox environment mismatch")
                transcript = archive.read("session.jsonl")
                files = archive.read("workspace.tar.gz")
        except (CheckpointBindingError, CheckpointCorruptError):
            raise
        except (BadZipFile, LargeZipFile, KeyError, ValueError, EOFError, zlib.error) as exc:
            raise CheckpointCorruptError("Checkpoint archive is corrupt") from exc
        workspace_sha256 = metadata.get("workspace_sha256")
        session_sha256 = metadata.get("session_sha256")
        if not isinstance(workspace_sha256, str) or not isinstance(session_sha256, str):
            raise CheckpointCorruptError("Checkpoint digest mismatch")
        if (sha256(files).hexdigest() != workspace_sha256
                or sha256(transcript).hexdigest() != session_sha256):
            raise CheckpointCorruptError("Checkpoint digest mismatch")
        return metadata, transcript, files

    @staticmethod
    def candidates(attempts: list[Path]) -> list[Path]:
        return [
            attempt / name
            for attempt in reversed(attempts)
            for name in (CHECKPOINT_NAME, PREVIOUS_CHECKPOINT_NAME)
        ]

    async def restore(self, parent: Path, sandbox) -> dict:
        self.restore_seconds = None
        started = monotonic()
        metadata, transcript, files = self._read(parent / CHECKPOINT_NAME)
        await sandbox.restore(files)
        (self.root / "parent.jsonl").write_bytes(transcript)
        self.restore_seconds = max(0.0, monotonic() - started)
        return metadata

    async def restore_latest(self, parents: list[Path], sandbox) -> dict | None:
        self.restore_seconds = None
        started = monotonic()
        seen = False
        for parent in parents:
            if not parent.is_file():
                continue
            seen = True
            try:
                metadata, transcript, files = self._read(parent)
            except CheckpointCorruptError:
                continue
            await sandbox.restore(files)
            (self.root / "parent.jsonl").write_bytes(transcript)
            self.restore_seconds = max(0.0, monotonic() - started)
            return metadata
        if seen:
            raise CheckpointCorruptError("No recoverable checkpoint")
        return None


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

    async def read(self, path, **options):
        sandbox = await self._acquire()
        return await sandbox.read(path, **options)

    async def export(self, data):
        sandbox = await self._acquire()
        self.dirty = True
        return await sandbox.export(data)
