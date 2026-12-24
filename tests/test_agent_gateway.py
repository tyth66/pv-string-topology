import asyncio
from datetime import timedelta
import json
import sys
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("jsonschema")
pytest.importorskip("langchain_core")
pytest.importorskip("opentelemetry")
pytest.importorskip("opensandbox")
pytest.importorskip("pydantic_settings")
pytest.importorskip("mcp")
pymupdf = pytest.importorskip("pymupdf")
SecretStr = pytest.importorskip("pydantic").SecretStr

from pv_agent.gateway import Gateway, WorkspacePersistenceError, client_for
from pv_agent.settings import AgentSettings
import pv_agent.sandbox as sandbox_module
from pv_topology.extract.region_extraction import fingerprint
from pv_topology.interfaces import operations


def _draw_wiring_page(page, label):
    for x in (32, 60):
        page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
    page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
    page.insert_text((34, 41), label, fontsize=8)


def _wiring_pdf(path, labels=("Q1-01(2)",)):
    with pymupdf.open() as document:
        for label in labels:
            page = document.new_page(width=140, height=90)
            _draw_wiring_page(page, label)
        document.save(path)


def _pdf_config(pages=(1,)):
    return {
        "mode": "pdf",
        "scope": {"regions": [{"pages": list(pages), "parameters": "view"}]},
        "parameters": {"view": {
            "module": {"stroke": [.4, .4, .4], "size_pt": [20, 10], "size_tolerance_pt": .05},
            "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]],
                      "width_range": [.62, .67], "min_span": 15, "join_tolerance": .05},
            "label": {"style": "native_text", "id_pattern": r"(Q\d+-\d+)\((\d+)\)",
                      "match_distance_pt": 12, "match_margin_pt": 2},
        }},
    }


def _settings(**kwargs):
    return AgentSettings(_env_file=None, **kwargs)


async def _review_count(gateway, unit_ids, count, basis):
    with gateway.review_session():
        for unit_id in unit_ids:
            await gateway.invoke("reviewer", "view_unit", {"unit_id": unit_id}, set(unit_ids))
        return await gateway.record_independent_observation(unit_ids, count, basis)


def test_local_gateway_config_role_isolation_and_audit(tmp_path):
    _wiring_pdf(tmp_path / "book.pdf", ("Q1-01(2)", "Q2-01(2)"))

    async def exercise():
        events = []
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None,
                          lambda status, data: events.append((status, data)))
        async with gateway.client:
            with pytest.raises(ValueError, match="task directory"):
                await gateway.bind("../book.pdf", {})
            booklet = await gateway.bind("book.pdf", {})
            assert booklet["task_id"] == gateway.task
            assert gateway.units == {"P1", "P2"}
            assert (await gateway.bind("book.pdf", {}))["task_id"] == gateway.task

            lead = {tool.name: tool for tool in gateway.available("lead")}
            reviewer = {tool.name: tool for tool in gateway.available("reviewer", {"P1"})}
            analyst = {tool.name: tool for tool in gateway.available("analyst", {"P1"})}
            assert len(lead) == 21
            assert set(reviewer) == {"view_unit", "query_primitives", "calibrate_region"}
            assert set(analyst) == {
                "view_unit", "query_primitives", "calibrate_region", "plan_regions", "trial_regions",
                "read_trial", "trial_glyphs", "merge_regions", "match_access", "compile_topology",
                "validate_topology", "read_candidate", "list_candidates", "diff_candidates",
            }
            assert "read_artifact" not in analyst and "extract" not in reviewer
            assert "select_candidate" in lead and "select_candidate" not in analyst
            assert "record_string_count" in lead
            assert "record_string_count" not in analyst and "record_string_count" not in reviewer
            record_schema = lead["record_string_count"].args_schema
            assert set(record_schema["required"]) == {"count", "unit_id", "source_ref", "basis"}
            assert "difference_basis" in record_schema["properties"]
            assert "independent_review_id" in record_schema["properties"]
            assert record_schema["additionalProperties"] is False

            extract = lead["extract"]
            schema = extract.args_schema
            assert "extraction_config" in schema["properties"]
            assert "config" not in schema["properties"]
            assert "task_id" not in schema["properties"]
            assert schema["additionalProperties"] is False
            assert "extraction_config" in extract.description

            view = await reviewer["view_unit"].ainvoke({"unit_id": "P1"})
            assert [block["type"] for block in view] == ["text", "image_url"]
            assert view[1]["image_url"]["url"].startswith("data:image/png;base64,")
            view_meta = json.loads(view[0]["text"])
            assert view_meta["source_ref"]["coordinate_frame"] == "pdf_display_pt"
            assert view_meta["source_ref"]["unit_id"] == "P1"

            primitives = await reviewer["query_primitives"].ainvoke({"unit_id": "P1", "kind": "text"})
            assert isinstance(primitives, str)
            summary = json.loads(primitives)
            assert summary["projection"] == "text_lines"
            assert summary["records"][0][0] == "Q1-01(2)"
            exact = json.loads(await reviewer["query_primitives"].ainvoke({
                "unit_id": "P1", "kind": "text", "detail": True,
            }))
            assert exact["records"][0]["text"] == "Q1-01(2)"

            denied_overlay = await reviewer["view_unit"].ainvoke({"unit_id": "P1", "overlay": True})
            denied_unit = await reviewer["view_unit"].ainvoke({"unit_id": "P2"})
            assert "error" in denied_overlay and "error" in denied_unit
            assert "error" in await gateway.invoke(
                "reviewer", "read_artifact", {"role": "topology"}, {"P1"})
            assert "error" in await gateway.invoke(
                "reviewer", "extract", {}, {"P1"})
            assert "error" in await gateway.invoke(
                "reviewer", "view_unit", {"task_id": "0" * 32, "unit_id": "P1"}, {"P1"})

            await gateway.invoke("lead", "view_unit", {"unit_id": "P2"}, gateway.units)
            classified = json.loads(await gateway.invoke("lead", "classify_units", {"units": {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "visible modules and cable"},
                "P2": {"decision": "ignore", "roles": [], "reason": "blank page"},
            }}, gateway.units))
            assert classified["classified"] == 2

            extracted = await extract.ainvoke({"extraction_config": {
                "declared_totals": {"module_count": 99, "source_ref": view_meta["source_ref"]},
            }})
            assert isinstance(extracted, str)
            result = json.loads(extracted)
            assert result["region_results"]["P1-R1"]["modules"] == 2
            assert result["module_check"]["design"] == 99
            assert result["module_check"]["consistent"] is False
            assert (tmp_path / "selection.json").is_file()

            actions = [json.loads(line) for line in (tmp_path / "actions.jsonl").read_text().splitlines()]
            assert any(item["role"] == "reviewer" and item["tool"] == "extract" and item.get("error")
                       for item in actions)
            assert any(item["role"] == "reviewer" and item["tool"] == "view_unit" and "args" in item
                       for item in actions)
            assert any(status == "running" for status, _ in events)

    asyncio.run(exercise())


