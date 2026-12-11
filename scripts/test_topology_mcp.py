"""Exercise the topology tools over a real MCP stdio session."""

from base64 import b64decode
from contextlib import asynccontextmanager
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import ezdxf
import pymupdf
from PIL import Image

try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
except ModuleNotFoundError as exc:
    if exc.name != "mcp":
        raise
    raise unittest.SkipTest("Install requirements-mcp.txt to run the MCP integration tests.") from exc

from test_compile_topology import sample
from run_topology import Run
from task_submission import restore_result, result_snapshot
from topology_mcp import JSON_BYTES, CadAccessRequest, ToolFault, paging_reply, select_data

SERVER = Path(__file__).with_name("topology_mcp.py").resolve()


@asynccontextmanager
async def connected(root, server=SERVER):
    params = StdioServerParameters(command=sys.executable, args=[str(server)], cwd=root)
    async with stdio_client(params) as (input_stream, output_stream):
        async with ClientSession(input_stream, output_stream) as session:
            await session.initialize()
            yield session


async def invoke(session, tool, **arguments):
    result = await session.call_tool(tool, arguments)
    if result.isError:
        raise AssertionError(f"{tool}: {result.content}")
    return result.structuredContent, [item for item in result.content if item.type == "image"]


async def manual_image_draft(session):
    found, _ = await invoke(session, "discover", source="drawing.png")
    task_id = found["task_id"]
    full, _ = await invoke(session, "view_evidence", task_id=task_id, request={"kind": "bitmap"})
    manifest = sample()
    manifest["source"]["sha256"] = found["sources"]["main"]["sha256"]
    manifest["source"]["inverter_groups"] = [
        {"group_id": group, "inverter_id": f"INV-{group}", "source_refs": [full["source_ref"]]}
        for group in ("A", "B")]
    for label in manifest["labels"]:
        label["source_ref"] = full["source_ref"]
    for route in manifest["routes"]:
        route["source_ref"] = full["source_ref"]
    draft, _ = await invoke(session, "extract", task_id=task_id, config={
        "extraction": {"mode": "manual_image", "manifest": manifest},
        "review": {"whole_book": {"guided": False, "source_first": False, "pages": [{
            "source_ref": full["source_ref"], "reason": "Single reviewed image",
            "wiring": [full["source_ref"]],
        }]}},
    })
    review, _ = await invoke(session, "read_artifact", task_id=task_id, role="whole_book_review")
    final = {"review": {"whole_book": {
        "census": [{"source_ref": full["source_ref"], "string_ids": ["A-01", "B-01"]}],
        "verified": {"draft_sha256": review["data"]["draft_sha256"], "string_ids": ["A-01", "B-01"]},
        "mppt_unresolved": [{"string_ids": ["A-01", "B-01"],
                             "reason": "The image has no printed port statement.",
                             "source_refs": [full["source_ref"]]}],
    }}}
    return task_id, manifest, draft, final


class TopologyMCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_schemas_are_explicit_and_inputs_are_strict(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with pymupdf.open() as doc:
                doc.new_page(width=100, height=100).insert_text((10, 20), "Drawing")
                doc.save(root / "plan.pdf")
            async with connected(root) as session:
                schemas = {tool.name: (tool.outputSchema or {}) for tool in (await session.list_tools()).tools}
                expected = {"status", "diagnostics", "next_action", "artifacts", "review_work", "request_status",
                            "config_applied", "task_revision", "error"}
                for name in ("discover", "extract", "finalize", "advance"):
                    self.assertLessEqual(expected, set(schemas[name].get("properties", {})), name)
                self.assertLessEqual({"data", "next_offset", "total"},
                                     set(schemas["read_artifact"]["properties"]))
                for name in ("view_evidence", "view_evidence_batch"):
                    self.assertEqual(sorted(schemas[name]["properties"]), ["images"])
                found, _ = await invoke(session, "discover", source="plan.pdf")
                task_id = found["task_id"]
                task_config, _ = await invoke(session, "read_artifact", task_id=task_id, role="task_config")
                self.assertEqual(task_config["data"]["whole_book"]["policy_version"], 2)
                self.assertTrue(task_config["data"]["whole_book"]["observation_first"])
                # A mistyped review key must be rejected with its path, not silently dropped.
                typo = await session.call_tool("extract", {"task_id": task_id,
                                                           "config": {"review": {"gylph_map": {}}}})
                payload = typo.structuredContent
                self.assertEqual(payload["request_status"], "rejected")
                self.assertEqual(payload["error"]["code"], "invalid_config")
                self.assertEqual(payload["error"]["field"], "review.gylph_map")
                mistyped = await session.call_tool("view_evidence", {"task_id": task_id, "request": {
                    "kind": "image", "role": ["page_review_sheet"]}})
                self.assertTrue(mistyped.isError)
                self.assertIn("role", mistyped.content[0].text)
                # The same strictness applies inside a batch record.
                record = await session.call_tool("extract", {"task_id": task_id, "config": {"review": {
                    "whole_book": {"page_checks": [{"target": {"source_id": "main", "page": 1},
                                                    "revision": "r", "source_ref": {"source_id": "main", "page": 1},
                                                    "reason": "second read", "wirings": []}]}}}})
                record_payload = record.structuredContent
                self.assertEqual(record_payload["request_status"], "rejected")
                self.assertEqual(record_payload["error"]["field"], "review.whole_book.page_checks.0.wirings")

    async def test_large_access_table_pages_with_a_callable_continuation(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            drawing = root / "grid.dxf"
            doc = ezdxf.new()
            model = doc.modelspace()
            rows = 80
            top, step = 1000, 10
            model.add_text("A1逆变器接入组串参数", dxfattribs={"insert": (115, top + 10), "layer": "Grid"})
            for index in range(rows + 1):
                model.add_line((100, top - index * step), (130, top - index * step), dxfattribs={"layer": "Grid"})
            for x in (100, 110, 120, 130):
                model.add_line((x, top - rows * step), (x, top), dxfattribs={"layer": "Grid"})
            for index in range(rows):
                y = top - index * step - 3
                model.add_text(f"A1-{index + 1:02d}", dxfattribs={"insert": (104, y), "layer": "Grid"})
                model.add_text("MPPT1", dxfattribs={"insert": (114, y), "layer": "Grid"})
                model.add_text("2块/串", dxfattribs={"insert": (124, y), "layer": "Grid"})
            doc.saveas(drawing)
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source=drawing.name)
                task_id = found["task_id"]
                first, _ = await invoke(session, "view_evidence", task_id=task_id, request={
                    "kind": "cad_access", "layout": "Model", "table_layer": "Grid", "limit": 1})
                summary, = first["data"]
                self.assertGreater(summary["row_count"], 40)
                page, _ = await invoke(session, "view_evidence", task_id=task_id, request={
                    "kind": "cad_access", "layout": "Model", "table_layer": "Grid",
                    "table_id": summary["table_id"], "limit": 5})
                self.assertEqual(len(page["rows"]), 5)
                self.assertEqual(page["total"], summary["row_count"])
                self.assertEqual(page["next_offset"], 5)
                # The reply names the request that continues reading: no section parameter is required.
                follow = page["next_request"]
                self.assertEqual(follow["table_id"], summary["table_id"])
                self.assertEqual(follow["offset"], 5)
                second, _ = await invoke(session, "view_evidence", task_id=task_id, request=follow)
                self.assertEqual(len(second["rows"]), 5)
                self.assertEqual(second["offset"], 5)
                self.assertNotEqual(second["rows"][0]["string_id"], page["rows"][0]["string_id"])

    def test_oversized_entry_offers_a_callable_continuation(self):
        request = CadAccessRequest(kind="cad_access", layout="Model", table_layer="Grid", table_id="t1")
        row = {"string_id": "A1-001", "label_text": "A1-001", "mppt": "MPPT1", "count": 2,
               "mppt_candidates": [{"handle": f"H{index}", "text": "x" * 60} for index in range(400)]}
        page = select_data([row], [], None, 0, 1)
        self.assertEqual(page["entry_index"], 0)
        self.assertIn("mppt_candidates", page["keys"])
        reply = paging_reply(request, page, "rows")
        follow = reply["next_request"]
        self.assertEqual((follow["offset"], follow["limit"]), (0, 1))
        self.assertIn(follow["select_fields"][0], page["keys"])
        self.assertIn("select_fields", follow["note"])
        # The named field must actually shrink the entry below the budget, so the next call can succeed.
        trimmed = {key: row[key] for key in follow["select_fields"]}
        self.assertLess(len(json.dumps(trimmed, ensure_ascii=False).encode()), JSON_BYTES)
        narrowed = select_data([{key: row[key] for key in follow["select_fields"]}], [], None, 0, 1)
        self.assertEqual(narrowed["data"][0]["string_id"], "A1-001")
    async def test_error_codes_are_uniform_across_both_layers(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with pymupdf.open() as doc:
                doc.new_page(width=100, height=100).insert_text((10, 20), "Drawing")
                doc.save(root / "plan.pdf")
            (root / "broken.pdf").write_bytes(b"not a pdf at all")
            async with connected(root) as session:
                async def refused(tool, **arguments):
                    """Every refusal, protocol or business, answers with the same envelope."""
                    result = await session.call_tool(tool, arguments)
                    payload = result.structuredContent
                    self.assertTrue(payload, tool)
                    self.assertIn("request_status", payload, tool)
                    self.assertEqual(sorted(payload["error"]), ["code", "field", "message", "retryable"], tool)
                    return result.isError, payload

                protocol, payload = await refused("discover", source="missing.pdf")
                self.assertTrue(protocol)
                self.assertEqual((payload["error"]["code"], payload["error"]["field"]), ("source_invalid", "source"))
                self.assertFalse(payload["error"]["retryable"])
                found, _ = await invoke(session, "discover", source="plan.pdf")
                task_id = found["task_id"]
                protocol, payload = await refused("read_artifact", task_id=task_id, role="result",
                                                  section=["nope"])
                self.assertTrue(protocol)
                self.assertEqual(payload["error"]["code"], "invalid_section")
                protocol, payload = await refused("read_artifact", task_id=task_id, role="topology")
                self.assertTrue(protocol)
                self.assertEqual((payload["error"]["code"], payload["error"]["field"]),
                                 ("artifact_not_found", "role"))
                protocol, payload = await refused("view_evidence", task_id=task_id,
                                                  request={"kind": "image", "role": ["page_review_sheet"]})
                self.assertTrue(protocol)
                self.assertEqual(payload["error"]["code"], "invalid_config")
                self.assertEqual(payload["error"]["field"], "request.image.roles")
                protocol, payload = await refused("extract", task_id=task_id, config={"bogus": 1})
                self.assertFalse(protocol)
                self.assertEqual(payload["request_status"], "rejected")
                self.assertEqual((payload["error"]["code"], payload["error"]["field"]),
                                 ("invalid_config", "bogus"))
                # A corrupt original reaches the engine, which reports it as a failed call, not a protocol fault.
                broken = await session.call_tool("discover", {"source": "broken.pdf"})
                payload = broken.structuredContent
                self.assertFalse(broken.isError)
                self.assertEqual(payload["request_status"], "failed")
                self.assertEqual((payload["error"]["code"], payload["error"]["field"]),
                                 ("source_invalid", "source"))

    async def test_advance_reports_stage_and_a_self_describing_work_item(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with pymupdf.open() as doc:
                doc.new_page(width=100, height=100).insert_text((10, 20), "Drawing")
                doc.save(root / "plan.pdf")
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="plan.pdf")
                self.assertEqual(found["status"], "needs_input")
                self.assertIsInstance(found["task_revision"], int)
                self.assertEqual(found["stage"], "scope")
                task_id = found["task_id"]
                first, _ = await invoke(session, "advance", task_id=task_id)
                work = first["review_work"]
                self.assertEqual(first["stage"], "whole_book_pages")
                self.assertGreater(first["task_revision"], found["task_revision"])
                # The work item answers why, what, where, how to submit, when it is done and how to recover.
                self.assertEqual(work["kind"], "pages")
                self.assertEqual(work["reason_code"], "page_not_reviewed")
                self.assertTrue(work["why"])
                self.assertEqual(work["submission"]["config_field"], "review.whole_book.pages")
                self.assertTrue(work["submission"]["shape"])
                self.assertTrue(work["completion"])
                self.assertTrue(work["recovery"])
                self.assertRegex(work["work_id"], r"^[0-9a-f]{64}$")
                self.assertRegex(work["work_revision"], r"^[0-9a-f]{64}$")
                second, _ = await invoke(session, "advance", task_id=task_id)
                self.assertEqual(second["review_work"]["work_id"], work["work_id"])
                self.assertEqual(second["review_work"]["kind"], "blocked")
                self.assertIsNone(second["next_action"])
                self.assertEqual(second["stage"], "blocked")

            async with connected(root) as session:
                saved, _ = await invoke(session, "read_artifact", task_id=task_id, role="result")
                saved_work, _ = await invoke(session, "read_artifact", task_id=task_id, role="review_work")
                for key in ("stage", "next_action", "task_revision"):
                    self.assertEqual(saved["data"][key], second[key])
                for key in ("kind", "reason_code", "work_id", "work_revision", "items"):
                    self.assertEqual(saved_work["data"][key], second["review_work"][key])
                resumed, _ = await invoke(session, "advance", task_id=task_id, config={"review": {"whole_book": {
                    "pages": [{"source_ref": {"page": 1, "bbox": [0, 0, 100, 100]}, "reason": "Read the page."}],
                }}})
                self.assertEqual(resumed["review_work"]["kind"], "page_checks")
                self.assertIsNotNone(resumed["next_action"])
                saved, _ = await invoke(session, "read_artifact", task_id=task_id, role="result")
                self.assertEqual(saved["data"]["stage"], resumed["stage"])

    async def test_reconnected_configuration_keeps_the_no_progress_stop(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with pymupdf.open() as doc:
                doc.new_page(width=100, height=100).insert_text((10, 20), "Drawing")
                doc.save(root / "plan.pdf")
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="plan.pdf")
                task = {"task_id": found["task_id"]}
                waiting, _ = await invoke(session, "advance", **task, config={"review": {"whole_book": {
                    "guided": False, "source_first": False,
                    "pages": [{"source_ref": {"page": 1, "bbox": [0, 0, 100, 100]}, "reason": "Read the page."}],
                }}})
                self.assertEqual(waiting["review_work"]["kind"], "configuration")
                stopped, _ = await invoke(session, "advance", **task)
                self.assertEqual(stopped["stage"], "blocked")
                self.assertIn("no_progress", {item["code"] for item in stopped["diagnostics"]})
            async with connected(root) as session:
                saved, _ = await invoke(session, "read_artifact", **task, role="result")
                for key in ("stage", "next_action", "task_revision"):
                    self.assertEqual(saved["data"][key], stopped[key])
                diagnostic, = [item for item in saved["data"]["diagnostics"] if item["code"] == "no_progress"]
                self.assertEqual(diagnostic["fields"], ["scope.regions"])
                work, _ = await invoke(session, "read_artifact", **task, role="review_work")
                for key in ("kind", "reason_code", "work_id", "work_revision", "fields"):
                    self.assertEqual(work["data"][key], stopped["review_work"][key])
                self.assertEqual(work["data"]["kind"], "blocked")

    async def test_fetched_evidence_is_remembered_for_the_plan(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with pymupdf.open() as doc:
                doc.new_page(width=100, height=100).insert_text((10, 20), "Drawing")
                doc.save(root / "plan.pdf")
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="plan.pdf")
                task_id = found["task_id"]
                await invoke(session, "advance", task_id=task_id)
                await invoke(session, "view_evidence", task_id=task_id, request={
                    "kind": "pdf_crops", "crops": [{"page": 1}]})
                # The server remembers which original areas were fetched, keyed to the current draft, so a
                # string whose evidence needs several rounds does not fetch the same image twice.
                ledger = root / "runs" / "mcp" / task_id / "result" / "work" / "evidence-seen.json"
                self.assertTrue(ledger.is_file())
                self.assertEqual(len(json.loads(ledger.read_text())["areas"]), 1)

    def test_result_rollback_restores_the_index_and_removes_candidate_writes(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            result = root / "result"
            (result / "work" / "engine" / "work").mkdir(parents=True)
            original = {"status": "needs_review", "artifacts": {"draft_topology": {"path": "result/work/topology.json"}}}
            (result / "result.json").write_text(json.dumps(original))
            (result / "work" / "topology.json").write_text("{\"strings\": []}")
            (result / "work" / "engine" / "work" / "cached.json").write_text("{\"cached\": true}")
            backup = root / "backup"
            snapshot = result_snapshot(root, backup)
            # A failed candidate overwrites the indexed artifact, drops a new one and leaves scratch behind.
            (result / "work" / "topology.json").write_text("{\"strings\": [\"half\"]}")
            (result / "result.json").write_text(json.dumps({"status": "failed", "artifacts": {}}))
            (result / "work" / "coverage.json").write_text("{\"coverage\": 0}")
            (result / "work" / "engine" / "work" / "new-scratch.json").write_text("{}")
            restore_result(root, backup, *snapshot)
            self.assertEqual(json.loads((result / "result.json").read_text()), original)
            self.assertEqual((result / "work" / "topology.json").read_text(), "{\"strings\": []}")
            self.assertFalse((result / "work" / "coverage.json").exists())
            self.assertTrue((result / "work" / "engine" / "work" / "cached.json").is_file())
            self.assertTrue((result / "work" / "engine" / "work" / "new-scratch.json").is_file())

    async def test_task_revision_counts_committed_changes_and_deduplicates_requests(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with pymupdf.open() as doc:
                doc.new_page(width=100, height=100).insert_text((10, 20), "Drawing")
                doc.save(root / "plan.pdf")
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="plan.pdf")
                task_id = found["task_id"]
                self.assertEqual(found["task_revision"], 0)
                first, _ = await invoke(session, "advance", task_id=task_id)
                self.assertEqual(first["stage"], "whole_book_pages")
                # The call committed state (pages are registered), so the revision moved once.
                self.assertEqual(first["task_revision"], 1)
                # A call that commits nothing must not look like a new version to an optimistic client.
                again, _ = await invoke(session, "advance", task_id=task_id)
                self.assertEqual(again["task_revision"], 1)
                stale = await session.call_tool("advance", {"task_id": task_id, "expected_task_revision": 0})
                self.assertFalse(stale.isError)
                payload = stale.structuredContent
                self.assertEqual(payload["request_status"], "rejected")
                self.assertEqual(payload["error"]["code"], "stale_revision")
                self.assertEqual(payload["error"]["field"], "expected_task_revision")
                self.assertEqual(payload["task_revision"], 1)
                self.assertFalse(payload["config_applied"])
                self.assertEqual(payload["review_work"]["work_revision"], again["review_work"]["work_revision"])
                # Retrying one request_id returns the recorded answer instead of running the engine again.
                replay, _ = await invoke(session, "advance", task_id=task_id, request_id="r-1")
                self.assertIsNone(replay.get("deduplicated"))
                repeated, _ = await invoke(session, "advance", task_id=task_id, request_id="r-1")
                self.assertTrue(repeated["deduplicated"])
                self.assertEqual(repeated, {**replay, "deduplicated": True})
                conflict = await session.call_tool("advance", {
                    "task_id": task_id, "request_id": "r-1",
                    "config": {"review": {"whole_book": {"reset_string_checks": True}}}})
                payload = conflict.structuredContent
                self.assertEqual(payload["request_status"], "rejected")
                self.assertEqual((payload["error"]["code"], payload["error"]["field"]),
                                 ("invalid_config", "request_id"))
                self.assertEqual(payload["task_revision"], replay["task_revision"])

                work, _ = await invoke(session, "read_artifact", task_id=task_id, role="review_work")
                self.assertEqual(work["data"]["work_revision"], replay["review_work"]["work_revision"])
                newer, _ = await invoke(session, "advance", task_id=task_id, config={"review": {"whole_book": {
                    "pages": [{"source_ref": {"page": 1, "bbox": [0, 0, 100, 100]}, "reason": "Read the page."}],
                }}})
                self.assertEqual(newer["review_work"]["kind"], "page_checks")
                repeated, _ = await invoke(session, "advance", task_id=task_id, request_id="r-1")
                self.assertEqual(repeated, {**replay, "deduplicated": True})
                saved, _ = await invoke(session, "read_artifact", task_id=task_id, role="result")
                self.assertEqual(saved["data"]["task_revision"], newer["task_revision"])

    async def test_configuration_only_change_is_committed_and_increments_revision(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with pymupdf.open() as doc:
                doc.new_page(width=100, height=100).insert_text((10, 20), "Drawing")
                doc.save(root / "plan.pdf")
            async with connected(root) as session:
                for action in ("extract", "advance"):
                    with self.subTest(action=action):
                        found, _ = await invoke(session, "discover", source="plan.pdf")
                        task = {"task_id": found["task_id"]}
                        first, _ = await invoke(session, action, **task)
                        patch = {"holdouts": {"calibration_string_ids": ["S-01"]}}
                        changed, _ = await invoke(session, action, **task, config=patch,
                                                  expected_task_revision=first["task_revision"])
                        self.assertEqual(changed["next_action"], first["next_action"])
                        self.assertEqual(changed["task_revision"], first["task_revision"] + 1)
                        self.assertEqual(changed["request_status"], "applied")
                        self.assertTrue(changed["config_applied"])
                        saved, _ = await invoke(session, "read_artifact", **task, role="task_config")
                        self.assertEqual(saved["data"]["holdouts"], patch["holdouts"])
                        repeated, _ = await invoke(session, action, **task, config=patch)
                        self.assertEqual(repeated["request_status"], "observed")
                        self.assertFalse(repeated["config_applied"])
                        self.assertEqual(repeated["task_revision"], changed["task_revision"])

    def test_missing_artifacts_are_reported_as_such(self):
        from types import SimpleNamespace

        from run_topology import TaskError, publication_receipt
        from topology_mcp import indexed_artifact

        with TemporaryDirectory() as temp:
            root = Path(temp)
            result = root / "result"
            (result / "work").mkdir(parents=True)
            # A publication the task records but no longer holds is an artifact problem, not a source problem.
            with self.assertRaises(TaskError) as caught:
                publication_receipt(result, "0" * 64)
            self.assertEqual(caught.exception.code, "artifact_not_found")
            # A deleted file behind an index entry is reported the same way, naming the role to fix.
            (result / "result.json").write_text(json.dumps({
                "status": "needs_review", "sources": {}, "artifacts": {
                    "draft_topology": {"path": "result/work/topology.json", "sha256": "0" * 64}}}))
            (root / "discovery-result.json").write_text(json.dumps({"artifacts": {}}))
            with self.assertRaises(ToolFault) as caught:
                indexed_artifact(root, "draft_topology")
            self.assertEqual((caught.exception.code, caught.exception.field),
                             ("artifact_not_found", "role"))
            # Publishing pins the delivered files by digest; draft level work files are rewritten every submit
            # and are therefore not pinned.
            (result / "result.json").write_text(json.dumps({
                "status": "completed_with_unresolved", "sources": {}, "artifacts": {
                    "topology": {"path": f"publications/{'0' * 64}/topology.json", "sha256": "0" * 64},
                    "whole_book_review": {"path": "result/work/whole-book-review.json", "sha256": "0" * 64}}}))
            self.assertEqual(Run.delivered_issues(SimpleNamespace(root=result), "0" * 64),
                             ["Delivered artifact 'topology' does not match the task index."])

    async def test_pdf_filled_triangle_cable_joins_at_original_mitered_ends(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "drawing.pdf"
            with pymupdf.open() as doc:
                page = doc.new_page(width=90, height=60)
                for y in (20, 35.72):
                    page.draw_rect((15, y - 3, 25, y + 3), color=(0, 0, 1), width=.12)
                page.insert_text((16, 16), "A-01(2)", fontsize=6)
                strips = [
                    [(10, 19.64), (10, 20.36), (40.16, 20.36), (40.52, 19.64)],
                    [(40.52, 19.64), (40.16, 20.36), (54.8, 35.36), (56.36, 36.08)],
                    [(56.36, 36.08), (54.8, 35.36), (10, 35.36), (10, 36.08)],
                    [(60, 49.64), (60, 50.36), (74, 50.36), (74, 49.64)],
                    [(60, 52.64), (60, 53.36), (63, 53.36), (63, 52.64)],
                ]
                for a, b, c, d in strips:
                    for vertices in ((a, b, c, a), (a, c, d, a)):
                        shape = page.new_shape()
                        shape.draw_polyline(vertices)
                        shape.finish(color=None, fill=(0, 0, 0), closePath=False)
                        shape.commit()
                doc.save(source)
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source=source.name)
                task_id = found["task_id"]
                await invoke(session, "extract", task_id=task_id, config={
                    "scope": {"regions": [{"pages": [1], "decision": "extract", "reason": "Wiring",
                                           "parameters": "view",
                                           "source_refs": [{"page": 1, "bbox": [0, 0, 90, 60]}]}]},
                    "extraction": {"parameters": {"view": {
                        "module": {"size_pt": [6, 10], "size_tolerance_pt": .01, "stroke": [0, 0, 1]},
                        "cable": {"encoding": "filled-triangles", "fill": [[0, 0, 0]],
                                  "width_range": [.6, .8], "min_span": 5, "join_tolerance": .2},
                        "label": {"style": "native_text", "id_pattern": r"(A-\d+)\((\d+)\)",
                                  "match_distance_pt": 8, "match_margin_pt": 1},
                    }}},
                })
                report, _ = await invoke(session, "read_artifact", task_id=task_id, role="preflight_report",
                                         section=["regions", 0])
                region = report["data"]
                self.assertEqual((region["modules"], region["routes"], region["labels"]), (2, 1, 1))
                self.assertEqual(region["unassigned"], 0)
                self.assertEqual(len(region["route_candidates"][0]["source_ref"]["seqnos"]), 6)
                cables = region["calibration_stages"]["linework"]
                self.assertEqual(cables["axes_with_crossings"], 1)
                self.assertEqual(cables["axes_without_crossings"], 1)
                self.assertTrue(cables["examples"]["no_component_crossings"][0]["source_ref"]["seqnos"])
                measured, _ = await invoke(session, "read_artifact", task_id=task_id, role="preflight_report",
                                           section=["calibration_candidates", "regions", 0, "strip_candidates", 0])
                strip = measured["data"]
                self.assertAlmostEqual(strip["length_range_pt"][0], 3)
                self.assertGreater(strip["length_range_pt"][1], 40)
                short = strip["shortest_examples"][0]
                self.assertEqual(len(short["source_ref"]["seqnos"]), 2)
                self.assertEqual(short["axis_pt"], [[60, 53], [63, 53]])

    async def test_pdf_geometry_measures_fragmented_separators_and_preflight_filters_strokes(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "drawing.pdf"
            with pymupdf.open() as doc:
                page = doc.new_page(width=110, height=80)
                for x, color in ((10, (0, 0, 1)), (23, (0, 0, 1)), (36, (1, 0, 0))):
                    corners = [(x, 12), (x + 10, 12), (x + 10, 18), (x, 18)]
                    for start, stop in zip(corners, corners[1:] + corners[:1], strict=True):
                        page.draw_line(start, stop, color=color, width=.12)
                page.draw_line((8, 15), (34, 15), color=(0, .5, 0), width=.6)
                label_text = "1111-11-11111-11"
                for index, char in enumerate(label_text):
                    x = 23 + 3 * index
                    if char == "-":
                        shape = page.new_shape()
                        shape.draw_polyline([(x, 35), (x + 2, 35), (x + 2, 35.25), (x, 35.25), (x, 35)])
                        shape.finish(color=None, fill=(0, 0, 0), closePath=False)
                        shape.commit()
                    else:
                        for y in (33.25, 35.5):
                            page.draw_rect((x + .75, y, x + 1.25, y + 1.5), color=(0, 0, 0),
                                           fill=(0, 0, 0), width=.1)
                doc.save(source)
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source=source.name)
                task_id = found["task_id"]
                full_page = {"page": 1, "bbox": [0, 0, 110, 80], "source_id": "main"}
                measured, _ = await invoke(session, "view_evidence", task_id=task_id, request={
                    "kind": "pdf_geometry", "boxes": [{"page": 1, "bbox": [21, 32, 71, 38]}],
                })
                triplet, = measured["regions"][0]["fragmented_dash_candidates"]
                self.assertAlmostEqual(triplet["pitch_pt"], 3)
                self.assertEqual(triplet["dash_width_pt"], [2, 2])
                self.assertEqual(triplet["dash_max_height_pt"], .25)
                self.assertEqual(len(triplet["example"]["seqnos"]), 3)
                self.assertEqual(triplet["example"]["adjacent_center_y_deltas_pt"], [0, 0])
                pending, _ = await invoke(session, "extract", task_id=task_id, config={
                    "scope": {"regions": [{"pages": [1], "decision": "extract", "reason": "Wiring",
                                           "parameters": "view", "source_refs": [full_page]}]},
                    "extraction": {"calibration": {"glyph_distance": .15}, "parameters": {"view": {
                        "module": {"style": "segmented_rectangles", "size_bands_pt": [[5.99, 6.01], [9.99, 10.01]],
                                   "strokes": [[0, 0, 1]]},
                        "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]], "width_range": [.59, .61],
                                  "min_span": 5, "join_tolerance": .1},
                        "label": {"style": "fragmented_three_dashes", "dash_width_pt": triplet["dash_width_pt"],
                                  "dash_max_height_pt": triplet["dash_max_height_pt"], "pitch_pt": triplet["pitch_pt"],
                                  "glyph_height_pt": 4, "baseline_tolerance_pt": .5, "dash_baseline_tolerance_pt": .5,
                                  "reach_pt": 16, "match_distance_pt": 20, "match_margin_pt": 1},
                    }}},
                })
                self.assertEqual(pending["status"], "needs_input", pending["diagnostics"])
                self.assertIn("review_glyph_atlas", {item["code"] for item in pending["diagnostics"]},
                              pending["diagnostics"])
                report, _ = await invoke(session, "read_artifact", task_id=task_id, role="preflight_report",
                                         section=["regions", 0])
                self.assertEqual(report["data"]["modules"], 2)
                self.assertEqual(report["data"]["calibration_stages"]["labels"]["unmapped_runs"], 1)
                reading, = report["data"]["label_readings"]
                glyph_map = dict(zip(reading["glyphs"], label_text, strict=True))
                self.assertEqual(set(glyph_map.values()), {"1", "-"})
                atlas, _ = await invoke(session, "read_artifact", task_id=task_id, role="preflight_report",
                                        section=["glyph_index"])
                self.assertEqual([entry["id"] for entry in atlas["data"]], list(glyph_map))
                self.assertTrue(all(entry["page"] == 1 and entry["seqno"] in reading["source_ref"]["seqnos"]
                                    for entry in atlas["data"]))
                await invoke(session, "extract", task_id=task_id, config={"review": {"glyph_map": {}}})
                partial, _ = await invoke(session, "read_artifact", task_id=task_id, role="preflight_report",
                                          section=["regions", 0, "label_readings", 0])
                self.assertEqual(partial["data"]["calibration_match"]["status"], "unmapped_glyphs")
                await invoke(session, "extract", task_id=task_id, config={"review": {"glyph_map": glyph_map}})
                decoded, _ = await invoke(session, "read_artifact", task_id=task_id, role="preflight_report",
                                          section=["regions", 0, "label_readings"])
                self.assertEqual([row["label_text"] for row in decoded["data"]], [label_text])
                self.assertEqual(decoded["data"][0]["calibration_match"]["status"], "no_nearby_route")
                summary, _ = await invoke(session, "read_artifact", task_id=task_id, role="preflight_report")
                stages = summary["data"]["regions"][0]["calibration_stages"]["labels"]
                self.assertEqual((stages["runs"], stages["decoded_runs"], stages["bound_runs"]), (1, 1, 0))

    async def test_pdf_calibration_rejections_and_deltas_follow_the_same_crop(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "drawing.pdf"
            bounds = [0, 0, 100, 80]
            with pymupdf.open() as doc:
                page = doc.new_page(width=100, height=80)
                page.draw_rect((15, 20, 30, 26), color=(0, 0, 1), width=.2)
                page.draw_line((12, 23), (34, 23), color=(0, .5, 0), width=.6)
                page.insert_text((16, 19), "A-01", fontsize=6)
                doc.save(source)
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source=source.name)
                task = {"task_id": found["task_id"]}
                module = {"size_pt": [6, 15], "size_tolerance_pt": .01, "stroke": [0, 0, 1]}
                cable = {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]], "width_range": [.59, .61],
                         "min_span": 5, "join_tolerance": .1}
                label = {"style": "native_text", "id_pattern": r"(A-\d+)",
                         "match_distance_pt": 10, "match_margin_pt": 1}
                extraction = {"calibration": {"glyph_distance": .15},
                              "parameters": {"view": {"module": module, "cable": cable, "label": label}}}
                scope = {"regions": [{"pages": [1], "decision": "extract", "reason": "Wiring",
                                      "parameters": "view", "source_refs": [{"page": 1, "bbox": bounds}]}]}
                full = {"page": 1, "bbox": bounds}
                await invoke(session, "advance", **task, config={
                    "scope": scope, "extraction": extraction,
                    "review": {"whole_book": {"guided": True, "source_first": True,
                                              "pages": [{"source_ref": full, "reason": "Wiring", "wiring": [full]}]}},
                })
                for rejected_style, repeated in (("closed_rectangles", False), ("rectangles", True)):
                    module["style"] = rejected_style
                    result, _ = await invoke(session, "advance", **task, config={"extraction": extraction})
                    self.assertIn("calibration_feedback", result, result["diagnostics"])
                    feedback = result["calibration_feedback"]
                    self.assertEqual(feedback["repeated_rejection"], repeated)
                    self.assertEqual(feedback["choices"]["style"], [None, "segmented_rectangles"])
                    self.assertEqual(feedback["measurement_section"], ["calibration_candidates", "regions", 0])
                    self.assertEqual(feedback["parameter_path"],
                                     ["extraction", "parameters", "view", "module", "style"])
                del module["style"]
                preset = extraction["parameters"]["view"]
                preset["label"] = {"style": "fragmented_three_dashes", "dash_width_pt": [1, 2],
                                   "dash_max_height_pt": .5, "pitch_pt": 3, "glyph_height_pt": 4,
                                   "baseline_tolerance_pt": .5, "reach_pt": 16,
                                   "match_distance_pt": 10, "match_margin_pt": 1}
                result, _ = await invoke(session, "advance", **task, config={"extraction": extraction})
                self.assertIn("label.dash_baseline_tolerance_pt", result["calibration_feedback"]["message"])
                self.assertNotIn("preparation_failed", {issue["code"] for issue in result["diagnostics"]})
                preset["label"] = label
                cable["min_span"] = 50
                await invoke(session, "advance", **task, config={"extraction": extraction})
                region, _ = await invoke(session, "read_artifact", **task, role="preflight_report",
                                         section=["regions", 0])
                comparison = region["data"]["calibration_comparison"]
                self.assertEqual(comparison["changed_parameters"], ["cable.min_span"])
                self.assertEqual(comparison["count_delta"]["routes"], -1)
                self.assertNotIn("modules", comparison["count_delta"])
                await invoke(session, "advance", **task, config={"extraction": extraction})
                again, _ = await invoke(session, "read_artifact", **task, role="preflight_report",
                                        section=["regions", 0])
                self.assertEqual(again["data"]["calibration_comparison"], comparison)

    async def test_pdf_preflight_reports_labels_shared_across_views(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "book.pdf"
            with pymupdf.open() as doc:
                for index in range(2):
                    page = doc.new_page(width=100, height=80)
                    for y, labels in ((20, ("A-01", "A-01")), (50, ("A-02", "A-03"))):
                        page.draw_rect((15, y, 30, y + 6), color=(0, 0, 1), width=.2)
                        page.draw_line((12, y + 3), (34, y + 3), color=(0, .5, 0), width=.6)
                        page.insert_text((16, y - 1), f"{labels[index]}(1)", fontsize=7)
                doc.save(source)
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source=source.name)
                task_id = found["task_id"]
                pending, _ = await invoke(session, "extract", task_id=task_id, config={
                    "scope": {"regions": [{"pages": [1, 2], "decision": "extract", "reason": "Wiring candidates",
                                           "parameters": "view", "source_refs": [
                                               {"page": page, "bbox": [0, 0, 100, 80]} for page in (1, 2)]}]},
                    "extraction": {"parameters": {"view": {
                        "module": {"size_pt": [6, 15], "size_tolerance_pt": .01, "stroke": [0, 0, 1]},
                        "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]], "width_range": [.59, .61],
                                  "min_span": 5, "join_tolerance": .1},
                        "label": {"style": "native_text", "id_pattern": r"(A-\d+)\((\d+)\)",
                                  "match_distance_pt": 10, "match_margin_pt": 1},
                    }}},
                })
                self.assertEqual(pending["status"], "needs_input", pending["diagnostics"])
                report, _ = await invoke(session, "read_artifact", task_id=task_id, role="preflight_report",
                                         section=["shared_labels_across_pages"])
                overlap, = report["data"]
                self.assertEqual(overlap["pages"], [1, 2])
                self.assertEqual(overlap["label_counts"], [2, 2])
                self.assertEqual(overlap["shared_count"], 1)
                self.assertEqual(overlap["examples"][0]["label_text"], "A-01(1)")
                self.assertEqual([ref["page"] for ref in overlap["examples"][0]["source_refs"]], [1, 2])

    async def test_whole_pdf_task_from_original_evidence_to_audited_publication(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "drawing.pdf"
            with pymupdf.open() as doc:
                page = doc.new_page(width=140, height=125)
                for number, y in enumerate((45, 90), 1):
                    for x in (32, 60):
                        page.draw_rect((x, y - 5, x + 20, y + 5), color=(.4, .4, .4), width=.4)
                    page.draw_line((25, y), (84, y), color=(0, .5, 0), width=.65)
                    page.insert_text((34, y - 4), "A-01(2)", fontsize=8)
                page.insert_text((100, 60), "INV-A", fontsize=8)
                doc.new_page(width=140, height=125).insert_text((20, 30), "Notes")
                doc.save(source)

            async with connected(root) as session:
                inverter = {"source_id": "main", "page": 1, "bbox": [98, 54, 124, 62],
                            "coordinate_frame": "pdf_display_pt"}
                tools = await session.list_tools()
                self.assertEqual({tool.name for tool in tools.tools},
                                 {"discover", "extract", "finalize", "read_artifact", "view_evidence",
                                  "advance", "view_evidence_batch"})
                discovered, _ = await invoke(session, "discover", source=source.name)
                task_id = discovered["task_id"]
                self.assertEqual(discovered["status"], "needs_input")
                pages, _ = await invoke(session, "read_artifact", role="discovery", task_id=task_id,
                                        section=["pages"], offset=1, limit=1)
                self.assertEqual([row["page"] for row in pages["data"]], [2])
                _, sheets = await invoke(session, "view_evidence", task_id=task_id,
                                         request={"kind": "image", "roles": ["page_review_sheet_001"]})
                self.assertEqual(len(sheets), 1)
                crops, images = await invoke(session, "view_evidence", task_id=task_id, request={
                    "kind": "pdf_crops", "crops": [{"page": 1, "bbox": [20, 25, 95, 100]}, {"page": 2}],
                })
                self.assertEqual([crop["source_ref"]["page"] for crop in crops["crops"]], [1, 2])
                self.assertEqual(crops["crops"][0]["source_ref"]["source_id"], "main")
                self.assertEqual(len(images), 2)
                self.assertTrue(b64decode(images[0].data).startswith(b"\x89PNG"))
                objects, _ = await invoke(session, "view_evidence", task_id=task_id, request={
                    "kind": "pdf_objects", "page": 1, "objects": "paths", "bbox": [20, 44, 30, 46],
                })
                line, = objects["data"]
                self.assertEqual(line["source_ref"]["seqnos"], [line["seqno"]])
                self.assertNotIn("bbox", line["source_ref"])
                scope = {"regions": [
                    {"pages": [1], "decision": "extract", "reason": "Continuous wires", "parameters": "roof",
                     "evidence": {"labels": "present", "string_access": "absent"},
                     "source_refs": [crops["crops"][0]["source_ref"]]},
                    {"pages": [2], "decision": "exclude", "reason": "Notes"},
                ]}
                extraction = {"parameters": {
                    "roof": {"module": {"stroke": [.4, .4, .4], "size_pt": [20, 10], "size_tolerance_pt": .05},
                             "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]],
                                       "width_range": [.62, .67], "min_span": 15, "join_tolerance": .05},
                             "label": {"style": "native_text", "id_pattern": r"(A-\d+)\((\d+)\)",
                                       "group_id": "A", "match_distance_pt": 12, "match_margin_pt": 2}}}}
                scoped, _ = await invoke(session, "extract", task_id=task_id, config={
                    "scope": scope,
                    "review": {"inverter_groups": [{"group_id": "A", "inverter_id": "INV-A",
                                                    "source_refs": [inverter]}],
                               "whole_book": {"guided": False, "source_first": False, "pages": [
                                   {"source_ref": crops["crops"][0]["source_ref"], "reason": "Continuous wires",
                                    "wiring": [crops["crops"][0]["source_ref"]]},
                                   {"source_ref": crops["crops"][1]["source_ref"], "reason": "Notes"}]}},
                })
                self.assertEqual(scoped["next_action"]["fields"],
                                 ["extraction.parameters", "holdouts.samples", "holdouts.calibration_string_ids"])
                assessment, _ = await invoke(session, "read_artifact", task_id=task_id, role="preflight_report",
                                             section=["scope_assessment"])
                measured, _ = await invoke(session, "read_artifact", task_id=task_id, role="preflight_report",
                                           section=["calibration_candidates", "regions", 0])
                self.assertEqual(measured["data"]["page"], 1)
                preset = extraction["parameters"]["roof"]
                malformed = {"parameters": {"roof": {**preset, "module": {
                    **preset["module"], "exclude_outlines": [{"seqnos": [999999], "reason": "Unknown outline"}],
                }}}}
                preparation_error, _ = await invoke(session, "extract", task_id=task_id,
                                                    config={"extraction": malformed})
                self.assertIn("preparation_failed", {item["code"] for item in preparation_error["diagnostics"]})
                self.assertTrue(any("each exclude_outlines entry must match one detected outline" in item["message"]
                                    for item in preparation_error["diagnostics"]))
                incomplete, _ = await invoke(session, "extract", task_id=task_id, config={"extraction": extraction})
                self.assertEqual(incomplete["status"], "needs_input")
                self.assertEqual(incomplete["next_action"]["fields"],
                                 ["holdouts.samples", "holdouts.calibration_string_ids"])
                assessed_again, _ = await invoke(session, "read_artifact", task_id=task_id, role="preflight_report",
                                                 section=["scope_assessment"])
                self.assertEqual(assessed_again, assessment)
                before_config, _ = await invoke(session, "read_artifact", task_id=task_id, role="task_config")
                invalid = await session.call_tool("extract", {"task_id": task_id, "config": {
                    "holdouts": {"samples": [{"string_id": "A-02", "inverter": None, "mppt": None}]},
                }})
                # An invalid config is a structured rejection: the call wrote nothing and the task keeps
                # the state the previous call left.
                payload = invalid.structuredContent
                self.assertEqual(payload["request_status"], "rejected")
                self.assertFalse(payload["config_applied"])
                self.assertEqual(payload["task_status"], "needs_input")
                self.assertEqual(payload["error"]["code"], "invalid_config")
                self.assertEqual(payload["error"]["field"], "holdouts.samples.0.label_ref")
                self.assertTrue(payload["error"]["retryable"])
                self.assertEqual(payload["task_revision"], before_config["data"]["task_revision"])
                after_config, _ = await invoke(session, "read_artifact", task_id=task_id, role="task_config")
                self.assertEqual(after_config["data"], before_config["data"])
                report, _ = await invoke(session, "read_artifact", task_id=task_id, role="preflight_report",
                                         section=["regions", 0])
                region = report["data"]
                calibration, independent = [row["candidate_string_id"] for row in region["label_readings"]]
                self.assertNotEqual(calibration, independent)
                self.assertTrue(all(row["label_text"] == "A-01(2)" for row in region["label_readings"]))
                waiting, _ = await invoke(session, "extract", task_id=task_id,
                                          config={"holdouts": {"calibration_string_ids": [calibration]}})
                self.assertEqual(waiting["status"], "needs_input")
                self.assertEqual(waiting["next_action"]["fields"], ["holdouts.samples"])
                holdouts = {"samples": [{
                    "string_id": independent, "label_ref": region["label_readings"][1]["source_ref"],
                    "route_ref": region["label_readings"][1]["candidate_route_ref"], "inverter_id": "INV-A",
                    "mppt": None, "ordered_module_points": [[42, 90], [70, 90]],
                }]}
                guessed, _ = await invoke(session, "extract", task_id=task_id, config={"holdouts": {"samples": [{
                    **holdouts["samples"][0], "string_id": "A-01@guessed", "route_ref": {
                        "page": 1, "bbox": [25, 88, 84, 92],
                    },
                }]}})
                self.assertEqual(guessed["status"], "needs_input")
                diagnostics = [item["message"] for item in guessed["diagnostics"] if item["code"] == "review_holdout_binding"]
                self.assertTrue(any(independent in message for message in diagnostics))
                self.assertTrue(any("route_ref" in message for message in diagnostics))
                self.assertNotIn("holdout_plan", guessed["artifacts"])
                blocked, _ = await invoke(session, "finalize", task_id=task_id, config={"holdouts": holdouts})
                self.assertEqual(blocked["status"], "needs_input")
                self.assertEqual(blocked["diagnostics"][0]["code"], "draft_required")
                self.assertEqual(blocked["next_action"]["action"], "extract")
                self.assertIsNone(blocked["publication_id"])
                self.assertFalse((root / blocked["result_path"]).with_name("publications").exists())
                draft, _ = await invoke(session, "extract", task_id=task_id, config={"holdouts": holdouts})
                self.assertEqual(draft["status"], "needs_review")
                self.assertIsNone(draft["publication_id"])
                missing_plan, _ = await invoke(session, "finalize", task_id=task_id, config={"review": {"access": [{
                    "string_id": independent, "inverter_id": "INV-X", "mppt": "MPPT1",
                    "association_basis": "Fixture claim without a plan locator.",
                    "source_ref": region["label_readings"][1]["source_ref"],
                }]}})
                self.assertEqual(missing_plan["diagnostics"][0]["code"], "invalid_review_access")
                self.assertIsNone(missing_plan["publication_id"])
                narrower_scope = {"regions": [
                    {**scope["regions"][0], "bounds_pt": [16, 15, 110, 115]},
                    {"pages": [1], "decision": "exclude", "remainder": True, "reason": "Outside wiring"},
                    scope["regions"][1],
                ]}
                changed_scope, _ = await invoke(session, "finalize", task_id=task_id,
                                                config={"scope": narrower_scope})
                self.assertEqual(changed_scope["status"], "needs_input")
                self.assertEqual(changed_scope["diagnostics"][0]["code"], "draft_inputs_changed")
                self.assertEqual(changed_scope["next_action"], {"action": "extract", "fields": ["scope.regions"]})
                self.assertIsNone(changed_scope["publication_id"])
                retry, _ = await invoke(session, "finalize", task_id=task_id)
                self.assertEqual(retry["diagnostics"][0]["code"], "draft_inputs_changed")

                drawing_style = extraction["parameters"]["roof"]
                revised_extraction = {"parameters": {"roof": {
                    **drawing_style, "label": {**drawing_style["label"], "match_margin_pt": 1},
                }}}
                changed_style, _ = await invoke(session, "finalize", task_id=task_id,
                                                config={"scope": scope, "extraction": revised_extraction})
                self.assertEqual(changed_style["status"], "needs_input")
                self.assertEqual(changed_style["diagnostics"][0]["code"], "draft_inputs_changed")
                self.assertEqual(changed_style["next_action"], {"action": "extract", "fields": ["extraction"]})
                self.assertIsNone(changed_style["publication_id"])
                self.assertFalse((root / changed_style["result_path"]).with_name("publications").exists())
                incomplete, _ = await invoke(session, "extract", task_id=task_id,
                                             config={"extraction": {"parameters": {}}})
                self.assertEqual(incomplete["status"], "needs_input")
                retry, _ = await invoke(session, "finalize", task_id=task_id)
                self.assertEqual(retry["diagnostics"][0]["code"], "draft_inputs_changed")
                regenerated, _ = await invoke(session, "extract", task_id=task_id,
                                              config={"extraction": revised_extraction})
                self.assertEqual(regenerated["status"], "needs_review")
                summary, _ = await invoke(session, "read_artifact", task_id=task_id, role="preflight_report")
                self.assertEqual(summary["data"]["regions"][0]["holdout_status"], "plan_frozen")
                self.assertNotIn("label_readings", summary["data"]["regions"][0])
                legacy_labels, _ = await invoke(session, "read_artifact", task_id=task_id,
                                                 role="preflight_report", section=["regions", 0, "label_candidates"])
                self.assertEqual(len(legacy_labels["data"]), 2)
                overlay, figures = await invoke(session, "view_evidence", task_id=task_id,
                                                request={"kind": "draft_overlay", "page": 1})
                self.assertEqual([entry["page"] for entry in overlay["overlays"]], [1])
                self.assertEqual(len(figures), 1)
                messages = ("Wiring page has no per-string access table.", "Notes page has no per-string access table.")
                issues = [{"description": message, "source_refs": [crop["source_ref"]]}
                          for message, crop in zip(messages, crops["crops"], strict=True)]
                recorded, _ = await invoke(session, "finalize", task_id=task_id,
                                           config={"review": {"source_issues": issues, "whole_book": {
                                               "census": [{"source_ref": crops["crops"][0]["source_ref"],
                                                           "string_ids": [calibration, independent]}],
                                               "mppt_unresolved": [{"string_ids": [calibration, independent],
                                                                    "reason": "No per-string access table on the page.",
                                                                    "source_refs": [crops["crops"][0]["source_ref"]]}],
                                           }},
                                                   "extraction": {"expected_counts": {"string_count": 2}}})
                self.assertEqual(recorded["status"], "needs_input", recorded["diagnostics"])
                book, _ = await invoke(session, "read_artifact", task_id=task_id, role="whole_book_review")
                published, _ = await invoke(session, "finalize", task_id=task_id,
                                            config={"review": {"whole_book": {"verified": {
                                                        "draft_sha256": book["data"]["draft_sha256"],
                                                        "string_ids": [calibration, independent]}}},
                                                    "extraction": {"expected_counts": {"string_count": 2}}})
                self.assertEqual(published["status"], "completed_with_unresolved")
                self.assertEqual(set(published["artifacts"]), {"topology", "report"})
                self.assertTrue((root / published["result_path"]).is_file())
                topology, _ = await invoke(session, "read_artifact", role="topology", task_id=task_id,
                                           section=["strings"], where={"string_id": independent})
                self.assertEqual([item["module_count"] for item in topology["data"]], [2])
                unresolved, _ = await invoke(session, "read_artifact", role="topology", task_id=task_id,
                                             section=["unresolved"])
                self.assertTrue({issue["description"] for issue in issues} <=
                                {issue["message"] for issue in unresolved["data"]})
                gates, _ = await invoke(session, "read_artifact", role="report", task_id=task_id,
                                        section=["coverage", "gates"])
                self.assertEqual(gates["data"]["independent_holdout"]["status"], "pass")
                self.assertEqual(gates["data"]["electrical"]["status"], "fail")
                self.assertEqual(gates["data"]["source_count"]["status"], "pass")
                audit, _ = await invoke(session, "read_artifact", role="report", task_id=task_id, section=["audit"])
                self.assertEqual(audit["data"]["status"], "consistent")
                self.assertNotIn("summary", audit["data"])
                legacy_summary, _ = await invoke(session, "read_artifact", role="report", task_id=task_id,
                                                  section=["audit", "summary"])
                self.assertEqual(legacy_summary["data"]["string_count"], 2)
                saved = (root / published["result_path"]).read_bytes()
                checked, _ = await invoke(session, "read_artifact", role="audit", task_id=task_id,
                                          publication_id=published["publication_id"])
                self.assertEqual(checked["data"]["status"], "completed_with_unresolved")
                self.assertEqual(checked["data"]["quality_level"], "whole_book")
                self.assertEqual((root / published["result_path"]).read_bytes(), saved)

    async def test_pdf_extract_outlines_only_the_label_crop_and_keeps_original_locators(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "drawing.pdf"
            with pymupdf.open() as doc:
                page = doc.new_page(width=140, height=125)
                for label, y in (("K07", 45), ("K09", 90)):
                    for x in (32, 60):
                        page.draw_rect((x, y - 5, x + 20, y + 5), color=(.4, .4, .4), width=.4)
                    page.draw_line((25, y), (84, y), color=(0, .5, 0), width=.65)
                    page.insert_text((34, y - 6), label, fontsize=10)
                page.insert_text((92, 39), "K99", fontsize=10)
                page.insert_text((34, 67), "K99", fontsize=10)
                clipped = page.get_contents()[-1]
                doc.update_stream(clipped, b"q 90 50 20 20 re W n\n" + doc.xref_stream(clipped) + b"\nQ")
                doc.save(source)
            original_bytes = source.read_bytes()
            extraction = {
                "calibration": {"glyph_distance": .04},
                "parameters": {"roof": {
                    "module": {"stroke": [.4, .4, .4], "size_pt": [20, 10], "size_tolerance_pt": .05},
                    "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]],
                              "width_range": [.62, .67], "min_span": 15, "join_tolerance": .05},
                    "label": {"style": "outlined_text", "id_pattern": r"(K[0-9]{2})",
                              "outline_bounds_pt": [30, 20, 62, 86], "glyph_height_pt": [6, 9],
                              "character_gap_pt": 2, "baseline_tolerance_pt": .5,
                              "match_distance_pt": 12, "match_margin_pt": 2},
                }},
            }
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source=source.name)
                task_id = found["task_id"]
                original, _ = await invoke(session, "view_evidence", task_id=task_id, request={
                    "kind": "pdf_objects", "page": 1, "objects": "paths",
                })
                crop, _ = await invoke(session, "view_evidence", task_id=task_id, request={
                    "kind": "pdf_crops", "crops": [{"page": 1}],
                })
                scope = {"regions": [{
                    "pages": [1], "decision": "extract", "parameters": "roof", "reason": "Continuous wires",
                    "evidence": {"labels": "present", "string_access": "absent"},
                    "source_refs": [crop["crops"][0]["source_ref"]],
                }]}
                waiting, _ = await invoke(session, "extract", task_id=task_id, config={
                    "scope": scope, "extraction": extraction,
                    "holdouts": {"calibration_string_ids": ["K07"]},
                })
                self.assertIn("review.glyph_map", waiting["next_action"]["fields"])
                _, atlas = await invoke(session, "view_evidence", task_id=task_id,
                                        request={"kind": "image", "roles": ["glyph_atlas"]})
                self.assertEqual(len(atlas), 1)
                report, _ = await invoke(session, "read_artifact", role="preflight_report", task_id=task_id,
                                         section=["regions", 0])
                region = report["data"]
                self.assertEqual((region["labels"], region["routes"], region["modules"]), (2, 2, 4))
                self.assertEqual({seqno for route in region["route_candidates"] for seqno in route["source_ref"]["seqnos"]},
                                 {path["seqno"] for path in original["data"] if path["stroke"][1] == .5})
                readings = sorted(region["label_readings"], key=lambda row: row["source_ref"]["bbox"][1])
                for row in readings:
                    self.assertEqual(row["source_ref"]["source_id"], "main")
                    self.assertNotIn("seqnos", row["source_ref"])
                glyph_map = dict(zip(readings[0]["glyphs"], "K07", strict=True))
                glyph_map.update(zip(readings[1]["glyphs"], "K09", strict=True))
                self.assertEqual(len(glyph_map), 4)
                route = max(region["route_candidates"], key=lambda row: row["bbox_pt"][1])
                draft, _ = await invoke(session, "extract", task_id=task_id, config={
                    "review": {"glyph_map": glyph_map},
                    "holdouts": {"samples": [{
                        "string_id": "K09", "label_ref": readings[1]["source_ref"], "route_ref": route["source_ref"],
                        "inverter_id": None, "mppt": None, "ordered_module_points": [[42, 90], [70, 90]],
                    }]},
                })
                self.assertEqual(draft["status"], "needs_review")
                decoded, _ = await invoke(session, "read_artifact", role="preflight_report", task_id=task_id,
                                          section=["regions", 0, "label_readings"])
                self.assertEqual({row["label_text"] for row in decoded["data"]}, {"K07", "K09"})
                rejected, _ = await invoke(session, "extract", task_id=task_id, config={
                    "review": {"glyph_map": {**glyph_map, "G00000000": "K"}},
                })
                self.assertEqual(rejected["status"], "needs_input")
                self.assertIn("invalid_glyph_map", {item["code"] for item in rejected["diagnostics"]})
                restored, _ = await invoke(session, "extract", task_id=task_id,
                                           config={"review": {"glyph_map": glyph_map}})
                self.assertEqual(restored["status"], "needs_review")
                self.assertIn("draft_reused", {item["code"] for item in restored["diagnostics"]})
                readings, _ = await invoke(session, "read_artifact", role="preflight_report", task_id=task_id,
                                            section=["regions", 0, "label_readings"])
                self.assertEqual(readings, decoded)
                # The page has no inverter evidence, so the mandatory whole-book review cannot pass.
                blocked, _ = await invoke(session, "finalize", task_id=task_id)
                self.assertEqual(blocked["status"], "needs_input", blocked["diagnostics"])
                self.assertIn("whole_book_scope", {item["code"] for item in blocked["diagnostics"]})
                self.assertIsNone(blocked["publication_id"])
                # A blocked finalize publishes no artifacts, so read the draft topology the extract left behind.
                draft = json.loads((root / "runs/mcp" / task_id / "result/work/topology.json").read_text())
                self.assertEqual({(item["string_id"], item["module_count"]) for item in draft["strings"]},
                                 {("K07", 2), ("K09", 2)})
                self.assertEqual(source.read_bytes(), original_bytes)

    async def test_scanned_pdf_extract_reads_in_crop_labels_at_original_locations(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "scan.pdf"
            with pymupdf.open() as artwork, pymupdf.open() as scan:
                page = artwork.new_page(width=120, height=100)
                page.insert_text((15, 36), "K08", fontsize=10)
                page.insert_text((15, 68), "K09", fontsize=10)
                page.insert_text((65, 36), "K99", fontsize=10)
                page.draw_line((12, 0), (12, 100), width=1)
                pixels = page.get_pixmap(matrix=pymupdf.Matrix(4, 4), colorspace=pymupdf.csGRAY)
                page = scan.new_page(width=160, height=150)
                page.insert_image((20, 25, 140, 125), pixmap=pixels)
                scan.save(source)
                self.assertEqual(page.get_text("words"), [])
                self.assertEqual(page.get_drawings(), [])
            original_bytes = source.read_bytes()

            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source=source.name)
                task_id = found["task_id"]
                crop, _ = await invoke(session, "view_evidence", task_id=task_id, request={
                    "kind": "pdf_crops", "crops": [{"page": 1}],
                })
                scope = {"regions": [{
                    "pages": [1], "decision": "extract", "parameters": "scan", "reason": "Scanned string wiring",
                    "evidence": {"labels": "present", "string_access": "absent"},
                    "source_refs": [crop["crops"][0]["source_ref"]],
                }]}
                extraction = {
                    "calibration": {"glyph_distance": .08},
                    "parameters": {"scan": {
                        "module": {"stroke": [0, 0, 0], "size_pt": [20, 10], "size_tolerance_pt": .05},
                        "cable": {"encoding": "stroked-polylines", "stroke": [[0, 0, 0]],
                                  "width_range": [.3, 1], "min_span": 15, "join_tolerance": .05},
                        "label": {"style": "outlined_text", "id_pattern": r"(K[0-9]{2})",
                                  "raster_outline_bounds_pt": [30, 45, 62, 102], "glyph_height_pt": [6, 9],
                                  "character_gap_pt": 2, "baseline_tolerance_pt": .5,
                                  "match_distance_pt": 12, "match_margin_pt": 2},
                    }},
                }
                waiting, _ = await invoke(session, "extract", task_id=task_id,
                                          config={"scope": scope, "extraction": extraction})
                self.assertIn("review_glyph_atlas", {item["code"] for item in waiting["diagnostics"]})
                _, atlas = await invoke(session, "view_evidence", task_id=task_id,
                                        request={"kind": "image", "roles": ["glyph_atlas"]})
                self.assertEqual(len(atlas), 1)
                report, _ = await invoke(session, "read_artifact", role="preflight_report", task_id=task_id,
                                         section=["regions", 0])
                region = report["data"]
                self.assertEqual((region["labels"], region["routes"], region["modules"]), (2, 0, 0))
                readings = sorted(region["label_readings"], key=lambda row: row["source_ref"]["bbox"][1])
                first, second = readings
                self.assertEqual(first["glyphs"][:2], second["glyphs"][:2])
                glyph_map = dict(zip(first["glyphs"], "K08", strict=True))
                glyph_map[second["glyphs"][2]] = "9"
                self.assertEqual(len(glyph_map), 4)

                decoded_result, _ = await invoke(session, "extract", task_id=task_id,
                                                  config={"review": {"glyph_map": glyph_map}})
                self.assertEqual(decoded_result["status"], "needs_input")
                decoded, _ = await invoke(session, "read_artifact", role="preflight_report", task_id=task_id,
                                          section=["regions", 0, "label_readings"])
                self.assertEqual({row["label_text"] for row in decoded["data"]}, {"K08", "K09"})
                expected = {"K08": [34, 52, 56, 62], "K09": [34, 84, 56, 94]}
                for row in decoded["data"]:
                    ref = row["source_ref"]
                    self.assertEqual((ref["source_id"], ref["page"], ref["coordinate_frame"]),
                                     ("main", 1, "pdf_display_pt"))
                    self.assertNotIn("seqnos", ref)
                    self.assertTrue(pymupdf.Rect(expected[row["label_text"]]).contains(pymupdf.Rect(ref["bbox"])))
                    verified, images = await invoke(session, "view_evidence", task_id=task_id, request={
                        "kind": "pdf_crops", "crops": [{"page": ref["page"], "bbox": ref["bbox"]}],
                    })
                    self.assertEqual(verified["crops"][0]["source_ref"]["bbox"], ref["bbox"])
                    self.assertEqual(len(images), 1)
                blocked, _ = await invoke(session, "finalize", task_id=task_id)
                self.assertEqual(blocked["diagnostics"][0]["code"], "draft_required")
                self.assertEqual(source.read_bytes(), original_bytes)

    async def test_scan_wiring_preserves_short_gaps_and_withholds_broken_or_ambiguous_ports(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "scan.pdf"
            with pymupdf.open() as drawing, pymupdf.open() as scan:
                artwork = drawing.new_page(width=215, height=130)
                for number, y in enumerate((35, 70, 105), 1):
                    artwork.insert_text((12, y + 3), f"K0{number}", fontsize=10)
                    for x in (35, 65):
                        artwork.draw_rect((x, y - 4, x + 15, y + 4), width=.6)
                    artwork.draw_line((50, y), (55, y), width=.6)
                    artwork.draw_line((55.75, y), (65, y), width=.6)
                    if number == 2:
                        artwork.draw_line((80, y), (110, y), width=.6)
                        artwork.draw_line((120, y), (152, y), width=.6)
                    else:
                        artwork.draw_line((80, y), (152, y), width=.6)
                    if number == 3:
                        artwork.draw_line((80, y + 2), (152, y + 2), width=.6)
                    artwork.draw_polyline([(158, y-9), (152, y-9), (152, y+15), (158, y+15)], width=.6)
                    artwork.insert_text((161, y + 8), f"MPPT{number}", fontsize=10)
                artwork.draw_line((126, 19), (126, 120), width=.7)
                pixels = artwork.get_pixmap(matrix=pymupdf.Matrix(4, 4), colorspace=pymupdf.csGRAY)
                page = scan.new_page(width=215, height=130)
                page.insert_image(page.rect, pixmap=pixels)
                scan.save(source)

            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source=source.name)
                task_id = found["task_id"]
                scope = {"regions": [{
                    "pages": [1], "decision": "extract", "reason": "Horizontal scan wiring",
                    "parameters": "scan", "source_refs": [{"page": 1, "bbox": [0, 0, 215, 130]}],
                }]}
                extraction = {
                    "calibration": {"glyph_distance": .04}, "parameters": {"scan": {
                        "label": {"style": "outlined_text", "id_pattern": r"(K[0-9]{2})", "glyph_height_pt": [6, 9],
                                  "raster_outline_bounds_pt": [7, 20, 33, 115], "baseline_tolerance_pt": 1,
                                  "character_gap_pt": 2.75, "match_distance_pt": 9, "match_margin_pt": 1},
                        "raster_wiring": {
                            "component_bounds_pt": [34, 25, 81, 115], "component_size_pt": [[13, 17], [7, 10]],
                            "port_bounds_pt": [150, 22, 154, 122], "port_text_offsets_pt": [7, 43],
                            "port_min_height_pt": 20, "port_arm_min_pt": 4, "port_max_gap_pt": 1.5,
                            "row_tolerance_pt": 3, "trace_deviation_pt": 1.5, "max_gap_pt": 1,
                            "ink_threshold": 240, "port_ink_threshold": 210,
                        },
                    }},
                }
                waiting, _ = await invoke(session, "extract", task_id=task_id,
                                          config={"scope": scope, "extraction": extraction})
                self.assertIn("review.glyph_map", waiting["next_action"]["fields"])
                preflight, _ = await invoke(session, "read_artifact", task_id=task_id, role="preflight_report",
                                            section=["regions", 0])
                region = preflight["data"]
                glyphs = {}
                for copy, label in zip(region["label_readings"], ("K01", "K02", "K03"), strict=True):
                    glyphs.update(zip(copy["glyphs"], label, strict=True))
                for port, label in zip(region["raster_wiring"]["ports"], ("MPPT1", "MPPT2", "MPPT3"), strict=True):
                    reading, = port["readings"]
                    glyphs.update(zip(reading["glyphs"], label, strict=True))
                _, _ = await invoke(session, "extract", task_id=task_id, config={"review": {"glyph_map": glyphs}})
                decoded, _ = await invoke(session, "read_artifact", task_id=task_id, role="preflight_report",
                                          section=["regions", 0, "raster_wiring", "rows"])
                rows = {row["label_text"]: row for row in decoded["data"]}
                self.assertEqual(rows["K01"]["mppt_reading"]["mppt"], "MPPT1")
                self.assertTrue(rows["K01"]["spans"][0]["gaps"])
                self.assertEqual(rows["K02"]["status"], "broken")
                self.assertEqual(rows["K03"]["status"], "ambiguous")
                self.assertNotIn("mppt_reading", rows["K02"])
                self.assertNotIn("mppt_reading", rows["K03"])

    async def test_bitmap_manifest_without_an_external_configuration_file(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "drawing.png"
            Image.new("RGB", (100, 100), "white").save(source)
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source=source.name)
                task_id = found["task_id"]
                crop, images = await invoke(session, "view_evidence", task_id=task_id,
                                            request={"kind": "bitmap", "bbox": [1, 51, 15, 60]})
                self.assertEqual(crop["source_ref"]["coordinate_frame"], "image_px")
                self.assertEqual(len(images), 1)
                full, _ = await invoke(session, "view_evidence", task_id=task_id, request={"kind": "bitmap"})
                manifest = sample()
                manifest["source"]["sha256"] = found["sources"]["main"]["sha256"]
                manifest["source"]["inverter_groups"] = [
                    {"group_id": group, "inverter_id": f"INV-{group}", "source_refs": [full["source_ref"]]}
                    for group in ("A", "B")]
                manifest["labels"][0]["source_ref"] = crop["source_ref"]
                manifest["labels"][1]["source_ref"] = full["source_ref"]
                for route in manifest["routes"]:
                    route["source_ref"] = full["source_ref"]
                draft, _ = await invoke(session, "extract", task_id=task_id, config={
                    "extraction": {"mode": "manual_image", "manifest": manifest},
                    "review": {"whole_book": {"guided": False, "source_first": False, "pages": [{
                        "source_ref": full["source_ref"], "reason": "Single reviewed image",
                        "wiring": [full["source_ref"]],
                    }]}},
                })
                self.assertEqual(draft["status"], "needs_review")
                updated_crop, _ = await invoke(session, "view_evidence", task_id=task_id,
                                               request={"kind": "bitmap", "bbox": [2, 51, 15, 60]})
                manifest["labels"][0]["source_ref"] = updated_crop["source_ref"]
                revised, _ = await invoke(session, "extract", task_id=task_id, config={
                    "extraction": {"manifest": manifest},
                })
                self.assertEqual(revised["status"], "needs_review", revised["diagnostics"])
                review, _ = await invoke(session, "read_artifact", task_id=task_id, role="whole_book_review")
                published, _ = await invoke(session, "finalize", task_id=task_id, config={
                    "extraction": {"manifest": manifest},
                    "review": {"whole_book": {
                        "census": [{"source_ref": full["source_ref"], "string_ids": ["A-01", "B-01"]}],
                        "verified": {"draft_sha256": review["data"]["draft_sha256"],
                                     "string_ids": ["A-01", "B-01"]},
                        "mppt_unresolved": [{"string_ids": ["A-01", "B-01"],
                                             "reason": "The image has no printed port statement.",
                                             "source_refs": [full["source_ref"]]}],
                    }},
                })
                self.assertEqual(published["status"], "completed_with_unresolved")
                label, _ = await invoke(session, "read_artifact", role="topology", task_id=task_id,
                                        section=["labels", 0])
                self.assertEqual(label["data"]["source_ref"], updated_crop["source_ref"])

    async def test_manual_electrical_evidence_must_locate_the_original(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            Image.new("RGB", (100, 100), "white").save(root / "drawing.png")
            Image.new("RGB", (140, 100), "white").save(root / "access.png")
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="drawing.png",
                                        reference_sources={"access": "access.png"})
                task_id = found["task_id"]
                ref = {"source_id": "access", "coordinate_frame": "image_px", "bbox": [110, 51, 115, 60]}
                wrong_source = {**ref, "source_id": "main"}
                manifest = sample()
                manifest["source"]["sha256"] = found["sources"]["main"]["sha256"]
                group = {"group_id": "A", "inverter_id": "INV-A", "source_refs": [ref]}
                port = {"inverter_id": "INV-A", "mppt": "MPPT1", "source_ref": ref}
                claim = {"mppt": "MPPT1", "terminal": "PV01", "source_ref": ref,
                         "mppt_source_ref": ref, "terminal_source_ref": ref, "field_refs": {"terminal": ref}}
                manifest["source"].update(inverter_groups=[group], mppt_inventory=[port])
                label = manifest["labels"][0]
                label["device_ref"] = ref
                label["electrical_assignment"] = {
                    "status": "confirmed", "mppt": "MPPT1", "terminal": "PV01", "claims": [claim]}
                issue = {"kind": "access_evidence", "description": "Other string has unclear access.",
                         "candidate_string_ids": ["B-01"], "source_refs": [ref]}
                manifest["unresolved"] = [issue]
                extraction = {"mode": "manual_image", "manifest": manifest}
                for record, field, invalid in (
                    (claim, "source_ref", wrong_source),
                    (claim, "mppt_source_ref", wrong_source),
                    (claim, "terminal_source_ref", wrong_source),
                    (claim["field_refs"], "terminal", wrong_source),
                    (port, "source_ref", wrong_source),
                    (group, "source_refs", [wrong_source]),
                    (label, "device_ref", wrong_source),
                    (issue, "source_refs", [wrong_source]),
                ):
                    with self.subTest(field=field, record=list(record)):
                        previous = record[field]
                        record[field] = invalid
                        rejected, _ = await invoke(session, "extract", task_id=task_id,
                                                   config={"extraction": extraction})
                        record[field] = previous
                        self.assertEqual(rejected["status"], "failed")
                        codes = [item["code"] for item in rejected["diagnostics"]]
                        self.assertIn("invalid_electrical_evidence", codes)
                        message = next(item["message"] for item in rejected["diagnostics"]
                                       if item["code"] == "invalid_electrical_evidence")
                        self.assertIn("outside the original image", message)

                draft, _ = await invoke(session, "extract", task_id=task_id, config={"extraction": extraction})
                self.assertEqual(draft["status"], "needs_review")
                # The image has no inverter evidence, so the mandatory whole-book review blocks publication.
                blocked, _ = await invoke(session, "finalize", task_id=task_id)
                self.assertEqual(blocked["status"], "needs_input", blocked["diagnostics"])
                self.assertIn("whole_book_scope", {item["code"] for item in blocked["diagnostics"]})
                self.assertIsNone(blocked["publication_id"])
                # A blocked finalize publishes no artifacts, so read the draft topology the extract left behind.
                draft = json.loads((root / "runs/mcp" / task_id / "result/work/topology.json").read_text())
                connection = draft["electrical_topology"]["string_connections"][0]
                self.assertEqual(connection["mppt"], "MPPT1")
                self.assertEqual(connection["claims"][0]["source_ref"], ref)
                del claim["source_ref"]
                main_image = {"source_id": "main", "bbox": [0, 0, 100, 100], "coordinate_frame": "image_px"}
                registered = [
                    {"source_ref": main_image, "reason": "Single reviewed image", "wiring": [main_image]},
                    {"source_ref": {"source_id": "access", "bbox": [0, 0, 140, 100], "coordinate_frame": "image_px"},
                     "reason": "Reference access image"},
                ]
                rejected, _ = await invoke(session, "finalize", task_id=task_id,
                                           config={"extraction": {"manifest": manifest},
                                                   "review": {"whole_book": {"pages": registered}}})
                self.assertEqual(rejected["status"], "failed")
                codes = [item["code"] for item in rejected["diagnostics"]]
                self.assertIn("invalid_electrical_evidence", codes)
                message = next(item["message"] for item in rejected["diagnostics"]
                               if item["code"] == "invalid_electrical_evidence")
                self.assertIn("claims[0].source_ref is required", message)

    async def test_stdio_recovers_publication_exit_and_lost_committed_reply(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            Image.new("RGB", (100, 100), "white").save(root / "drawing.png")
            async with connected(root) as session:
                task_id, _, draft, config = await manual_image_draft(session)
            task_dir = root / "runs/mcp" / task_id
            publications = task_dir / "result/publications"
            server = root / "interrupted.py"
            imports = f"import os, signal, sys\nsys.path.insert(0, {str(SERVER.parent)!r})\nimport topology_mcp as server\n"
            server.write_text(imports + """
def interrupted(directory, request_id, request, reply, log):
    assert reply["status"] == "completed_with_unresolved"
    assert (directory / "result/work/current.json").is_file()
    os.kill(os.getpid(), signal.SIGKILL)

server.record_request = interrupted
server.mcp.run(transport="stdio")
""")
            request = {"task_id": task_id, "config": config, "request_id": "publish",
                       "expected_task_revision": draft["task_revision"]}
            async with connected(root, server) as session:
                with self.assertRaisesRegex(Exception, "Connection closed"):
                    await session.call_tool("advance", request)
            self.assertEqual(len(list(publications.iterdir())), 1)

            server.write_text(imports + """
from pathlib import Path

replace = Path.replace

def interrupted(path, target):
    if target.name == "task.json" and ".submission-pending" in path.parts:
        os.kill(os.getpid(), signal.SIGKILL)
    return replace(path, target)

Path.replace = interrupted
server.mcp.run(transport="stdio")
""")
            async with connected(root, server) as session:
                with self.assertRaisesRegex(Exception, "Connection closed"):
                    await session.call_tool("read_artifact", {"task_id": task_id, "role": "result"})
            self.assertTrue((task_dir / "task.json").is_file())
            # Also recover a journal left by an older build that removed task.json before renaming the backup.
            (task_dir / "task.json").unlink()
            async with connected(root) as session:
                restored, _ = await invoke(session, "read_artifact", task_id=task_id, role="result")
                self.assertEqual(restored["data"]["status"], "needs_review")
                self.assertEqual(restored["data"]["task_revision"], draft["task_revision"])
                self.assertFalse(list(publications.iterdir()))
                published, _ = await invoke(session, "advance", **request)
                self.assertEqual(published["status"], "completed_with_unresolved")
                self.assertEqual(published["task_revision"], draft["task_revision"] + 1)
                self.assertIsNone(published.get("deduplicated"))
            server.write_text(imports + """
commit = server.commit_submission

def interrupted(directory):
    commit(directory)
    os.kill(os.getpid(), signal.SIGKILL)

server.commit_submission = interrupted
server.mcp.run(transport="stdio")
""")
            request = {"task_id": task_id, "request_id": "lost-reply",
                       "expected_task_revision": published["task_revision"]}
            async with connected(root, server) as session:
                with self.assertRaisesRegex(Exception, "Connection closed"):
                    await session.call_tool("advance", request)

            async with connected(root) as session:
                replay, _ = await invoke(session, "advance", **request)
                self.assertTrue(replay["deduplicated"])
                self.assertEqual(replay["task_revision"], published["task_revision"])
                self.assertEqual(replay["publication_id"], published["publication_id"])
                self.assertEqual(list(publications.iterdir()), [publications / published["publication_id"]])

    async def test_failed_revision_keeps_published_artifacts_readable(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            Image.new("RGB", (100, 100), "white").save(root / "drawing.png")
            async with connected(root) as session:
                task_id, manifest, draft, final_config = await manual_image_draft(session)
                self.assertEqual(draft["status"], "needs_review")
                published, _ = await invoke(session, "finalize", task_id=task_id, config=final_config)
                self.assertEqual(published["status"], "completed_with_unresolved")
                before = {}
                for role in ("topology", "report"):
                    before[role], _ = await invoke(session, "read_artifact", task_id=task_id, role=role)

                manifest["labels"][0]["source_ref"] = {
                    "source_id": "main", "coordinate_frame": "image_px", "bbox": [110, 51, 115, 60]}
                failed, _ = await invoke(session, "finalize", task_id=task_id,
                                         config={"extraction": {"manifest": manifest}})
                self.assertEqual(failed["request_status"], "failed")
                self.assertEqual(failed["task_status"], "completed_with_unresolved")
                self.assertIs(failed["config_applied"], False)
                self.assertIn("outside the original image", failed["diagnostics"][0]["message"])
                for role, original in before.items():
                    saved, _ = await invoke(session, "read_artifact", task_id=task_id, role=role)
                    self.assertEqual(saved, original)
                audited, _ = await invoke(session, "read_artifact", task_id=task_id, role="audit",
                                          publication_id=published["publication_id"])
                self.assertEqual(audited["data"]["publication_id"], published["publication_id"])
                self.assertEqual(audited["data"]["status"], published["status"])
                # The rejected call wrote nothing: the durable result still describes the successful publication,
                # while the reply carried the failure through request_status.
                latest, _ = await invoke(session, "read_artifact", task_id=task_id, role="result")
                self.assertEqual(latest["data"]["status"], "completed_with_unresolved")
                self.assertEqual(latest["data"]["publication_id"], published["publication_id"])

    async def test_cad_original_layout_and_managed_task_paths(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            drawing = root / "drawing.dxf"
            doc = ezdxf.new()
            model = doc.modelspace()
            line = model.add_line((0, 0), (30, 10))
            header = model.add_text("A1逆变器接入组串参数", dxfattribs={"insert": (115, 127), "layer": "Grid"})
            for y in (100, 110, 120):
                model.add_line((100, y), (130, y), dxfattribs={"layer": "Grid"})
            for x in (100, 110, 120, 130):
                model.add_line((x, 100), (x, 120), dxfattribs={"layer": "Grid"})
            model.add_text("A1-01", dxfattribs={"insert": (104, 115), "layer": "Grid"})
            model.add_text("MPPT1", dxfattribs={"insert": (114, 115), "layer": "Grid"})
            model.add_text("2块/串", dxfattribs={"insert": (124, 115), "layer": "Grid"})
            doc.saveas(drawing)
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source=drawing.name)
                task_id = found["task_id"]
                view, images = await invoke(session, "view_evidence", task_id=task_id, request={
                    "kind": "cad_view", "layout": "Model", "bbox": [-1, -1, 31, 11], "handles": [line.dxf.handle],
                })
                self.assertEqual(len(images), 1)
                self.assertEqual(view["source_ref"]["bbox"], [-1, -1, 31, 11])
                self.assertEqual(view["entities"][0]["source_ref"]["entity_handles"], [line.dxf.handle])
                entities, _ = await invoke(session, "view_evidence", task_id=task_id, request={
                    "kind": "cad_entities", "layout": "Model", "types": ["TEXT"], "layers": ["Grid"],
                    "text_pattern": "接入组串", "limit": 1,
                })
                self.assertEqual(entities["data"][0]["source_ref"]["entity_handles"], [header.dxf.handle])
                access, _ = await invoke(session, "view_evidence", task_id=task_id, request={
                    "kind": "cad_access", "layout": "Model", "table_layer": "Grid",
                })
                summary, = access["data"]
                self.assertEqual((access["total"], summary["row_count"]), (1, 1))
                self.assertIn("table_id", summary)
                # The summary carries the stable table_id the caller continues with; the dead-end reply that
                # asked for a section this request does not accept is gone.
                table, _ = await invoke(session, "view_evidence", task_id=task_id, request={
                    "kind": "cad_access", "layout": "Model", "table_layer": "Grid",
                    "table_id": summary["table_id"],
                })
                self.assertEqual(table["table_id"], summary["table_id"])
                self.assertEqual(table["next_offset"], None)
                row, = table["rows"]
                self.assertEqual(row["mppt_candidates"][0]["mppt"], "MPPT1")
                self.assertEqual(row["mppt_candidates"][0]["source_ref"]["entity_handles"],
                                 [header.dxf.handle, row["label_handle"], row["mppt_candidates"][0]["handle"]])
                self.assertEqual(table["source_ref"]["entity_handles"][0], header.dxf.handle)
                invalid, _ = await invoke(session, "extract", task_id=task_id,
                                          config={"extraction": {"mode": "cad_polyline", "parameters": {
                                              "outside": {"out_dir": "other"}}}})
                self.assertEqual(invalid["status"], "failed")
                self.assertIn("out_dir", invalid["diagnostics"][0]["message"])
                unknown = await session.call_tool("read_artifact", {"task_id": task_id, "role": "../../original"})
                self.assertTrue(unknown.isError)
                # A refused source is a protocol error that still carries the unified envelope.
                outside = await session.call_tool("discover", {"source": "../unregistered.pdf"})
                self.assertTrue(outside.isError)
                payload = outside.structuredContent
                self.assertEqual(payload["status"], "failed")
                self.assertEqual(payload["diagnostics"][0]["code"], "invalid_config")
                self.assertEqual(payload["diagnostics"][0]["field"], "source")
                self.assertEqual(payload["error"]["code"], "invalid_config")
                self.assertIsNone(payload["task_id"])

    async def test_scope_rejects_missing_cad_handle(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            drawing = root / "drawing.dxf"
            doc = ezdxf.new()
            line = doc.modelspace().add_line((0, 0), (30, 10))
            doc.saveas(drawing)
            ref = {"layout": "Model", "entity_handles": ["FFFFFFFF"]}
            scope = {"regions": [
                {"layout": "Model", "bounds": [-1, -1, 31, 11], "decision": "extract", "reason": "Wiring",
                 "evidence": {"labels": "unchecked", "series_wiring": "present", "string_access": "unchecked"},
                 "source_refs": [ref]},
                {"layout": "Layout1", "decision": "exclude", "reason": "Empty layout"},
            ]}
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source=drawing.name)
                task_id = found["task_id"]
                rejected, _ = await invoke(session, "extract", task_id=task_id, config={"scope": scope})
                self.assertEqual(rejected["status"], "needs_input")
                self.assertEqual(rejected["diagnostics"][0]["code"], "review_scope")
                self.assertIn("no matching evidence entity handles", rejected["diagnostics"][0]["message"])
                self.assertNotIn("preflight_report", rejected["artifacts"])
                ref["entity_handles"] = [line.dxf.handle]
                corrected, _ = await invoke(session, "extract", task_id=task_id, config={"scope": scope})
                self.assertIn("preflight_report", corrected["artifacts"])

    async def test_reference_pdf_table_grid_returns_reusable_row_evidence(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            main = root / "main.pdf"
            reference = root / "table.pdf"
            with pymupdf.open() as doc:
                doc.new_page(width=140, height=100).insert_text((10, 20), "Test title")
                doc.save(main)
            with pymupdf.open() as doc:
                page = doc.new_page(width=140, height=100)
                for x in (20, 60, 100, 130):
                    page.draw_line((x, 20), (x, 60), width=1)
                for y in (20, 40, 60):
                    page.draw_line((20, y), (130, y), width=1)
                page.insert_text((25, 34), "A-01", fontsize=8)
                page.insert_text((65, 34), "MPPT1", fontsize=8)
                page.insert_text((105, 34), "I-01", fontsize=8)
                doc.save(reference)
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source=main.name,
                                        reference_sources={"table": reference.name})
                task_id = found["task_id"]
                geometry, _ = await invoke(session, "view_evidence", task_id=task_id, request={
                    "kind": "pdf_geometry", "source_id": "table", "boxes": [{"page": 1, "bbox": [15, 15, 135, 65]}],
                })
                self.assertEqual(geometry["regions"][0]["page"], 1)
                grid, images = await invoke(session, "view_evidence", task_id=task_id, request={
                    "kind": "pdf_table_grid", "source_id": "table",
                    "blocks": [{"id": "block", "page": 1, "bbox": [15, 15, 135, 65],
                                "x_edges": [20, 60, 100, 130], "y_edges": [20, 40, 60],
                                "columns": {"label_text": 0, "mppt": 1, "inverter_id": 2}}],
                })
                self.assertEqual(len(images), 1)
                rows, _ = await invoke(session, "view_evidence", task_id=task_id, request={
                    "kind": "pdf_table_rows", "source_id": "table", "grid_id": grid["grid_id"],
                    "rows": [{"block": "block", "row": 1, "label_text": "A-01", "mppt": "MPPT1",
                              "inverter_id": "I-01"}],
                })
                access, = rows["access"]
                self.assertEqual(access["source_ref"]["source_id"], "table")
                self.assertEqual(access["field_refs"]["mppt"]["bbox"], [60, 20, 100, 40])
