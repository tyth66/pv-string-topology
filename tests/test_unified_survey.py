import asyncio
import json

import pymupdf
import pytest

pytest.importorskip("langchain_core")
pytest.importorskip("opensandbox")

from pv_agent.gateway import Gateway, client_for
from pv_agent.settings import AgentSettings
from pv_topology import tools
from pv_topology.tools.reverse import reverse_check
from test_agent_gateway import _wiring_pdf


WIRING = {"decision": "extract", "roles": ["wiring"], "reason": "Visible module path"}
IGNORE = {"decision": "ignore", "roles": [], "reason": "Assumed cover"}


@pytest.mark.parametrize("registered", [False, True])
def test_first_trial_is_private_until_independent_scope_and_survives_restart(tmp_path, registered):
    _wiring_pdf(tmp_path / "book.pdf", ("Q1-01(2)", "Q2-01(2)"))
    if registered:
        from hashlib import sha256
        from pv_topology.workspace.store import bind_station
        source = tmp_path / "book.pdf"
        bind_station(tmp_path, "registered", {
            "created_at": "2026-12-18T00:00:00Z", "expected": None,
            "files": {"main.pdf": dict(object_key="drawing", size=source.stat().st_size,
                                       sha256=sha256(source.read_bytes()).hexdigest(), content_type="application/pdf")},
        })

    async def run():
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None), None, lambda *_: None)
            booklet = await gateway.bind("book.pdf", {})
            assert "priority" not in booklet["units"][0]
            assert booklet["observation_groups"][0]["units"] == ["P1", "P2"]
            await client.trial
            assert not client.report.exists()
            assert "error" in await gateway.invoke("lead", "extract", {}, gateway.units)
            await gateway.invoke("lead", "view_unit", {"unit_id": ["P1", "P2"]}, gateway.units)
            partial = await gateway.invoke("lead", "classify_units", {"units": {"P1": WIRING}}, gateway.units)
            assert "first_trial" not in json.loads(partial)
            assert not client.scope.exists()
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None), None, lambda *_: None)
            await gateway.bind("book.pdf", {})
            assert "error" in await gateway.invoke("analyst", "list_candidates", {}, gateway.units)
            await client.trial
            classified = await gateway.invoke("lead", "classify_units", {"units": {"P2": IGNORE}}, gateway.units)
            trial = json.loads(classified)["first_trial"]
            assert trial["outside_scope"] == ["P2"]
            assert trial["summary"]["string_count"] == 2
            assert not gateway.receipt.exists()
            page = await gateway.invoke("lead", "read_artifact", {"role": "first_trial", "page": 1}, gateway.units)
            assert isinstance(page, str) and "Q1-01" in page
            frozen = client.scope.read_bytes()
            result = json.loads(await gateway.invoke("lead", "extract", {}, gateway.units))
            assert result["region_results"]["P1-R1"]["reused"]
            issues = gateway.store.read_artifact(gateway.task, "issues")["issues"]
            assert any(i["type"] == "unexplained_wiring" and i["source_ref"]["page"] == 2 for i in issues)
            assert result["status"] == "needs_correction"
            await gateway.invoke("lead", "classify_units", {"units": {"P2": WIRING}}, gateway.units)
            assert client.scope.read_bytes() == frozen

    asyncio.run(run())