def test_write_tools_persist_files_revision_and_selection_before_progress(tmp_path):
    _wiring_pdf(tmp_path / "book.pdf", ("Q1-01(2)", "Q2-01(2)"))
    config = _pdf_config((1,))
    revision_path = tmp_path / "workspace_revision.json"
    revision_path.write_text(json.dumps({"revision": 7}), encoding="utf-8")
    captured = {}

    async def exercise():
        events = []
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None, lambda status, data: None)

        def progress(status, data):
            revision = data.get("workspace_revision")
            if revision is None:
                return
            task_dir = tmp_path / "runs" / gateway.task
            units = json.loads((task_dir / "units.json").read_text(encoding="utf-8"))
            selection = tmp_path / "selection.json"
            events.append({
                "status": status,
                "revision": revision,
                "file_revision": json.loads(revision_path.read_text(encoding="utf-8"))["revision"],
                "views": len(units.get("views") or []),
                "decisions": len(units.get("decisions") or {}),
                "trials": len(list((task_dir / "trials").glob("*"))) if (task_dir / "trials").is_dir() else 0,
                "trial_digests": len(list((task_dir / "trials").glob("*/digests.json")))
                if (task_dir / "trials").is_dir() else 0,
                "candidates": len(list((task_dir / "candidates").glob("*")))
                if (task_dir / "candidates").is_dir() else 0,
                "candidate_inputs": len(list((task_dir / "candidates").glob("*/inputs.json")))
                if (task_dir / "candidates").is_dir() else 0,
                "selection": json.loads(selection.read_text(encoding="utf-8")) if selection.is_file() else None,
                "result": (task_dir / "result" / "result.json").is_file(),
                "preview_task_id": data.get("preview_task_id"),
                "preview_invalidated": data.get("preview_invalidated"),
            })

        gateway.progress = progress
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            captured["task_id"] = gateway.task
            await gateway.invoke("lead", "view_unit", {"unit_id": "P1"}, gateway.units)
            await gateway.invoke("lead", "view_unit", {"unit_id": "P2"}, gateway.units)
            classified = json.loads(await gateway.invoke("lead", "classify_units", {"units": {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "visible wiring"},
                "P2": {"decision": "ignore", "roles": [], "reason": "blank page"},
            }}, gateway.units))
            assert classified["classified"] == 2
            plan = json.loads(await gateway.invoke(
                "lead", "plan_regions", {"config": config}, gateway.units))
            region_id = plan["regions"][0]["region_id"]
            trial = json.loads(await gateway.invoke("lead", "trial_regions", {
                "region_ids": [region_id], "config": config,
            }, gateway.units))
            candidate = json.loads(await gateway.invoke("lead", "merge_regions", {
                "selections": {region_id: trial["trial_id"]}, "config": config,
            }, gateway.units))
            extracted = json.loads(await gateway.invoke("lead", "extract", {
                "config": config,
            }, gateway.units))
            assert candidate["candidate_id"]
            assert extracted["region_results"][region_id]["status"] == "done"
            invalidated = json.loads(await gateway.invoke("lead", "classify_units", {"units": {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "changed after extract"},
            }}, gateway.units))
            assert invalidated["result_invalidated"] is True

        assert [event["revision"] for event in events] == [8, 9, 10, 11, 12, 13, 14]
        assert all(event["file_revision"] == event["revision"] for event in events)
        assert events[0]["views"] == 1
        assert events[1]["views"] == 2
        assert events[2]["decisions"] == 2
        assert events[3]["trials"] == 1
        assert events[3]["trial_digests"] == 1
        assert events[4]["candidates"] == 1
        assert events[4]["candidate_inputs"] == 1
        assert events[5]["selection"] == {"tool": "extract", "candidate": None}
        assert events[5]["result"] is True
        assert events[5]["preview_task_id"] == captured["task_id"]
        assert events[5]["preview_invalidated"] is None
        assert events[6]["selection"] is None
        assert events[6]["result"] is False
        assert events[6]["preview_task_id"] is None
        assert events[6]["preview_invalidated"] is True
        assert events[2]["preview_invalidated"] is True
        assert all(event["preview_task_id"] is None and event["preview_invalidated"] is None
                   for event in (events[0], events[1], events[3], events[4]))
        assert json.loads(revision_path.read_text(encoding="utf-8")) == {"revision": 14}

    asyncio.run(exercise())


