import asyncio
import json
from unittest.mock import patch

import pymupdf
import pytest

pytest.importorskip("langchain_core")
pytest.importorskip("opensandbox")

from pv_agent.gateway import Gateway, client_for
from pv_agent.settings import AgentSettings
from pv_topology import tools
from pv_topology.tools import reverse
from pv_topology.tools.reverse import reverse_check
from pv_topology.tools.survey import _cad_scope, _pdf_scope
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
            with patch.object(reverse, "_observe", wraps=reverse._observe) as observe:
                result = json.loads(await gateway.invoke("lead", "extract", {}, gateway.units))
            assert not observe.called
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


def _survey_book(path, *, mixed=False):
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 50), "Project specification")
        page = doc.new_page(width=400, height=300)
        for y in (40, 100):
            for x in (32, 60, 88, 116):
                page.draw_rect((x, y, x + 20, y + 10), color=(.4, .4, .4), width=.4)
            page.draw_line((25, y + 5), (145, y + 5), color=(0, .5, 0), width=.65)
            page.insert_text((34, y), f"Q1-{y}(4)", fontsize=8)
        if mixed:
            page.insert_text((250, 200), "逆变器编号", fontname="china-s")
            page.insert_text((250, 220), "组串编号", fontname="china-s")
        doc.save(path)


def test_automatic_scope_extracts_without_synthetic_views(tmp_path):
    _survey_book(tmp_path / "book.pdf")

    async def run():
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None), None, lambda *_: None)
            booklet = await gateway.bind("book.pdf", {})
            assert booklet["observation_groups"] == []
            scope = json.loads(client.scope.read_text())
            assert scope["views"] == []
            assert scope["decisions"]["P2"]["roles"] == ["wiring"]
            assert scope["decisions"]["P2"]["viewed"] is False
            assert scope["decisions"]["P1"]["decision"] == "reference"
            assert gateway.units == {"P1", "P2"}
            result = json.loads(await gateway.invoke("lead", "extract", {}, gateway.units))
            assert result["region_results"]["P2-R1"]["status"] == "done"
            assert result["region_results"]["P2-R1"]["reused"]
            assert "summary" in result["first_trial"]
            with pytest.raises(ValueError, match="classify_units"):
                tools.prepare_plan(gateway.store, gateway.task, {"unit_bounds": {"P2": [0, 0, 180, 75]}})
            same = tools.classify_units(gateway.store, gateway.task, {"P2": WIRING})
            assert not same["result_invalidated"]
            with pytest.raises(ValueError, match="view"):
                tools.classify_units(gateway.store, gateway.task, {"P2": IGNORE})
            tools.view_unit(gateway.store, gateway.task, "P2")
            tools.classify_units(gateway.store, gateway.task, {"P2": IGNORE})
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None), None, lambda *_: None)
            booklet = await gateway.bind("book.pdf", {})
            assert booklet["investigation"]["automatic"] == 1
            assert gateway.store.read_artifact(gateway.task, "units")["decisions"]["P2"]["decision"] == "ignore"

    asyncio.run(run())


def test_mixed_wiring_only_needs_its_unresolved_heading_crop(tmp_path):
    _survey_book(tmp_path / "book.pdf", mixed=True)

    async def run():
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None), None, lambda *_: None)
            booklet = await gateway.bind("book.pdf", {})
            scope = booklet["investigation"]
            assert scope["automatic"] == 1 and list(scope["pending"]) == ["P2"]
            from pv_agent.runtime import _investigation_prompt
            prompt = _investigation_prompt(scope)
            assert "P1" not in prompt and "P2" in prompt and "bbox" in prompt
            bbox = scope["pending"]["P2"]["bbox"]
            assert 0 < bbox[0] < 250 and bbox[3] < 300
            assert not client.scope.exists()
            store, task = gateway.store, gateway.task
            for bounds, scale in [([10, 10, 80, 50], 2), (bbox, .5)]:
                await gateway.invoke("lead", "view_unit", {"unit_id": "P2", "bbox": bounds, "scale": scale}, gateway.units)
                assert tools.classify_units(store, task, {"P2": {**WIRING, "origin": "automatic"}})["pending"] == 1
            await gateway.invoke("lead", "view_unit", {"unit_id": "P2", "bbox": bbox}, gateway.units)
            assert tools.classify_units(store, task, {"P2": IGNORE})["pending"] == 1
            result = json.loads(await gateway.invoke("lead", "classify_units", {"units": {"P2": WIRING}}, gateway.units))
            assert not result["pending"] and client.scope.exists()
            assert all(not v["full"] for v in json.loads(client.scope.read_text())["views"])

    asyncio.run(run())


def test_access_purpose_is_clear_even_when_a_code_is_duplicated(tmp_path):
    from test_access_calibration import _table_pdf
    from pv_topology.tools.survey import initialize_survey

    _table_pdf(tmp_path / "access.pdf", [{"group": "UNIT7", "columns": [
        {"mppt": "MPPT1", "terminal": "2", "string": "11", "count": 12},
        {"mppt": "MPPT2", "terminal": "3", "string": "11", "count": 14},
        {"mppt": "MPPT2", "terminal": "4", "string": "12", "count": 18},
    ]}])
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "access.pdf")["task_id"]
    initialize_survey(store, task)
    plan = tools.prepare_plan(store, task)
    assert not plan.pending
    assert plan.regions[0]["role"] == "access"
    assert "rows" not in plan.regions[0]["access"]
    result = tools.extract(store, task)
    assert result["region_results"]["P1-R1"]["rows"] == 3