def test_reverse_order_and_omitted_frame(tmp_path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=160, height=160)
        for y in (40, 100):
            for x in (32, 60, 88):
                page.draw_rect((x, y, x + 20, y + 10), color=(.4, .4, .4), width=.4)
            page.draw_line((25, y + 5), (115, y + 5), color=(0, .5, 0), width=.65)
            page.insert_text((34, y), f"Q1-{y}(3)", fontsize=8)
        doc.save(tmp_path / "book.pdf")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "book.pdf")["task_id"]
    tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": {**WIRING, "regions": [
        {"role": "wiring", "bounds": [0, 0, 160, 80]}]}})
    tools.extract(store, task)
    plan = tools.prepare_plan(store, task)
    topology = store.read_artifact(task, "topology")
    row = topology["strings"][0]
    a, b, c = row["ordered_module_ids"]
    row["edges"] = [[a, c], [c, b]]
    problems, report = reverse_check(plan, topology)
    assert report["conflict"] == 1
    conflict = next(p for p in problems if p["type"] == "original_order_conflict")
    assert conflict["unsupported_edges"] == [sorted([a, c])]
    assert conflict["unexplained_edges"] == [sorted([a, b])]
    row.update(member_ids=[a, b], ordered_module_ids=[a, b], edges=[[a, b]])
    split, report = reverse_check(plan, topology)
    assert report["ambiguous"] == 1 and not report["supported"]
    assert any(p["type"] == "original_path_boundary" for p in split)
    assert {p["type"] for p in problems} == {"unexplained_wiring", "original_order_conflict"}
    assert next(p for p in problems if p["type"] == "unexplained_wiring")["source_ref"]["bbox"][1] == 100


def test_group_decisions_and_low_resolution_count_evidence(tmp_path):
    from pv_agent.coverage import record_count

    _wiring_pdf(tmp_path / "book.pdf", ("Q1-01(2)", "Q2-01(2)"))
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "book.pdf")["task_id"]
    _, view = tools.view_unit(store, task, "P1", scale=.3)
    tools.view_unit(store, task, "P2")
    tools.classify_units(store, task, {"P2": IGNORE}, groups=[{"unit_ids": ["P1", "P2"], "decision": WIRING}])
    decisions = store.read_artifact(task, "units")["decisions"]
    assert decisions["P1"]["decision"] == "extract" and decisions["P2"]["decision"] == "ignore"
    with pytest.raises(ValueError, match="view_unit"):
        record_count(store, task, count=1, unit_id="P1", source_ref=view["source_ref"], basis="Drawing total")


def test_early_scope_can_keep_investigating_until_late_trial(tmp_path, monkeypatch):
    _wiring_pdf(tmp_path / "book.pdf", ("Q1-01(2)",))

    async def run():
        async with client_for(tmp_path) as client:
            ready = asyncio.Event()
            measure = client._measure

            async def delayed(plan):
                await ready.wait()
                return await measure(plan)

            monkeypatch.setattr(client, "_measure", delayed)
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None), None, lambda *_: None)
            await gateway.bind("book.pdf", {})
            await gateway.invoke("lead", "view_unit", {"unit_id": "P1", "scale": .3}, gateway.units)
            args = {"units": {"P1": IGNORE}}
            result = json.loads(await gateway.invoke("lead", "classify_units", args, gateway.units))
            assert result["pending"] and not client.scope.exists()
            await gateway.invoke("lead", "view_unit", {"unit_id": "P1"}, gateway.units)
            result = json.loads(await asyncio.wait_for(gateway.invoke("lead", "classify_units", args, gateway.units), 5))
            assert result["first_trial"]["status"] == "running"
            assert client.scope.exists() and not client.report.exists()
            await gateway.invoke("lead", "classify_units", {"units": {"P1": WIRING}}, gateway.units)
            ready.set()
            page = await gateway.invoke("lead", "read_artifact", {"role": "first_trial"}, gateway.units)
            assert json.loads(page)["first_trial"]["outside_scope"] == ["P1"]
            assert not gateway.receipt.exists()

    asyncio.run(run())


def test_density_outlier_highlighted_without_excluding_pages():
    from pv_topology.tools.survey import observation_groups

    units = [dict(unit_id=f"P{i}", kind="page", signals=dict(array_like=n, linework=10))
             for i, n in enumerate([42] * 8 + [4])]
    groups = observation_groups(units)
    assert [uid for group in groups for uid in group["units"]] == [u["unit_id"] for u in units]
    assert [group["inspect_detail"] for group in groups] == [[], ["P8"]]