def test_workspace_progress_runs_off_the_event_loop(tmp_path):
    _wiring_pdf(tmp_path / "book.pdf")

    async def exercise():
        loop_thread = threading.get_ident()
        progress_threads = []
        ticks = 0

        def progress(status, data):
            if "workspace_revision" in data:
                progress_threads.append(threading.get_ident())
                time.sleep(0.15)

        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None, progress)
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            task = asyncio.create_task(
                gateway.invoke("lead", "view_unit", {"unit_id": "P1"}, gateway.units)
            )
            while not task.done():
                ticks += 1
                await asyncio.sleep(0.02)
            result = await task
        assert "error" not in result
        assert progress_threads and loop_thread not in progress_threads
        assert ticks >= 3

    asyncio.run(exercise())


def test_bind_without_survey_initializes_scope_without_starting_trial(tmp_path, monkeypatch):
    _wiring_pdf(tmp_path / "book.pdf")
    calls = []

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None, lambda status, data: None)
        client_type = type(gateway.client)
        original = client_type.start_survey

        def spy(self, task_id, *, measure=True):
            calls.append(measure)
            return original(self, task_id, measure=measure)

        monkeypatch.setattr(client_type, "start_survey", spy)
        async with gateway.client:
            await gateway.bind("book.pdf", {}, start_survey=False)
            assert calls == [False]
            assert gateway.client.directory.is_dir()
            assert gateway.client.trial is None
            assert not gateway.client.report.exists()

    asyncio.run(exercise())


def test_record_string_count_uses_actual_view_ref_revisions_and_freezes_delivery(tmp_path):
    _wiring_pdf(tmp_path / "book.pdf")
    captured = {}

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), 1, lambda status, data: None)
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            lead = {tool.name: tool for tool in gateway.available("lead")}
            record = lead["record_string_count"]
            view = await lead["view_unit"].ainvoke({"unit_id": "P1"})
            assert [block["type"] for block in view] == ["text", "image_url"]
            meta = json.loads(view[0]["text"])
            source_ref = meta["source_ref"]
            assert source_ref["unit_id"] == "P1"

            missing_view = await gateway.invoke("lead", "record_string_count", {
                "count": 1,
                "unit_id": "P2",
                "source_ref": {**source_ref, "unit_id": "P2", "page": 2},
                "basis": "not actually viewed",
            }, gateway.units)
            forged_ref = await gateway.invoke("lead", "record_string_count", {
                "count": 1,
                "unit_id": "P1",
                "source_ref": {**source_ref, "bbox": [0, 0, 1, 1]},
                "basis": "modified bounds",
            }, gateway.units)
            denied_role = await gateway.invoke("analyst", "record_string_count", {
                "count": 1,
                "unit_id": "P1",
                "source_ref": source_ref,
                "basis": "not the lead agent",
            }, {"P1"})
            outside_scope = await gateway.invoke("lead", "record_string_count", {
                "count": 1,
                "unit_id": "P1",
                "source_ref": source_ref,
                "basis": "outside assigned unit scope",
            }, {"P2"})
            assert all("error" in item for item in (missing_view, forged_ref, denied_role, outside_scope))

            record_path = tmp_path / "runs" / gateway.task / "string_count.json"
            assert not record_path.exists()
            first = json.loads(await record.ainvoke({
                "count": 1,
                "unit_id": "P1",
                "source_ref": source_ref,
                "basis": "Whole-page wiring view shows one continuous string path through two modules.",
            }))
            stored_first = json.loads(record_path.read_text(encoding="utf-8"))
            assert first["revision"] == 1
            assert stored_first["revisions"][0]["source_ref"] == source_ref
            assert stored_first["digest"] == first["digest"]

            missing_difference = await gateway.invoke("lead", "record_string_count", {
                "count": 2,
                "unit_id": "P1",
                "source_ref": source_ref,
                "basis": "unexplained change",
            }, gateway.units)
            assert "difference_basis" in missing_difference["error"]
            missing_review = await gateway.invoke("lead", "record_string_count", {
                "count": 2,
                "unit_id": "P1",
                "source_ref": source_ref,
                "basis": "unreviewed change",
                "difference_basis": "The earlier recorded count missed the second visible string.",
            }, gateway.units)
            assert "independent_review_id" in missing_review["error"]
            assert json.loads(record_path.read_text(encoding="utf-8")) == stored_first

            review_two = await _review_count(
                gateway, ["P1"], 2, "Independent full-page review sees two visible string paths."
            )
            revised = json.loads(await record.ainvoke({
                "count": 2,
                "unit_id": "P1",
                "source_ref": source_ref,
                "basis": "Checked a second visible string path on the same original view.",
                "difference_basis": "The earlier recorded count missed the second visible string; the drawing shows two.",
                "independent_review_id": review_two["observation_id"],
            }))
            review_one = await _review_count(
                gateway, ["P1"], 1, "Independent full-page review sees one continuous string path."
            )
            restored = json.loads(await record.ainvoke({
                "count": 1,
                "unit_id": "P1",
                "source_ref": source_ref,
                "basis": "Rechecked the sole visible module pair and both cable endpoints.",
                "difference_basis": "The apparent second path is only a cable continuation, so the drawing shows one string.",
                "independent_review_id": review_one["observation_id"],
            }))
            assert (revised["previous_count"], revised["count"], revised["revision"]) == (1, 2, 2)
            assert (restored["previous_count"], restored["count"], restored["revision"]) == (2, 1, 3)
            assert revised["independent_review"]["observation_id"] == review_two["observation_id"]
            assert restored["independent_review"]["observation_id"] == review_one["observation_id"]

            await gateway.invoke("lead", "classify_units", {"units": {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "visible wiring page"},
            }}, gateway.units)
            config = _pdf_config()
            await lead["extract"].ainvoke({"extraction_config": config})
            topology = json.loads(await gateway.invoke(
                "lead", "read_artifact", {"role": "topology"}, gateway.units))
            route_id = topology["strings"][0]["route_id"]
            completed = json.loads(await lead["extract"].ainvoke({
                "extraction_config": {**config, "corrections": [{
                    "type": "electrical",
                    "region_id": "P1-R1",
                    "route_id": route_id,
                    "inverter_id": "INV-A",
                    "mppt": "MPPT1",
                    "terminal": "PV1",
                    "basis": "read the visible device labels",
                    "source_ref": source_ref,
                }]},
            }))
            assert completed["status"] == "completed"
            delivery = await gateway.request_delivery("selected the verified station")
            assert "accepted" in delivery
            accepted = json.loads((tmp_path / "accepted.json").read_text(encoding="utf-8"))
            assert accepted["provenance"]["effective_expected"] == 1
            assert accepted["provenance"]["string_count"]["revisions"][-1]["count"] == 1
            assert accepted["provenance"]["string_count"]["digest"] == restored["digest"]

            frozen_record = record_path.read_bytes()
            frozen_accepted = (tmp_path / "accepted.json").read_bytes()
            frozen_revision = json.loads((tmp_path / "workspace_revision.json").read_text(encoding="utf-8"))
            blocked_record = await gateway.invoke("lead", "record_string_count", {
                "count": 2,
                "unit_id": "P1",
                "source_ref": source_ref,
                "basis": "late change",
                "difference_basis": "late conflict",
            }, gateway.units)
            blocked_classify = await gateway.invoke("lead", "classify_units", {"units": {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "late change"},
            }}, gateway.units)
            blocked_python = await gateway.run_python("print('late')", {})
            assert "frozen" in blocked_record["error"]
            assert "frozen" in blocked_classify["error"]
            assert "frozen" in blocked_python["error"]
            assert record_path.read_bytes() == frozen_record
            assert (tmp_path / "accepted.json").read_bytes() == frozen_accepted
            assert json.loads((tmp_path / "workspace_revision.json").read_text(encoding="utf-8")) == frozen_revision
            captured["task"] = gateway.task

        recovered = Gateway(tmp_path, client_for(tmp_path), _settings(), 1, lambda status, data: None)
        async with recovered.client:
            await recovered.bind("book.pdf", {})
            assert recovered.task == captured["task"]
            saved = json.loads((tmp_path / "runs" / recovered.task / "string_count.json").read_text(encoding="utf-8"))
            assert saved["revisions"][-1]["count"] == 1

    asyncio.run(exercise())


