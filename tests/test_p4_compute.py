import asyncio
import json
import os
from pathlib import Path
import signal
from time import monotonic

import pytest

from pv_topology.interfaces.compute import calculation_session, calculate
from pv_topology.workflow.fact_inventory import DrawingInventory
from pv_topology.workflow.fact_validation import diagnose
from pv_agent.runtime import AgentAudit

FIXTURE = Path(__file__).parent / "fixtures/engineering"


def test_task_process_is_reused_but_never_shared_across_attempts(tmp_path):
    async def run():
        audit = AgentAudit(tmp_path)
        async with calculation_session(audit):
            first = await calculate("one", os.getpid)
            assert first != os.getpid()
            with pytest.raises(ValueError, match="invalid literal"):
                await calculate("bad", int, "SECRET")
            assert first == await calculate("next", os.getpid)
        with pytest.raises(ProcessLookupError):
            os.kill(first, 0)
        async with calculation_session(audit):
            assert first != await calculate("other", os.getpid)
        assert "SECRET" not in audit.path.read_text()
    asyncio.run(run())


def test_deadline_kills_blocking_computation_and_discards_late_result(tmp_path):
    async def run():
        audit = AgentAudit(tmp_path)
        async with calculation_session(audit):
            child = await calculate("ready", os.getpid)
            start = monotonic()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(calculate("dxf", signal.pause), 0.15)
            assert monotonic()-start < 5
            with pytest.raises(ProcessLookupError):
                os.kill(child, 0)
        rows = [json.loads(row) for row in audit.path.read_text().splitlines()]
        done = next(r for r in rows if r.get("phase") == "dxf" and "released" in r)
        assert done["started"] <= done["cancelled"] <= done["stopped"] <= done["released"]
    asyncio.run(run())


def test_child_observation_cache_reuses_identical_draft(tmp_path):
    from test_p3_builder import _run_program
    _run_program(tmp_path)
    raw = next(tmp_path.rglob("facts.json")).read_bytes()
    context = DrawingInventory.from_bytes((FIXTURE/"drawing.pdf").read_bytes())

    async def run():
        async with calculation_session(AgentAudit(tmp_path)):
            a = await calculate("validation", diagnose, raw, context=context, task_id="task", cached=True)
            b = await calculate("review", diagnose, raw, context=context, task_id="task", cached=True)
            assert a["diagnostics"]["cache"]["misses"] == b["diagnostics"]["cache"]["hits"] == 2
            assert a["verification"] == b["verification"]
            assert a["requirements"]["confirmed"] == 16
    asyncio.run(run())


def test_review_checks_original_even_when_engine_draft_is_hot(tmp_path):
    from test_fact_provenance import _engine_export
    from pv_agent.pi_booklet import BookletTools
    from pv_topology.workspace.fact_sources import observe_drawing
    from pv_topology.contracts.facts import facts_digest
    from test_agent_gateway import _settings
    from unittest.mock import Mock, AsyncMock

    store, task, _, doc, context, _ = _engine_export(tmp_path)
    path = tmp_path / "book.pdf"
    gateway = Mock(store=store, expected=None, settings=_settings())
    gateway._bound_task.return_value = task
    gateway.available.return_value = []
    budget = Mock()
    budget.after_tool_call.return_value = []
    budget.snapshot.return_value = {"elapsed_seconds": 1}
    root = tmp_path / "facts"
    view = observe_drawing(root, context, task, "U1")[0]
    tools = BookletTools(gateway, budget, [], path, root, AgentAudit(tmp_path))
    sandbox = AsyncMock()
    sandbox.read.return_value = json.dumps(doc).encode()

    async def run():
        async with calculation_session(tools.audit):
            await tools.invoke("drawing_facts", {"action": "validate"}, sandbox)
            args = dict(action="review", facts_digest=facts_digest(doc),
                        view_ids=[view["view_id"]], basis="核对图纸")
            original = path.read_bytes()
            path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
            error = await tools.invoke("drawing_facts", args, sandbox)
            assert error["code"] == "INVENTORY_MISMATCH"
            assert not (root / "fact-reviews").exists()
            path.write_bytes(original)
            reviewed = await tools.invoke("drawing_facts", args, sandbox)
            assert json.loads(reviewed["content"][0]["text"])["review_id"]
    asyncio.run(run())