def test_repeated_reference_and_sparse_pages_stay_in_investigation(tmp_path):
    from pv_agent.runtime import _investigation_prompt
    from pv_topology.tools.survey import initialize_survey, investigation

    _survey_book(tmp_path / "main.pdf")
    _wiring_pdf(tmp_path / "sparse.pdf")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "main.pdf", {"copy": "main.pdf", "other": "sparse.pdf"})["task_id"]
    initialize_survey(store, task)
    scope, _ = investigation(store.read_artifact(task, "units"))
    assert set(scope["pending"]) == {"P1", "P2", "ref1-P1", "ref1-P2", "ref2-P1"}
    assert "ref2-P1" in _investigation_prompt(scope)
    tools.view_unit(store, task, "ref2-P1")
    tools.classify_units(store, task, {"ref2-P1": WIRING})
    scope, _ = investigation(store.read_artifact(task, "units"))
    assert "ref2-P1" not in _investigation_prompt(scope)


def test_cad_automatic_scope_keeps_table_and_only_the_titled_frame(tmp_path):
    import ezdxf
    from test_wiring_scope import make_frame
    from pv_topology.tools.survey import initialize_survey

    doc = ezdxf.new()
    model = doc.modelspace()
    make_frame(model, 0, 20, "防雷平面图")
    frame = make_frame(model, 230, 10, "组串接线图")
    model.add_text("INV1-01(10)", dxfattribs={"insert": (250, 18), "height": 2})
    doc.saveas(tmp_path / "views.dxf")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "views.dxf")["task_id"]
    ledger = store.read_artifact(task, "units")
    signals = ledger["units"][0]["signals"]
    signals["access_layer_candidates"] = {"access_table_layer_candidates": ["grid"],
                                          "access_text_layer_candidates": ["txt"]}
    store.write_artifact(task, "units", ledger)
    initialize_survey(store, task)
    plan = tools.prepare_plan(store, task)
    assert not plan.pending
    access, wiring = plan.regions
    assert access["access"] == {"access_table_layer": "grid", "access_text_layer": ["txt"]}
    assert wiring["role"] == "wiring" and wiring["bounds"] == frame


def _reference_pdf_unit(**signals):
    base = {
        "module_like": 0, "array_like": 0, "linework": 10, "label_count": 0,
        "access_headings": 0, "mppt_tokens": 0, "word_count": 20,
        "raster_fraction": 0.0, "system_tokens": 4, "title_hints": [],
        "reference_title_hints": [], "access_title_hints": [],
    }
    base.update(signals)
    return {"signals": base, "suggested": {"roles": ["system"]}}


def test_pdf_scope_autoclassifies_explicit_reference_and_system_pages():
    task = {"sources": {}}
    for title in ("设计说明", "design notes"):
        notes = _reference_pdf_unit(reference_title_hints=[title], raster_fraction=1, system_tokens=28)
        assert _pdf_scope(notes, task)["roles"] == ["notes"]
    assert _pdf_scope(_reference_pdf_unit(
        reference_title_hints=["一次主接线图"], wiring_review=True), task) == {
            "decision": "reference", "roles": ["system"], "reason": "参考图标题 一次主接线图"}
    assert _pdf_scope(_reference_pdf_unit(
        access_title_hints=["光伏发电侧电气连接图"], raster_fraction=1.0,
        system_tokens=1, module_like=3, array_like=1, wiring_review=True), task) == {
            "decision": "reference", "roles": ["system"], "reason": "系统连接图标题"}
    assert _pdf_scope(_reference_pdf_unit(
        raster_fraction=1.0, system_tokens=28, wiring_review=True), task) == {
            "decision": "reference", "roles": ["system"], "reason": "无组件阵列的系统图"}
    assert _pdf_scope(_reference_pdf_unit(
        module_like=2000, array_like=1500, word_count=120, system_tokens=0,
        wiring_review=True), task) == {
            "decision": "reference", "roles": ["drawing"], "reason": "组件结构图无组串编号"}
    assert _pdf_scope(_reference_pdf_unit(
        module_like=168, array_like=100, word_count=221, system_tokens=54,
        wiring_review=True), task) == {
            "decision": "reference", "roles": ["system"], "reason": "无组串编号的系统图"}
    assert _pdf_scope(_reference_pdf_unit(
        module_like=56, array_like=10, word_count=27, system_tokens=1,
        linework=37919, wiring_review=True), task) == {
            "decision": "reference", "roles": ["drawing"], "reason": "组件结构图无组串编号"}


def test_pdf_scope_extracts_parseable_access_table_before_system_fallback(tmp_path, monkeypatch):
    source = tmp_path / "table.pdf"
    source.write_bytes(b"placeholder")
    unit = _reference_pdf_unit(access_headings=6, mppt_tokens=81, system_tokens=213)
    unit["unit_id"] = "P2"
    unit["suggested"] = {"roles": ["access"]}
    unit["source_ref"] = {"source_id": "main", "page": 2, "unit_id": "P2"}
    task = {"sources": {"main": {"drawing": str(source)}}}
    monkeypatch.setattr(
        "pv_topology.tools.survey._pdf_access_calibration",
        lambda *args: {"summary": {"status": "parsed", "rows": 128},
                       "access": {"title": "逆变器接入表格", "row_tolerance_pt": 1.0,
                                  "column_tolerance_pt": 3.0, "data_x_bounds_pt": [0.0, 100.0]}},
    )
    result = _pdf_scope(unit, task)
    assert result["decision"] == "extract"
    assert result["roles"] == ["access"]


def test_cad_paper_layout_without_labels_is_reference_only():
    unit = {"source_ref": {"layout": "图纸"}, "signals": {
        "empty_sheet": False, "label_count": 0, "module_like": 388, "linework": 100,
        "access_headings": 0, "mppt_tokens": 0, "wiring_review": True,
    }}
    assert _cad_scope(unit) == {
        "decision": "reference", "roles": ["drawing"], "reason": "纸空间布局无可绑定串号"}