def test_independent_review_count_uses_only_current_review_full_views(tmp_path):
    _wiring_pdf(tmp_path / "book.pdf")

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), 1, lambda status, data: None)
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            first = await _review_count(
                gateway, ["P1"], 1, "First independent full-page review counts one string."
            )
            assert first["views"][0]["full"] is True
            assert first["views"][0]["review_session"] == first["review_session"]

            with pytest.raises(ValueError, match="active reviewer session"):
                await gateway.record_independent_observation(
                    ["P1"], 1, "No independent review session is active."
                )

            with gateway.review_session():
                with pytest.raises(ValueError, match="full non-overlay view"):
                    await gateway.record_independent_observation(
                        ["P1"], 1, "This session did not view the original again."
                    )

            with gateway.review_session():
                await gateway.invoke(
                    "reviewer",
                    "view_unit",
                    {"unit_id": "P1", "bbox": [0, 0, 20, 20]},
                    {"P1"},
                )
                with pytest.raises(ValueError, match="full non-overlay view"):
                    await gateway.record_independent_observation(
                        ["P1"], 1, "A cropped view is not full-page count evidence."
                    )

            second = await _review_count(
                gateway, ["P1"], 1, "Second independent full-page review counts one string."
            )
            assert second["observation_id"] != first["observation_id"]
            assert second["review_session"] != first["review_session"]
            assert second["views"][0]["review_session"] == second["review_session"]

    asyncio.run(exercise())


def test_count_revision_invalidates_selection_until_reselected(tmp_path):
    _wiring_pdf(tmp_path / "book.pdf")

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), 1, lambda status, data: None)
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            lead = {tool.name: tool for tool in gateway.available("lead")}
            view = await lead["view_unit"].ainvoke({"unit_id": "P1"})
            source_ref = json.loads(view[0]["text"])["source_ref"]
            await lead["record_string_count"].ainvoke({
                "count": 1,
                "unit_id": "P1",
                "source_ref": source_ref,
                "basis": "Whole-page wiring view shows one continuous string path.",
            })
            await lead["classify_units"].ainvoke({"units": {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "visible wiring page"},
            }})
            config = _pdf_config()
            await lead["extract"].ainvoke({"extraction_config": config})
            topology = json.loads(await lead["read_artifact"].ainvoke({"role": "topology"}))
            route_id = topology["strings"][0]["route_id"]

            review_two = await _review_count(
                gateway, ["P1"], 2, "Independent full-page review counts two visible paths."
            )
            await lead["record_string_count"].ainvoke({
                "count": 2,
                "unit_id": "P1",
                "source_ref": source_ref,
                "basis": "Checked two visible string paths on the original page.",
                "difference_basis": "The earlier count missed the second visible path.",
                "independent_review_id": review_two["observation_id"],
            })
            stale = await gateway.request_delivery("selected before count revision")
            assert stale["problems"][0]["type"] == "stale_selection"

            review_one = await _review_count(
                gateway, ["P1"], 1, "Fresh independent full-page review counts one visible path."
            )
            await lead["record_string_count"].ainvoke({
                "count": 1,
                "unit_id": "P1",
                "source_ref": source_ref,
                "basis": "Rechecked the page and confirmed one continuous string path.",
                "difference_basis": "The apparent second path continues the same string and is not a second string.",
                "independent_review_id": review_one["observation_id"],
            })
            still_stale = await gateway.request_delivery("old selection after restoring count")
            assert still_stale["problems"][0]["type"] == "stale_selection"

            completed = json.loads(await lead["extract"].ainvoke({
                "extraction_config": {**config, "corrections": [{
                    "type": "electrical",
                    "region_id": "P1-R1",
                    "route_id": route_id,
                    "inverter_id": "INV-A",
                    "mppt": "MPPT1",
                    "terminal": "PV1",
                    "basis": "read the visible device labels",
                    "source_ref": source_ref,
                }]},
            }))
            assert completed["status"] == "completed"
            accepted = await gateway.request_delivery("reselected after count revision")
            assert "accepted" in accepted

    asyncio.run(exercise())


