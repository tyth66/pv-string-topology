import asyncio
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("opensandbox")
pytest.importorskip("pydantic_settings")

from pv_agent.pi_workspace import Checkpoint


def test_checkpoint_binds_drawing_session_and_files(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    session = sessions / "pi.jsonl"
    session.write_bytes(b'{"id":"one"}\n')
    checkpoint = Checkpoint(tmp_path, "drawing", "/inputs/drawing.pdf", "image")
    sandbox = AsyncMock()
    sandbox.snapshot.return_value = b"workspace-one"
    asyncio.run(checkpoint.save(sandbox))
    session.write_bytes(b'{"id":"two"}\n')
    sandbox.snapshot.side_effect = RuntimeError("offline")
    with pytest.raises(RuntimeError, match="offline"):
        asyncio.run(checkpoint.save(sandbox))
    child = tmp_path / "next"
    child.mkdir()
    target = Checkpoint(child, "drawing", "/inputs/drawing.pdf", "image")
    target_sandbox = AsyncMock()
    asyncio.run(target.restore(tmp_path, target_sandbox))
    target_sandbox.restore.assert_awaited_once_with(b"workspace-one")
    assert (child / "parent.jsonl").read_bytes() == b'{"id":"one"}\n'
    for key in [("other", "/inputs/drawing.pdf", "image"), ("drawing", "/inputs/drawing.pdf", "other")]:
        with pytest.raises(ValueError, match="mismatch"):
            asyncio.run(Checkpoint(child, *key).restore(tmp_path, target_sandbox))
    target_sandbox.restore.assert_awaited_once()


def test_checkpoint_requires_the_same_reference_set(tmp_path):
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / "pi.jsonl").write_bytes(b'{"id":"one"}\n')
    sandbox = AsyncMock()
    sandbox.snapshot.return_value = b"files"
    args = (tmp_path, "drawing", "/inputs/drawing.pdf", "image")
    refs = {"table": ("/inputs/ref0.pdf", b"table")}
    asyncio.run(Checkpoint(*args, refs).save(sandbox))
    for changed in ({}, {"table": ("/inputs/ref0.pdf", b"changed")}, {"table": ("/inputs/ref0.dxf", b"table")}):
        with pytest.raises(ValueError, match="mismatch"):
            asyncio.run(Checkpoint(*args, changed).restore(tmp_path, sandbox))
    sandbox.restore.assert_not_awaited()


def test_idle_workspace_reuses_files_without_retaining_a_sandbox():
    from contextlib import asynccontextmanager
    from pv_agent.pi_workspace import Workspace

    boxes = []
    released = asyncio.Event()

    @asynccontextmanager
    async def create(record):
        lab = AsyncMock()
        lab.snapshot.return_value = b"files"
        boxes.append(lab)
        try:
            yield lab
        finally:
            record["closed"] = True
            released.set()

    async def run():
        records = []
        async with Workspace(create, records, idle_seconds=0.01) as workspace:
            assert await workspace.snapshot() == b""
            assert boxes == []
            await workspace.operation({"op": "write"})
            assert await workspace.snapshot() == b"files"
            await workspace.operation({"op": "read"})
            assert await workspace.snapshot() == b"files"
            boxes[0].snapshot.assert_awaited_once()
            await asyncio.wait_for(released.wait(), timeout=1)
            assert len(boxes) == 1 and records[0]["closed"]
            await workspace.read("analysis.py")
            assert len(boxes) == 2
            boxes[1].restore.assert_awaited_once_with(b"files")
            await workspace.operation({"op": "bash"})
            await workspace.snapshot()
            boxes[1].snapshot.assert_awaited_once()
        assert records[1]["closed"]

    asyncio.run(run())