def test_independent_review_count_requires_complete_structured_reply(tmp_path, monkeypatch):
    runtime = pytest.importorskip("pv_agent.runtime")
    AIMessage = pytest.importorskip("langchain_core.messages").AIMessage
    _wiring_pdf(tmp_path / "book.pdf")

    payload = {
        "observations": "The full original page shows one visible string path.",
        "string_count": {
            "count": 1,
            "basis": "The whole original page shows one continuous string path.",
        },
    }
    exact_json = json.dumps(payload, ensure_ascii=False)
    fenced_json = "```json\n" + json.dumps(payload, ensure_ascii=False, indent=2) + "\n```"
    prose_json = "图纸说明示例：" + exact_json + "。这只是举例，不作为计数。"
    prose_fenced = "复核记录如下：\n" + fenced_json + "\n以上仅引用说明，不作为结构化计数。"
    invalid_count = json.dumps({
        "observations": "示例文字",
        "string_count": {"count": True, "basis": "不是合法计数"},
    }, ensure_ascii=False)
    replies = iter([
        (prose_json, True),
        (prose_fenced, True),
        (invalid_count, True),
        (exact_json, True),
        (fenced_json, True),
        (exact_json, False),
    ])

    class FakeReviewer:
        def __init__(self, gateway, text, should_view):
            self.gateway = gateway
            self.text = text
            self.should_view = should_view

        async def ainvoke(self, state, config=None):
            if self.should_view:
                await self.gateway.invoke("reviewer", "view_unit", {"unit_id": "P1"}, {"P1"})
            return {"messages": [AIMessage(content=self.text)]}

    def fake_build_reviewer_agent(gateway, *args, **kwargs):
        text, should_view = next(replies)
        return FakeReviewer(gateway, text, should_view)

    monkeypatch.setattr(runtime, "build_reviewer_agent", fake_build_reviewer_agent)

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), 1, lambda status, data: None)
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            review = runtime._independent_review_tool(
                gateway, gateway.settings, object(), object(), {}, []
            )
            for text in (prose_json, prose_fenced, invalid_count):
                response = json.loads(await review.ainvoke({"unit_ids": ["P1"]}))
                assert "independent_observation" not in response
                assert response["observations"] == text

            accepted = json.loads(await review.ainvoke({"unit_ids": ["P1"]}))
            assert accepted["observations"] == payload["observations"]
            assert accepted["independent_observation"]["count"] == 1

            fenced = json.loads(await review.ainvoke({"unit_ids": ["P1"]}))
            assert fenced["observations"] == payload["observations"]
            assert fenced["independent_observation"]["count"] == 1
            assert (
                fenced["independent_observation"]["observation_id"]
                != accepted["independent_observation"]["observation_id"]
            )

            evidence = json.loads(
                (tmp_path / "runs" / gateway.task / "independent_review.json").read_text(encoding="utf-8")
            )
            assert len(evidence["observations"]) == 2

            with pytest.raises(ValueError, match="full non-overlay view"):
                await review.ainvoke({"unit_ids": ["P1"]})

    asyncio.run(exercise())


def test_record_string_count_accepts_multi_page_reference_evidence(tmp_path):
    _wiring_pdf(tmp_path / "book.pdf", ("Q1-01(2)", "Q2-01(2)"))
    _wiring_pdf(tmp_path / "reference.pdf", ("Q3-01(2)",))

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None, lambda status, data: None)
        async with gateway.client:
            await gateway.bind("book.pdf", {"reference": "reference.pdf"})
            lead = {tool.name: tool for tool in gateway.available("lead")}
            reference_id = next(unit_id for unit_id in gateway.units if unit_id.startswith("ref"))
            views = {}
            for unit_id in ("P1", reference_id, "P2"):
                blocks = await lead["view_unit"].ainvoke({"unit_id": unit_id})
                views[unit_id] = json.loads(blocks[0]["text"])["source_ref"]
            assert views[reference_id]["source_id"] == "reference"
            record = lead["record_string_count"]
            for index, (unit_id, source_ref) in enumerate(views.items(), 1):
                result = json.loads(await record.ainvoke({
                    "count": 2,
                    "unit_id": unit_id,
                    "source_ref": source_ref,
                    "basis": f"Visible whole-booklet path and reference check on {unit_id} show two strings.",
                }))
                assert result["revision"] == index
            saved = json.loads((tmp_path / "runs" / gateway.task / "string_count.json").read_text(encoding="utf-8"))
            assert [item["unit_id"] for item in saved["revisions"]] == ["P1", reference_id, "P2"]

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", [ValueError, OSError, TimeoutError])
def test_write_tool_persistence_failure_propagates_as_execution_failure(tmp_path, failure):
    _wiring_pdf(tmp_path / "book.pdf")

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None, lambda status, data: None)

        def fail_progress(status, data):
            if "workspace_revision" in data:
                raise failure("snapshot store unavailable")

        gateway.progress = fail_progress
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            with pytest.raises(WorkspacePersistenceError) as caught:
                await gateway.invoke("lead", "view_unit", {"unit_id": "P1"}, gateway.units)

        assert isinstance(caught.value.__cause__, failure)
        assert not isinstance(caught.value, (ValueError, TypeError, TimeoutError, ConnectionError, OSError))
        assert json.loads((tmp_path / "workspace_revision.json").read_text(encoding="utf-8")) == {"revision": 1}

    asyncio.run(exercise())


def test_workspace_persistence_failure_aborts_agent_execution(tmp_path):
    pytest.importorskip("deepagents")
    pytest.importorskip("langchain_litellm")
    pytest.importorskip("langgraph")
    from langchain_core.language_models import BaseChatModel
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from pydantic import Field

    from pv_agent import runtime

    class ScriptedModel(BaseChatModel):
        responses: list[AIMessage]
        calls: list[int] = Field(default_factory=list)

        @property
        def _llm_type(self) -> str:
            return "pv-gateway-persistence-test"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            response = self.responses[len(self.calls)]
            self.calls.append(1)
            return ChatResult(generations=[ChatGeneration(message=response)])

    _wiring_pdf(tmp_path / "book.pdf")

    async def exercise():
        settings = _settings()
        gateway = Gateway(tmp_path, client_for(tmp_path), settings, None, lambda status, data: None)

        def fail_progress(status, data):
            if "workspace_revision" in data:
                raise OSError("task mirror unavailable")

        gateway.progress = fail_progress
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            model = ScriptedModel(responses=[
                AIMessage(content="", tool_calls=[{
                    "name": "view_unit", "args": {"unit_id": "P1"}, "id": "view-1", "type": "tool_call",
                }]),
                AIMessage(content="The tool error was swallowed and I continued"),
            ])
            agent = runtime.build_booklet_agent(tmp_path, gateway, settings, model=model, skill_files={})
            with pytest.raises(WorkspacePersistenceError) as caught:
                await agent.ainvoke(
                    {"messages": [HumanMessage(content="inspect the page")]},
                    config={"recursion_limit": 20},
                )

        assert isinstance(caught.value.__cause__, OSError)
        assert model.calls == [1]
        assert json.loads((tmp_path / "workspace_revision.json").read_text(encoding="utf-8")) == {"revision": 1}

    asyncio.run(exercise())


def test_analyst_scope_limits_trials_and_candidates(tmp_path):
    _wiring_pdf(tmp_path / "book.pdf", ("Q1-01(2)", "Q2-01(2)"))
    config = _pdf_config((1, 2))

    async def exercise():
        events = []
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None,
                          lambda status, data: events.append((status, data)))
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            for unit_id in ("P1", "P2"):
                await gateway.invoke("lead", "view_unit", {"unit_id": unit_id}, gateway.units)
            await gateway.invoke("lead", "classify_units", {"units": {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "wiring page one"},
                "P2": {"decision": "extract", "roles": ["wiring"], "reason": "wiring page two"},
            }}, gateway.units)

            plan = json.loads(await gateway.invoke(
                "analyst", "plan_regions", {"config": config}, {"P1"}))
            assert [region["region_id"] for region in plan["regions"]] == ["P1-R1"]
            assert plan["pending_units"] == []

            analyst = {tool.name: tool for tool in gateway.available("analyst", {"P1"})}
            raw_trial = await analyst["trial_regions"].ainvoke({
                "region_ids": ["P1-R1"], "extraction_config": config,
            })
            trial = json.loads(raw_trial)
            assert trial["region_results"]["P1-R1"]["modules"] == 2
            assert "error" in await gateway.invoke(
                "analyst", "trial_regions", {"region_ids": ["P2-R1"], "config": config}, {"P1"})

            lead_trial = json.loads(await gateway.invoke(
                "lead", "trial_regions", {"region_ids": ["P2-R1"], "config": config}, gateway.units))
            trial_id = trial["trial_id"]
            other_trial_id = lead_trial["trial_id"]
            readable = json.loads(await gateway.invoke("analyst", "read_trial", {
                "trial_id": trial_id, "region_id": "P1-R1", "section": "routes",
            }, {"P1"}))
            assert readable["total"] == 1
            assert "error" in await gateway.invoke("analyst", "read_trial", {
                "trial_id": other_trial_id, "region_id": "P2-R1", "section": "routes",
            }, {"P1"})

            selections = {"P1-R1": trial_id, "P2-R1": other_trial_id}
            assert "error" in await gateway.invoke(
                "analyst", "merge_regions", {"selections": selections, "config": config}, {"P1"})
            candidate = json.loads(await gateway.invoke(
                "lead", "merge_regions", {"selections": selections, "config": config}, gateway.units))
            candidate_id = candidate["candidate_id"]
            assert "error" in await gateway.invoke(
                "analyst", "read_candidate", {"candidate_id": candidate_id, "section": "routes"}, {"P1"})
            assert "error" in await gateway.invoke(
                "analyst", "compile_topology", {"candidate_id": candidate_id}, {"P1"})
            allowed = json.loads(await gateway.invoke(
                "analyst", "read_candidate", {"candidate_id": candidate_id, "section": "routes"},
                {"P1", "P2"}))
            assert allowed["section"] == "routes"
            assert "error" in await gateway.invoke(
                "analyst", "read_artifact", {"role": "result"}, {"P1", "P2"})

    asyncio.run(exercise())


def test_gateway_python_analysis_reads_only_allowed_artifacts(tmp_path, monkeypatch):
    _wiring_pdf(tmp_path / "book.pdf")
    captured = {}

    async def fake_analyze(root, settings, code, inputs):
        captured.update(root=root, settings=settings, code=code, inputs=inputs)
        return {
            "experiment": "experiment-1",
            "exit_code": 0,
            "inputs": "input-digest",
            "script": "script-digest",
            "stdout": "analysis result",
        }

    monkeypatch.setattr("pv_agent.gateway.analyze", fake_analyze)

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None, lambda status, data: None)
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            await gateway.invoke("lead", "view_unit", {"unit_id": "P1"}, gateway.units)
            await gateway.invoke("lead", "classify_units", {"units": {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "visible modules and cable"},
            }}, gateway.units)
            await gateway.invoke("lead", "extract", {}, gateway.units)

            result = await gateway.run_python("print('analysis')", {"x": 1}, ["topology", "manifest"])
            assert result["exit_code"] == 0
            assert captured["root"] == tmp_path.resolve()
            assert captured["code"] == "print('analysis')"
            assert captured["inputs"]["data"] == {"x": 1}
            assert "strings" in captured["inputs"]["topology"]
            assert "routes" in captured["inputs"]["manifest"]

            denied = await gateway.run_python("print('escape')", {}, ["result"])
            assert "Unsupported artifact" in denied["error"]
            assert captured["code"] == "print('analysis')"

            actions = [json.loads(line) for line in (tmp_path / "actions.jsonl").read_text().splitlines()]
            python_audit = [item for item in actions if item["tool"] == "run_python"]
            assert python_audit[0]["inputs"] == "input-digest"
            assert python_audit[0]["script"] == "script-digest"
            assert "print('analysis')" not in (tmp_path / "actions.jsonl").read_text()

    asyncio.run(exercise())


def test_skill_doc_prefers_source_then_installed_share(tmp_path, monkeypatch):
    source = tmp_path / "source" / "SKILL.md"
    share = tmp_path / "prefix" / "share" / "pv-string-topology" / "SKILL.md"
    monkeypatch.setattr(operations, "SKILL_DOC", source)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "prefix"))

    share.parent.mkdir(parents=True)
    share.write_text("installed skill", encoding="utf-8")
    assert operations._skill_doc_path() == share

    source.parent.mkdir(parents=True)
    source.write_text("source skill", encoding="utf-8")
    assert operations._skill_doc_path() == source

    source.unlink()
    share.unlink()
    with pytest.raises(ValueError, match="unavailable"):
        operations._skill_doc_path()


def _install_fake_sandbox(monkeypatch, *, kill_error=None, run_error=None, exit_code=0):
    calls = {"events": [], "files": {}, "create": None, "command": None, "opts": None}

    class FakeFiles:
        async def write_file(self, path, content, mode=None):
            calls["events"].append(("write", path))
            calls["files"][path] = (content, mode)

    class FakeCommands:
        async def run(self, command, opts=None):
            calls["events"].append(("run", command))
            calls["command"] = command
            calls["opts"] = opts
            if run_error is not None:
                raise run_error
            return SimpleNamespace(
                exit_code=exit_code,
                logs=SimpleNamespace(stdout=[SimpleNamespace(text="ok\n")],
                                     stderr=[SimpleNamespace(text="warn\n")]),
                error=None,
            )

    class FakeSandbox:
        id = "sandbox-test"

        def __init__(self):
            self.files = FakeFiles()
            self.commands = FakeCommands()

        @classmethod
        async def create(cls, *args, **kwargs):
            calls["events"].append("create")
            calls["create"] = (args, kwargs)
            return cls()

        async def kill(self):
            calls["events"].append("kill")
            if kill_error is not None:
                raise kill_error

        async def close(self):
            calls["events"].append("close")

    monkeypatch.setattr(sandbox_module, "Sandbox", FakeSandbox)
    return calls


def test_sandbox_has_no_host_fallback_and_cleans_up_isolated_run(tmp_path, monkeypatch):
    class NoCreate:
        @classmethod
        async def create(cls, *args, **kwargs):
            raise AssertionError("Sandbox must not be created without a configured domain")

    monkeypatch.setattr(sandbox_module, "Sandbox", NoCreate)
    unavailable = asyncio.run(sandbox_module.analyze(
        tmp_path, _settings(sandbox_domain=None), "print('no')", {"data": {"x": 1}}))
    assert "OpenSandbox is unavailable" in unavailable["error"]
    assert not (tmp_path / "experiments").exists()

    calls = _install_fake_sandbox(monkeypatch)
    settings = _settings(
        sandbox_domain="sandbox.invalid",
        sandbox_key=SecretStr("unit-test-sandbox-secret"),
        sandbox_image="python:3.12-slim",
        sandbox_timeout=12,
    )
    inputs = {"data": {"value": 3}}
    code = "print('analysis')"
    report = asyncio.run(sandbox_module.analyze(tmp_path, settings, code, inputs))

    assert report["exit_code"] == 0
    assert report["stdout"] == "ok\n"
    assert report["stderr"] == "warn\n"
    assert report["cleanup"] == {"killed": True, "closed": True}
    assert report["inputs"] == fingerprint(inputs)
    assert report["script"] == fingerprint(code)
    assert report["timeout_seconds"] == 12
    assert report["network"] == "deny"
    assert "unit-test-sandbox-secret" not in json.dumps(report)

    args, kwargs = calls["create"]
    assert args == ("python:3.12-slim",)
    assert kwargs["network_policy"].default_action == "deny"
    assert kwargs["resource"] == {"cpu": "1", "memory": "1Gi"}
    assert kwargs["timeout"] == timedelta(seconds=102)
    assert "volumes" not in kwargs and "env" not in kwargs
    assert calls["files"]["/tmp/input.json"][1] == 444
    assert calls["files"]["/tmp/analysis.py"][1] == 444
    assert calls["command"] == "python -I /tmp/analysis.py"
    assert calls["opts"].timeout == timedelta(seconds=12)
    assert calls["events"] == [
        "create", ("write", "/tmp/input.json"), ("write", "/tmp/analysis.py"),
        ("run", "python -I /tmp/analysis.py"), "kill", "close",
    ]

    experiment = tmp_path / "experiments" / report["experiment"]
    assert json.loads((experiment / "input.json").read_text()) == inputs
    assert (experiment / "analysis.py").read_text() == code
    assert json.loads((experiment / "report.json").read_text()) == report
    assert str(tmp_path) not in calls["files"]["/tmp/input.json"][0]


def test_sandbox_cleanup_failure_still_closes_and_persists_report(tmp_path, monkeypatch):
    calls = _install_fake_sandbox(monkeypatch, kill_error=RuntimeError("kill failed"),
                                  run_error=TimeoutError("wall timeout"))
    settings = _settings(sandbox_domain="sandbox.invalid", sandbox_timeout=5)
    report = asyncio.run(sandbox_module.analyze(tmp_path, settings, "print('slow')", {"data": {}}))

    assert report["error"] == "TimeoutError"
    assert report["cleanup"] == {
        "killed": False, "closed": True,
        "kill_error": "RuntimeError",
    }
    assert calls["events"][-2:] == ["kill", "close"]
    report_path = tmp_path / "experiments" / report["experiment"] / "report.json"
    assert json.loads(report_path.read_text()) == report


def test_review_focus_is_lazy_and_agent_can_recover_full_evidence(tmp_path):
    _wiring_pdf(tmp_path / "book.pdf")

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None, lambda *args: None)
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            lead = {tool.name: tool for tool in gateway.available("lead")}
            await lead["view_unit"].ainvoke({"unit_id": "P1"})
            await lead["classify_units"].ainvoke({"units": {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "visible cable"}}})
            store, task = gateway.store, gateway.task
            views = store.read_artifact(task, "units")["views"]
            result = json.loads(await lead["extract"].ainvoke({"extraction_config": _pdf_config()}))
            assert store.read_artifact(task, "units")["views"] == views
            assert not (store.task_directory(task) / "review_views").exists()
            assert "parameters" not in result["region_results"]["P1-R1"]
            saved = json.loads(await lead["read_artifact"].ainvoke({"role": "result"}))
            assert saved["region_results"]["P1-R1"]["parameters"]
            focus = result["review"]["focus"][0]
            assert focus["tiles"] and focus["first_units"] == ["P1"]
            assert "groups_ready" not in result["review"]
            index = json.loads(await lead["read_artifact"].ainvoke({"role": "review_groups"}))
            assert result["review"]["groups_ready_count"] == index["group_count"]
            full = json.loads(await lead["read_artifact"].ainvoke({"role": "review_groups", "detail": True}))
            assert "members" not in index["groups"][0]
            assert full["groups"][0]["members"]
            assert index["groups"][0]["required_action"] == full["groups"][0]["required_action"]
            args = {"groups": focus["groups"]}
            brief = await lead["review_evidence"].ainvoke(args)
            exact = await lead["review_evidence"].ainvoke({**args, "detail": True})
            header, detail = json.loads(brief[0]["text"]), json.loads(exact[0]["text"])
            assert "tiles" not in header and "objects" not in header["groups"][0]
            assert header["groups"][0]["issue_examples"]
            assert header["review_ref"] == detail["review_ref"]
            assert json.loads(brief[1]["text"])["source_ref"] == detail["tiles"][0]["source_ref"]
            assert brief[2] == exact[2]

    asyncio.run(exercise())


def test_review_summary_limits_shared_location_and_keeps_unlocated_issues():
    from pv_agent import review_context

    records = [dict(issue_id=f"i{index}", type="missing_mppt", can_defer=True, status="open",
                    source_ref={"seqnos": list(range(100))}) for index in range(100)]
    tile = {"issue_ids": [i["issue_id"] for i in records[:80]]}
    meta = {"tiles": [tile], "tiles_total": 2, "groups": [{"review_group_id": "RG-a", "issue_count": 100,
            "issues": records, "unlocated_issue_ids": ["i99"]}]}
    result = review_context.evidence_summary(meta)["groups"][0]
    assert result["issue_count"] == 100 and result["page_types"] == {"missing_mppt": 80}
    assert result["unlocated_examples"] == ["i99"]
    assert len(result["issue_examples"]) == 4
    assert "seqnos" not in json.dumps(result)
    assert review_context.tile_summary(tile)["issue_count"] == 80
    assert len(tile["issue_ids"]) == 80 and len(records[0]["source_ref"]["seqnos"]) == 100


def test_device_review_summary_keeps_native_location_and_observed_strings():
    from pv_agent.review_context import evidence_summary

    source = {"unit_id": "L1", "bbox": [10, 20, 90, 30], "entity_handles": ["M"]}
    issues = [{"issue_id": str(index), "type": "connection_unresolved", "can_defer": True,
               "table_handle": "H", "observed_string_id": name, "source_ref": source}
              for index, name in enumerate(["A-01", "A-02"])]
    group = {"review_group_id": "RG-a", "title": "A MPPT1", "issues": issues, "unlocated_issue_ids": []}
    header = evidence_summary({"groups": [group], "tiles": [{"issue_ids": ["0", "1"]}], "tiles_total": 1})
    summary, = header["groups"]
    assert summary["source_ref"] == source and summary["observed_strings"] == ["A-01", "A-02"]
    assert summary["page_types"] == {"connection_unresolved": 2}
    assert "issues" not in summary
