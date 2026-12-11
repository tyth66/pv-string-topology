"""Exercise guided whole-book review over MCP stdio."""
from copy import deepcopy
from pathlib import Path
from shutil import which
import subprocess
from tempfile import TemporaryDirectory
import unittest

import ezdxf
import pymupdf

from mcp_book_review import area_key, next_review_work
from test_compile_topology import sample
from test_run_topology import cad_proposal_fixture
from test_topology_mcp import connected, invoke
from test_whole_book_mcp import page_ref


def make_book(root, *, mixed=False):
    with pymupdf.open() as doc:
        page = doc.new_page(width=100, height=100)
        page.draw_line((1, 5), (30, 5))
        if mixed:
            for x in (0, 10):
                page.draw_rect((x, 18, x + 10, 22))
        else:
            page.draw_line((1, 20), (20, 20))
        page.insert_text((38, 10), "A-01")
        page.insert_text((38, 24), "B-01")
        if mixed:
            with pymupdf.open() as drawing:
                table = drawing.new_page(width=100, height=100)
                table.insert_text((8, 16), "INV-A INV-B", fontsize=8)
                pixels = table.get_pixmap(matrix=pymupdf.Matrix(3, 3))
                doc.new_page(width=100, height=100).insert_image(table.rect, pixmap=pixels)
            doc.new_page(width=100, height=100).insert_text((8, 16), "Reference sheet")
        else:
            doc.new_page(width=100, height=100).insert_text((8, 16), "INV-A INV-B MPPT1")
        doc.save(root / "book.pdf")


def book_config(found):
    manifest = sample()
    manifest["source"].pop("image_size_px")
    table = page_ref(2, (4, 4, 99, 23))
    zones = [page_ref(1, (0, 0, 80, 12)), page_ref(1, (0, 13, 80, 29))]
    manifest["source"].update(coordinate_frame="drawing_xy", sha256=found["sources"]["main"]["sha256"],
        inverter_groups=[{"group_id": group, "inverter_id": f"INV-{group}", "source_refs": [table]}
                         for group in ("A", "B")])
    for label, route, y in zip(manifest["labels"], manifest["routes"], (5, 20), strict=True):
        label["source_ref"] = page_ref(1, (36, y - 4, 70, y + 6))
        route["source_ref"] = page_ref(1, (0, y - 2, 33, y + 2))
        route["source_polyline_xy"] = [[0, y], [30 if y == 5 else 20, y]]
    pages = [
        {"source_ref": page_ref(1), "reason": "Two wiring areas", "wiring": zones},
        {"source_ref": page_ref(2), "reason": "Access schedule", "access": [table]},
    ]
    return {
        "scope": {"regions": [
            {"pages": [1], "decision": "extract", "reason": "Wiring", "source_refs": zones},
            {"pages": [2], "decision": "reference", "reason": "Schedule", "source_refs": [table]},
        ]},
        "extraction": {"mode": "manual_pdf", "manifest": manifest},
        "review": {"whole_book": {"guided": True, "source_first": False, "pages": pages}},
    }


class GuidedBookMCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_width_conflict_returns_original_axes_and_accepts_a_crossing_correction(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with pymupdf.open() as doc:
                page = doc.new_page(width=100, height=100)
                for x in (22, 48):
                    page.draw_rect((x, 25, x + 18, 35), color=(.4, .4, .4), width=.4)
                for y in (30, 32):
                    page.draw_line((15, y), (75, y), width=.75)
                page.insert_text((25, 25), "Q1-01", fontsize=8)
                doc.save(root / "overlap.pdf")
            preset = {
                "module": {"stroke": [.4, .4, .4], "size_pt": [18, 10], "size_tolerance_pt": .05},
                "cable": {"encoding": "stroked-polylines", "stroke": [[0, 0, 0]], "width_range": [.7, .8],
                          "min_span": 15, "join_tolerance": .05},
                "label": {"style": "native_text", "id_pattern": r"(Q1-\d+)",
                          "match_distance_pt": 16, "match_margin_pt": 1},
            }
            extraction = {"mode": "pdf", "parameters": {"wiring": preset}}
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="overlap.pdf")
                task = {"task_id": found["task_id"]}
                reply, _ = await invoke(session, "advance", **task, config={
                    "scope": {"regions": [{"decision": "extract", "pages": [1], "reason": "Original wiring",
                                           "source_refs": [page_ref(1)], "parameters": "wiring"}]},
                    "extraction": extraction,
                })
                work = reply["review_work"]
                self.assertEqual(work["kind"], "resolve_component_ownership", reply["diagnostics"])
                self.assertEqual(work["items"][0]["shared_components"], 2)
                evidence, _ = await invoke(session, "view_evidence_batch", **task, requests=work["requests"])
                paths = [item for item in evidence["results"] if item["kind"] == "pdf_objects"]
                self.assertEqual(paths[0]["data"]["total"], 2)
                preset["module"]["member_max_center_offset_pt"] = 1
                corrected, _ = await invoke(session, "advance", **task, config={"extraction": extraction})
                self.assertNotEqual(corrected["review_work"]["kind"], "resolve_component_ownership")
                self.assertIsNone(corrected["publication_id"])

    async def test_duplicate_view_and_conflicting_widths_are_executable_preflight_work(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with pymupdf.open() as doc:
                for _ in range(2):
                    page = doc.new_page(width=100, height=100)
                    for i, y in enumerate((30, 65), 1):
                        for x in (22, 48):
                            page.draw_rect((x, y - 5, x + 18, y + 5), color=(.4, .4, .4), width=.4)
                        for offset, width in ((0, 2), (2, .5)):
                            a, b = (15, y + offset - width / 2), (15, y + offset + width / 2)
                            c, d = (75, b[1]), (75, a[1])
                            for pts in ([a, b, c, a], [a, c, d, a]):
                                page.draw_polyline(pts, color=None, fill=(0, 0, 0))
                        page.insert_text((25, y - 5), f"Q1-0{i}", fontsize=8)
                doc.save(root / "conflicts.pdf")
            refs = [page_ref(1), page_ref(2)]
            extraction = {"mode": "pdf", "parameters": {"wiring": {
                "module": {"stroke": [.4, .4, .4], "size_pt": [18, 10], "size_tolerance_pt": .05},
                "cable": {"encoding": "filled-triangles", "fill": [[0, 0, 0]], "width_range": [.4, 2.1],
                          "min_span": 15, "join_tolerance": .05},
                "label": {"style": "native_text", "id_pattern": r"(Q1-\d+)",
                          "match_distance_pt": 16, "match_margin_pt": 1},
            }}}
            scope = {"regions": [{"decision": "extract", "pages": [ref["page"]], "reason": "Wires",
                                  "source_refs": [ref], "parameters": "wiring"} for ref in refs]}
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="conflicts.pdf")
                task = {"task_id": found["task_id"]}
                reply, _ = await invoke(session, "advance", **task, config={"scope": scope, "extraction": extraction})
                work = reply["review_work"]
                self.assertEqual(work["kind"], "review_duplicate_views", reply["diagnostics"])
                self.assertEqual({r["crops"][0]["page"] for r in work["requests"]}, {1, 2})
                self.assertIsNone(reply["publication_id"])
                distinct, _ = await invoke(session, "advance", **task, config={"review": {"whole_book": {
                    "view_checks": [{"source_refs": refs, "reason": "Reviewed separate physical device groups."}],
                }}})
                self.assertEqual(distinct["review_work"]["kind"], "calibrate_width")
                scope["regions"][1].update(decision="reference", reason="Same original wiring shown again.")
                scoped, _ = await invoke(session, "advance", **task, config={"scope": scope, "review": {"whole_book": {
                    "view_checks": [],
                }}})
                work = scoped["review_work"]
                self.assertEqual(work["kind"], "calibrate_width")
                item, = work["items"]
                self.assertEqual(item["shared_components"], 4)
                self.assertEqual(item["parameter_path"], ["extraction", "parameters", "wiring", "cable", "width_range"])
                evidence, _ = await invoke(session, "view_evidence_batch", **task, requests=work["requests"])
                self.assertTrue(evidence["results"])
                trial = item["trials"][0]
                self.assertEqual((trial["shared_components"], trial["unassigned"]), (0, 0))
                extraction["parameters"]["wiring"]["cable"]["width_range"] = trial["width_range_pt"]
                corrected, _ = await invoke(session, "advance", **task, config={"extraction": extraction})
                self.assertNotIn(corrected["review_work"]["kind"], {"calibrate_width", "resolve_component_ownership"})
                self.assertIn("holdouts.samples", corrected["next_action"]["fields"])

    async def test_source_first_can_review_and_accept_cad_proposal(self):
        await self.check_cad_proposal(dwg=False)

    @unittest.skipUnless(which("dwg2dxf") and which("dxf2dwg"), "LibreDWG not installed")
    async def test_source_first_can_review_converted_dwg_proposal(self):
        await self.check_cad_proposal(dwg=True)

    async def check_cad_proposal(self, *, dwg):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            drawing, config, _ = cad_proposal_fixture(root)
            if dwg:
                target = drawing.with_suffix(".dwg")
                subprocess.run(["dxf2dwg", "--as", "r2004", "-o", str(target), str(drawing)],
                               capture_output=True, check=True, timeout=15)
                drawing = target
            roof, table, _ = config["scope"]["regions"]
            config["review"] = {"whole_book": {"pages": [
                {"source_ref": {"layout": "Model"}, "reason": "Read model and table.",
                 "wiring": roof["source_refs"], "access": table["source_refs"]},
                {"source_ref": {"layout": "Layout1"}, "reason": "Blank layout."},
            ]}}
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source=drawing.name)
                task = {"task_id": found["task_id"]}
                if dwg:
                    self.assertEqual(found["sources"]["main"]["format"], "dwg")
                    self.assertEqual(found["sources"]["drawing"]["format"], "dxf")
                    self.assertNotEqual(found["sources"]["main"]["sha256"], found["sources"]["drawing"]["sha256"])
                pending, _ = await invoke(session, "advance", **task, config=config)
                self.assertIn("cable_proposals", pending["artifacts"], pending["diagnostics"])
                listed, _ = await invoke(session, "read_artifact", **task, role="cable_proposals", section=["proposals"])
                proposal, = listed["data"]
                self.assertEqual(set(proposal), {"source_line_handle", "string_id"})
                handle = proposal["source_line_handle"]
                batch, images = await invoke(session, "view_evidence_batch", **task,
                                             requests=[{"kind": "cad_proposal", "handle": handle}])
                self.assertEqual(len(images), 1)
                view = batch["results"][0]["data"]
                self.assertEqual(view["source_ref"]["entity_handles"], [handle])
                self.assertEqual(view["cable"]["handle"], handle)
                self.assertTrue(view["table_text"])
                self.assertEqual(view["proposal"], proposal)
                recorded, = batch["results"][0]["evidence_records"]
                source_id = "drawing" if dwg else "main"
                self.assertEqual(recorded["source_ref"]["source_id"], source_id)
                self.assertEqual(recorded["source_sha256"], found["sources"][source_id]["sha256"])
                self.assertEqual(recorded["relation"]["string_id"], proposal["string_id"])
                self.assertEqual(view["proposal_sha256"], pending["artifacts"]["cable_proposals"]["sha256"])
                with self.assertRaisesRegex(AssertionError, "source-first"):
                    await invoke(session, "read_artifact", **task, role="candidate_manifest")
                patched, _ = await invoke(session, "advance", **task, config={"review": {"cable_acceptance": {
                    "proposal_sha256": view["proposal_sha256"], "handles": [handle],
                }}})
                self.assertNotEqual(patched["status"], "failed", patched["diagnostics"])
                coverage, _ = await invoke(session, "read_artifact", **task, role="coverage", section=["accepted_cables"])
                self.assertEqual(coverage["data"], [handle])

    async def test_source_first_freezes_native_access_sample_and_keeps_followups_separate(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with pymupdf.open() as doc:
                page = doc.new_page(width=140, height=90)
                for x in (32, 60):
                    page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
                page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
                page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
                table = doc.new_page(width=180, height=130)
                for x in (75, 106):
                    table.draw_rect((x, 35, x + .4, 53), color=None, fill=(0, 0, 0))
                for token, x, y in (("直流配置表", 8, 12), ("Q1", 25, 25), ("MPPT编号", 8, 48),
                                    ("组串编号", 8, 68), ("MPPT1", 84, 48), ("01", 84, 68)):
                    table.insert_text((x, y), token, fontname="china-s", fontsize=8)
                doc.save(root / "book.pdf")
            full = page_ref(1, (0, 0, 140, 90))
            table_ref = page_ref(2, (0, 0, 180, 130))
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="book.pdf")
                task = {"task_id": found["task_id"]}
                await invoke(session, "advance", **task, config={
                    "scope": {"regions": [
                        {"pages": [1], "decision": "extract", "reason": "Original wire", "parameters": "view",
                         "source_refs": [full]},
                        {"pages": [2], "decision": "reference", "reason": "Access table", "source_refs": [table_ref]},
                    ]},
                    "review": {"whole_book": {"guided": True, "source_first": True, "pages": [
                        {"source_ref": full, "reason": "Wiring", "wiring": [full]},
                        {"source_ref": table_ref, "reason": "Native table", "access": [table_ref]},
                    ]}},
                    "extraction": {"parameters": {"view": {
                        "module": {"stroke": [.4, .4, .4], "size_pt": [20, 10], "size_tolerance_pt": .05},
                        "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]],
                                  "width_range": [.62, .67], "min_span": 15, "join_tolerance": .05},
                        "label": {"style": "native_text", "id_pattern": r"(Q1-\d+)\((\d+)\)",
                                  "match_distance_pt": 12, "match_margin_pt": 2},
                    }}, "calibration": {"access_tables": [{"page": 2, "title": "直流配置表",
                           "data_x_bounds_pt": [65, 120], "row_tolerance_pt": 1, "column_tolerance_pt": 3,
                           "inverter_id_pattern": "Q[0-9]+"}]}},
                })
                labels, _ = await invoke(session, "read_artifact", **task, role="preflight_report",
                                         section=["regions", 0, "label_readings"],
                                         select_fields=["source_ref", "candidate_route_ref"])
                blocks, _ = await invoke(session, "read_artifact", **task, role="preflight_report",
                                         section=["access_blocks"])
                label, = labels["data"]
                self.assertEqual(set(label), {"source_ref", "candidate_route_ref"})
                block, = blocks["data"]
                row, = block["candidate_rows"]
                sample = {"string_id": "Q1-01", "label_ref": label["source_ref"],
                          "route_ref": label["candidate_route_ref"], "ordered_module_points": [[42, 45], [70, 45]],
                          "inverter_id": "Q1", "mppt": "MPPT1", "access_ref": row["source_ref"]}
                holdouts = {
                    "calibration_string_ids": [], "samples": [sample], "access_blocks": [block["source_ref"]],
                }
                failed, _ = await invoke(session, "advance", **task, config={
                    "holdouts": holdouts, "extraction": {"expected_counts": {"module_count": "2"}},
                })
                self.assertEqual(failed["request_status"], "failed")
                self.assertIn("incorrect type", failed["error"]["message"])
                saved, _ = await invoke(session, "read_artifact", **task, role="task_config")
                self.assertNotIn("holdouts", saved["data"])
                draft, _ = await invoke(session, "advance", **task, config={"holdouts": holdouts})
                self.assertEqual(draft["status"], "needs_review", draft["diagnostics"])
                gates, _ = await invoke(session, "read_artifact", **task, role="coverage", section=["gates"])
                self.assertEqual(gates["data"]["independent_holdout"]["status"], "pass")
                config_before, _ = await invoke(session, "read_artifact", **task, role="task_config")
                candidate = deepcopy(config_before["data"]["extraction"])
                candidate["parameters"]["view"]["label"]["match_distance_pt"] = 13
                candidate["expected_counts"] = {"module_count": "2"}
                failed, _ = await invoke(session, "advance", **task, config={"extraction": candidate})
                self.assertEqual(failed["request_status"], "failed")
                self.assertEqual(failed["task_revision"], draft["task_revision"])
                config_after, _ = await invoke(session, "read_artifact", **task, role="task_config")
                self.assertEqual(config_after["data"], config_before["data"])
                work, _ = await invoke(session, "read_artifact", **task, role="review_work")
                self.assertEqual(work["data"]["work_revision"], draft["review_work"]["work_revision"])
                altered, _ = await invoke(session, "advance", **task, config={"holdouts": {
                    "samples": [{**sample, "access_ref": sample["label_ref"]}],
                }})
                self.assertEqual(altered["diagnostics"][0]["code"], "frozen_holdouts")
                await invoke(session, "advance", **task, config={"holdouts": {
                    "followups": [{**sample, "reason": "Separate original evidence follow-up."}],
                }})
                saved, _ = await invoke(session, "read_artifact", **task, role="task_config",
                                         section=["holdouts", "samples"])
                self.assertEqual(saved["data"], [sample])
                provenance, _ = await invoke(session, "read_artifact", **task, role="coverage",
                                               section=["holdout_provenance"])
                self.assertEqual(provenance["data"]["revised_expectation_ids"], ["Q1-01"])
                await invoke(session, "advance", **task, config={"holdouts": {"followups": []}})
                pages, _ = await invoke(session, "read_artifact", **task, role="whole_book_review",
                                        section=["guided_pages"])
                strings, _ = await invoke(session, "read_artifact", **task, role="whole_book_review",
                                          section=["guided_strings"])
                native, _ = await invoke(session, "view_evidence", **task, request={"kind": "pdf_native_access"})
                summary, = native["data"]
                self.assertIn("table_id", summary)
                table, _ = await invoke(session, "view_evidence", **task, request={
                    "kind": "pdf_native_access", "table_id": summary["table_id"]})
                device, = table["inverters"]
                port, = table["rows"]
                check, = strings["data"]
                final, _ = await invoke(session, "advance", **task, config={"review": {"whole_book": {
                    "page_checks": [
                        {"target": entry["target"], "revision": entry["revision"], "source_ref": ref,
                         "reason": "Reread the full original page.",
                         "wiring": [full] if ref == full else [], "access": [table_ref] if ref == table_ref else [],
                         "continuations": []}
                        for entry, ref in zip(pages["data"], (full, table_ref), strict=True)
                    ],
                    "census": [{"source_ref": full, "string_ids": ["Q1-01"]}],
                    "access_checks": [{"source_ref": table_ref, "reason": "Reread the two table rows."}],
                    "string_checks": [{
                        "string_id": "Q1-01", "revision": check["revision"], "label_ref": sample["label_ref"],
                        "observed_string_id": "Q1-01",
                        "route_ref": sample["route_ref"], "ordered_module_points": [[42, 45], [70, 45]],
                        "inverter_id": "Q1", "inverter_refs": device["source_refs"], "mppt": "MPPT1",
                        "mppt_status": "confirmed", "mppt_refs": [port["mppt_source_ref"]],
                        "reason": "Followed the original wire through the two outlines and read the original table.",
                    }],
                }}})
                self.assertIsNotNone(final["publication_id"], final["diagnostics"])
                audit, _ = await invoke(session, "read_artifact", **task, role="audit",
                                        publication_id=final["publication_id"], brief=True)
                self.assertEqual(audit["data"]["audit"]["gates"]["independent_holdout"]["status"], "pass")

    async def test_path_evidence_pages_by_component(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            make_book(root)
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="book.pdf")
                task = {"task_id": found["task_id"]}
                config = book_config(found)
                manifest = config["extraction"]["manifest"]
                boxes = [page_ref(1, (x, y, x + 10, y + 4)) for y, count in ((3, 3), (18, 2))
                         for x in range(0, count * 10, 10)]
                ids = ["R01C01", "R01C02", "R01C03", "R02C01", "R02C02"]
                manifest["inventory"] = {"type": "explicit", "modules": [
                    {"module_id": mid, "bbox": ref["bbox"], "source_ref": ref}
                    for mid, ref in zip(ids, boxes, strict=True)]}
                for route, members in zip(manifest["routes"], (ids[:3], ids[3:][::-1]), strict=True):
                    route.pop("row_runs")
                    route["ordered_module_ids"] = members
                draft, _ = await invoke(session, "advance", **task, config=config)
                self.assertEqual(draft["status"], "needs_review", draft["diagnostics"])
                # One component per page, and the reply names the request that continues the read.
                first, _ = await invoke(session, "view_evidence", **task, request={
                    "kind": "path", "string_id": "A-01", "limit": 1})
                self.assertEqual((first["total"], len(first["data"]), first["next_offset"]), (3, 1, 1))
                self.assertEqual(first["data"][0]["module_id"], "R01C01")
                rest, _ = await invoke(session, "view_evidence", **task,
                                       request={**first["next_request"], "limit": 2})
                self.assertEqual([item["module_id"] for item in rest["data"]], ["R01C02", "R01C03"])
                self.assertIsNone(rest["next_offset"])

    async def test_source_first_review_hides_draft_order_and_requires_original_module_refs(self):
        await self.check_source_first_book(mixed=False)

    async def test_source_first_mixed_book_keeps_unordered_members_and_inverter(self):
        await self.check_source_first_book(mixed=True)

    async def test_source_first_publishes_members_with_unresolved_inverter(self):
        await self.check_source_first_book(mixed=False, unresolved_inverter=True)

    async def check_source_first_book(self, *, mixed, unresolved_inverter=False):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            make_book(root, mixed=mixed)
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="book.pdf")
                task = {"task_id": found["task_id"]}
                config = book_config(found)
                book = config["review"]["whole_book"]
                book.pop("source_first")
                manifest = config["extraction"]["manifest"]
                if unresolved_inverter:
                    manifest["source"]["inverter_groups"].pop()
                    book["pages"][1]["access"][0].pop("source_id")
                boxes = [page_ref(1, (x, y, x + 10, y + 4)) for y, count in ((3, 3), (18, 2))
                         for x in range(0, count * 10, 10)]
                ids = ["R01C01", "R01C02", "R01C03", "R02C01", "R02C02"]
                manifest["inventory"] = {"type": "explicit", "modules": [
                    {"module_id": mid, "bbox": ref["bbox"], "source_ref": ref}
                    for mid, ref in zip(ids, boxes, strict=True)]}
                for route, members in zip(manifest["routes"], (ids[:3], ids[3:][::-1]), strict=True):
                    route.pop("row_runs")
                    route["ordered_module_ids"] = members
                if mixed:
                    config["scope"]["regions"].append({"pages": [3], "decision": "reference", "reason": "Notes"})
                    book["pages"].append({"source_ref": page_ref(3), "reason": "Read reference sheet"})
                    incomplete = manifest["routes"][1]
                    incomplete.update(status="membership_only", member_ids=incomplete.pop("ordered_module_ids"))
                    for field in ("source_ref", "source_polyline_xy", "direction_basis", "transitions"):
                        incomplete.pop(field, None)
                    evidence, images = await invoke(session, "view_evidence_batch", **task, requests=[
                        {"kind": "pdf_objects", "page": 1, "objects": "paths"},
                        {"kind": "pdf_crops", "crops": [{"page": 2}]},
                    ])
                    self.assertEqual([row["kind"] for row in evidence["results"]], ["pdf_objects", "pdf_crops"])
                    self.assertEqual([row["evidence_records"][0]["source_ref"]["page"] for row in evidence["results"]], [1, 2])
                    self.assertEqual({row["evidence_records"][0]["source_sha256"] for row in evidence["results"]},
                                     {found["sources"]["main"]["sha256"]})
                    self.assertEqual(len(images), 1)
                draft, _ = await invoke(session, "advance", **task, config=config)
                self.assertEqual(draft["status"], "needs_review", draft["diagnostics"])
                page_report, _ = await invoke(session, "read_artifact", **task, role="whole_book_review",
                                              section=["guided_pages"])
                entries, _ = await invoke(session, "read_artifact", **task, role="whole_book_review",
                                          section=["guided_strings"])
                self.assertTrue(all("expected" not in row for row in entries["data"]))
                # The conclusion stays hidden, but the original evidence entry points do not: every row names
                # its label, its route and the access rows to read, and the round plans requests for both.
                self.assertTrue(all(row["label_ref"] and "evidence_refs" in row
                                    and "inverter_refs" in row and "mppt_refs" in row
                                    for row in entries["data"]))
                # The row states which evidence types are missing, without revealing the pending conclusion.
                self.assertTrue(all(row["observation_required"] and not row["missing_prerequisites"]
                                    for row in entries["data"]))
                if unresolved_inverter:
                    report, _ = await invoke(session, "read_artifact", **task, role="whole_book_review")
                    self.assertNotIn("connection_gaps", report["data"])
                # Guided rounds run page checks before string checks; the string-level round plan is covered
                # by test_review_work_splits_unresolved_strings_by_dependency.
                self.assertEqual(draft["review_work"]["kind"], "page_checks")
                with self.assertRaisesRegex(AssertionError, "source-first"):
                    await invoke(session, "read_artifact", **task, role="draft_topology")
                checks = [{"string_id": row["string_id"], "revision": row["revision"], "module_ids": ids[:3]}
                          for row in entries["data"][:1]]
                copied, _ = await invoke(session, "advance", **task, config={"review": {"whole_book": {
                    "string_checks": checks,
                }}})
                self.assertEqual(copied["status"], "failed")
                table = book["pages"][1]["access"][0]
                observations = []
                for index, (row, label, route) in enumerate(zip(entries["data"], manifest["labels"],
                                                                manifest["routes"], strict=True)):
                    observations.append({"string_id": row["string_id"], "revision": row["revision"],
                                         "observed_string_id": f"{'AB'[index]}-01",
                                         "label_ref": label["source_ref"], "route_ref": route.get("source_ref"),
                                         "ordered_module_refs": boxes[:3] if index == 0 else boxes[3:][::-1],
                                         "inverter_id": f"INV-{'AB'[index]}", "inverter_refs": [table],
                                         "mppt": None, "mppt_status": "unresolved", "mppt_refs": [table],
                                         "reason": "Read the original drawing in order."})
                if mixed:
                    member_read = observations[1]
                    member_read["member_refs"] = list(reversed(member_read.pop("ordered_module_refs")))
                    member_read["path_unresolved"] = {"field": "route", "reason": "Two members shown without a wire.",
                                                      "source_refs": [book["pages"][0]["wiring"][1]]}
                if unresolved_inverter:
                    observations[1].update(inverter_id=None, inverter_refs=[],
                                           reason="The schedule does not tie this original string to an inverter.")
                reconciled = {
                    "page_checks": [{"target": item["target"], "revision": item["revision"],
                                     "source_ref": page["source_ref"], "reason": "Read full page.",
                                     **{key: page.get(key, []) for key in ("wiring", "access", "continuations")}}
                                    for item, page in zip(page_report["data"], book["pages"], strict=True)],
                    "census": [{"source_ref": ref, "string_ids": [sid]} for ref, sid in
                               zip(book["pages"][0]["wiring"], ("A-01", "B-01"), strict=True)],
                    "access_checks": [{"source_ref": table, "reason": "Second read of the schedule."}],
                    "mppt_unresolved": [{"string_ids": ["A-01", "B-01"], "reason": "Port not stated.",
                                         "source_refs": [table]}],
                }
                if unresolved_inverter:
                    first_read, _ = await invoke(session, "advance", **task, config={"review": {"whole_book": {
                        "page_checks": reconciled["page_checks"],
                    }}})
                    self.assertIsNotNone(first_read["review_work"], first_read["diagnostics"])
                    self.assertEqual(first_read["review_work"]["kind"], "string_checks", first_read["diagnostics"])
                    self.assertTrue(any(request["source_id"] == "main" and request["crops"][0]["page"] == 2
                                        for request in first_read["review_work"]["requests"]))
                advanced, _ = await invoke(session, "advance", **task, config={"review": {"whole_book": reconciled}})
                self.assertIsNone(advanced["publication_id"])
                self.assertEqual(advanced["review_work"]["kind"], "string_checks")
                self.assertTrue(advanced["review_work"]["items"][0]["observation_required"])
                entries, _ = await invoke(session, "read_artifact", **task, role="whole_book_review",
                                          section=["guided_strings"])
                for obs, row in zip(observations, entries["data"], strict=True):
                    obs["revision"] = row["revision"]
                wrong = deepcopy(observations[0])
                wrong["ordered_module_refs"][1:] = wrong["ordered_module_refs"][1:][::-1]
                rejected, _ = await invoke(session, "advance", **task, config={"review": {"whole_book": {
                    "string_checks": [wrong, observations[1]],
                }}})
                self.assertIsNone(rejected["publication_id"])
                report, _ = await invoke(session, "read_artifact", **task, role="whole_book_review",
                                         section=["guided_strings", 0])
                self.assertEqual(report["data"]["differences"], ["ordered_module_refs"])
                accepted, _ = await invoke(session, "advance", **task, config={"review": {"whole_book": {
                    "string_checks": [observations[0]],
                }}})
                self.assertEqual(accepted["status"], "completed_with_unresolved", accepted["diagnostics"])
                # The published quality level names the strength actually used, not just "guided".
                self.assertEqual(accepted["quality_level"], "source_first")
                if unresolved_inverter:
                    topology, _ = await invoke(session, "read_artifact", **task, role="topology")
                    first, second = topology["data"]["electrical_topology"]["string_connections"]
                    self.assertEqual(first["inverter_id"], "INV-A")
                    self.assertEqual((second["inverter_id"], second["mppt"]), (None, None))
                    self.assertEqual(topology["data"]["strings"][1]["ordered_module_ids"], ids[3:][::-1])
                    gaps = [item for item in topology["data"]["unresolved"] if item["code"] == "inverter_unresolved"]
                    self.assertEqual(len(gaps), 1)
                    self.assertEqual((gaps[0]["string_id"], gaps[0]["impact"]), ("B-01", ["inverter", "mppt"]))
                    self.assertEqual({ref["page"] for ref in gaps[0]["source_refs"]}, {1, 2})
                    audit, _ = await invoke(session, "read_artifact", **task, role="audit",
                                            publication_id=accepted["publication_id"], brief=True)
                    self.assertEqual(audit["data"]["status"], "completed_with_unresolved")
                if mixed:
                    topology, _ = await invoke(session, "read_artifact", **task, role="topology")
                    second = topology["data"]["strings"][1]
                    self.assertEqual(second["member_ids"], ids[3:][::-1])
                    self.assertIsNone(second["ordered_module_ids"])
                    self.assertEqual(second["edges"], [])
                    connection = topology["data"]["electrical_topology"]["string_connections"][1]
                    self.assertEqual(connection["inverter_id"], "INV-B")
                    gap, = [item for item in topology["data"]["unresolved"] if item["code"] == "original_path_unresolved"]
                    self.assertEqual(gap["source_refs"][0]["page"], 1)
                    audit, _ = await invoke(session, "read_artifact", **task, role="audit",
                                            publication_id=accepted["publication_id"], brief=True)
                    self.assertEqual(audit["data"]["status"], "completed_with_unresolved")

    async def test_discovers_every_cad_layout_and_registered_reference_page(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            doc = ezdxf.new()
            doc.modelspace().add_line((0, 0), (20, 0))
            doc.layouts.new("Continuation")
            doc.saveas(root / "book.dxf")
            with pymupdf.open() as pdf:
                pdf.new_page()
                pdf.new_page()
                pdf.save(root / "schedule.pdf")
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="book.dxf",
                                        reference_sources={"schedule": "schedule.pdf"})
                task = {"task_id": found["task_id"]}
                pending, _ = await invoke(session, "advance", **task,
                                           config={"review": {"whole_book": {"guided": True}}})
                self.assertEqual(pending["review_work"]["kind"], "pages")
                pages, _ = await invoke(session, "read_artifact", **task, role="whole_book_review",
                                         section=["guided_pages"], limit=10)
                targets = [item["target"] for item in pages["data"]]
                self.assertCountEqual(targets, [
                    *({"source_id": "main", "layout": label} for label in doc.layout_names()),
                    {"source_id": "schedule", "page": 1}, {"source_id": "schedule", "page": 2},
                ])
                _, images = await invoke(session, "view_evidence_batch", **task,
                                         requests=[item["request"] for item in pages["data"][-2:]])
                self.assertEqual(len(images), 2)

    async def test_second_read_catches_unregistered_area_and_continuation(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            make_book(root)
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="book.pdf")
                task = {"task_id": found["task_id"]}
                config = book_config(found)
                book = config["review"]["whole_book"]
                original_second = book["pages"][0]["wiring"].pop()
                original_scope = deepcopy(config["scope"])
                first_region = config["scope"]["regions"][0]
                first_region.update(bounds_pt=book["pages"][0]["wiring"][0]["bbox"],
                                    source_refs=book["pages"][0]["wiring"])
                config["scope"]["regions"].append({"pages": [1], "decision": "reference", "remainder": True,
                                                  "reason": "Initially treated as non-wiring"})
                result, _ = await invoke(session, "advance", **task, config=config)
                self.assertIsNone(result["publication_id"])
                self.assertEqual(result["review_work"]["kind"], "page_checks")
                pages, _ = await invoke(session, "read_artifact", **task, role="whole_book_review",
                                        section=["guided_pages"], limit=10)
                self.assertEqual(len(pages["data"]), 2)
                first = pages["data"][0]
                checks = [{
                    "target": first["target"], "revision": first["revision"], "source_ref": page_ref(1),
                    "wiring": [*book["pages"][0]["wiring"], original_second],
                    "access": [], "continuations": [original_second],
                    "reason": "Second original view found another wiring area and a continuation.",
                }]
                partial_read = {**checks[0], "source_ref": book["pages"][0]["wiring"][0]}
                rejected, _ = await invoke(session, "advance", **task, config={"review": {"whole_book": {
                    "page_checks": [partial_read],
                }}})
                self.assertEqual(rejected["status"], "failed")
                self.assertTrue(any("full original page" in issue["message"] for issue in rejected["diagnostics"]))
                result, _ = await invoke(session, "advance", **task, config={"review": {"whole_book": {
                    "page_checks": checks,
                }}})
                self.assertIsNone(result["publication_id"])
                report, _ = await invoke(session, "read_artifact", **task, role="whole_book_review",
                                         section=["guided_pages", 0])
                self.assertEqual(report["data"]["status"], "different")
                self.assertEqual(report["data"]["differences"]["wiring"]["second_only"], [original_second])
                self.assertEqual(report["data"]["differences"]["continuations"]["second_only"], [original_second])
                book["pages"][0]["wiring"].append(original_second)
                book["pages"][0]["continuations"] = [original_second]
                await invoke(session, "advance", **task,
                             config={"scope": original_scope, "review": {"whole_book": {"pages": book["pages"]}}})
                report, _ = await invoke(session, "read_artifact", **task, role="whole_book_review",
                                         section=["guided_pages", 0])
                self.assertNotEqual(first["revision"], report["data"]["revision"])
                self.assertEqual(report["data"]["status"], "stale")

    async def test_reuses_unaffected_string_and_matches_full_recheck(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            make_book(root)
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="book.pdf")
                task = {"task_id": found["task_id"]}
                config = book_config(found)
                book = config["review"]["whole_book"]
                await invoke(session, "advance", **task, config=config)
                pages, _ = await invoke(session, "read_artifact", **task, role="whole_book_review",
                                        section=["guided_pages"])
                # The shared fixture keeps a grid inventory, so a path read must explain what is missing
                # instead of leaking an internal KeyError.
                with self.assertRaisesRegex(AssertionError, "no per-module polygon"):
                    await invoke(session, "view_evidence", **task, request={"kind": "path", "string_id": "A-01"})
                recon = {
                    "page_checks": [
                        {"target": item["target"], "revision": item["revision"], "source_ref": row["source_ref"],
                         **{key: row.get(key, []) for key in ("wiring", "access", "continuations")},
                         "reason": "Full original page and remainder checked."}
                        for item, row in zip(pages["data"], book["pages"], strict=True)
                    ],
                    "census": [{"source_ref": ref, "string_ids": [sid]} for ref, sid in
                               zip(book["pages"][0]["wiring"], ("A-01", "B-01"), strict=True)],
                    "access_checks": [{"source_ref": book["pages"][1]["access"][0], "reason": "Original row read."}],
                    "mppt_unresolved": [{"string_ids": ["A-01", "B-01"], "reason": "Port not printed for either string.",
                                         "source_refs": [{key: value for key, value in book["pages"][1]["access"][0].items()
                                                          if key != "source_id"}]}],
                }
                async def advance(values):
                    return (await invoke(session, "advance", **task, config=values))[0]

                async def review(section):
                    return (await invoke(session, "read_artifact", **task, role="whole_book_review",
                                         section=section))[0]["data"]

                reconciled = await advance({"review": {"whole_book": recon}})
                self.assertIn("draft_reused", [item["code"] for item in reconciled["diagnostics"]])
                strings = await review(["guided_strings"])
                checks = [{"string_id": item["string_id"], "revision": item["revision"],
                           **item["expected"], "reason": "Original line, components, device and table rechecked."}
                          for item in strings]
                wrong = deepcopy(checks[0])
                wrong["module_ids"][1:] = reversed(wrong["module_ids"][1:])
                wrong["inverter_id"] = "INV-B"
                wrong["mppt"] = "MPPT1"
                result = await advance({"review": {"whole_book": {"string_checks": [wrong, checks[1]]}}})
                self.assertIsNone(result["publication_id"])
                difference = await review(["guided_strings", 0])
                self.assertEqual(difference["status"], "different")
                self.assertEqual(difference["differences"], ["module_ids", "inverter_id", "mppt"])
                result = await advance({"review": {"whole_book": {"string_checks": [checks[0]]}}})
                self.assertEqual(result["status"], "completed_with_unresolved", result["diagnostics"])
                old_publication = result["publication_id"]

                manifest = config["extraction"]["manifest"]
                manifest["routes"][0]["source_polyline_xy"][0][0] = 1
                result = await advance({"extraction": {"manifest": manifest}})
                self.assertIsNone(result["publication_id"])
                self.assertNotIn("draft_reused", [item["code"] for item in result["diagnostics"]])
                updated = await review(["guided_strings"])
                self.assertEqual([(item["string_id"], item["status"]) for item in updated],
                                 [("A-01", "stale"), ("B-01", "checked")])
                first = {"string_id": "A-01", "revision": updated[0]["revision"], **updated[0]["expected"],
                         "reason": "Rechecked the revised source route."}
                targeted_requests = result["review_work"]["requests"]
                measured = [request for request in targeted_requests if request["crops"][0]["page"] == 1]
                _, targeted_images = await invoke(session, "view_evidence_batch", **task, requests=measured)
                self.assertEqual(len(targeted_images), 1)
                targeted = await advance({"review": {"whole_book": {"string_checks": [first]}}})
                self.assertEqual(targeted["status"], "completed_with_unresolved", targeted["diagnostics"])
                self.assertIn("draft_reused", [item["code"] for item in targeted["diagnostics"]])
                topology, _ = await invoke(session, "read_artifact", **task, role="topology")
                audit, _ = await invoke(session, "read_artifact", **task, role="audit",
                                        publication_id=targeted["publication_id"], brief=True)
                self.assertEqual(audit["data"]["status"], targeted["status"])
                self.assertIn("gates", audit["data"]["audit"])
                self.assertIn("recomputed_status", audit["data"]["audit"])
                self.assertNotEqual(old_publication, targeted["publication_id"])
                delivered = (root / targeted["result_path"]).parent / targeted["artifacts"]["topology"]["path"]
                topology_bytes = delivered.read_bytes()
                delivered.unlink()
                try:
                    current_audit, _ = await invoke(session, "read_artifact", **task, role="audit",
                                                    publication_id=targeted["publication_id"])
                    self.assertEqual(current_audit["data"]["status"], "failed")
                    historical_audit, _ = await invoke(session, "read_artifact", **task, role="audit",
                                                       publication_id=old_publication)
                    self.assertEqual(historical_audit["data"]["status"], "completed_with_unresolved",
                                     historical_audit["data"]["diagnostics"])
                finally:
                    delivered.write_bytes(topology_bytes)
                reset = await advance({"review": {"whole_book": {"string_checks": [], "reset_string_checks": True}}})
                self.assertIsNone(reset["publication_id"])
                reset_strings = await review(["guided_strings"])
                self.assertTrue(all(item["status"] == "pending" for item in reset_strings))
                full_requests = [{"kind": "pdf_crops", "crops": [
                    {"page": item["zone_ref"]["page"], "bbox": item["zone_ref"]["bbox"]} for item in reset_strings]}]
                _, full_images = await invoke(session, "view_evidence_batch", **task, requests=full_requests)
                self.assertEqual(len(full_images), 2)
                full = await advance({"review": {"whole_book": {"string_checks": [first, checks[1]]}}})
                self.assertEqual(full["publication_id"], targeted["publication_id"])
                recomputed, _ = await invoke(session, "read_artifact", **task, role="topology")
                self.assertEqual(recomputed, topology)

                table = book["pages"][1]["access"][0]
                manifest["labels"][0]["electrical_assignment"] = {
                    "status": "confirmed", "mppt": "MPPT1",
                    "claims": [{"mppt": "MPPT1", "source_ref": table, "access_block_ref": table}],
                }
                recon["mppt_unresolved"][0]["string_ids"] = ["B-01"]
                changed = await advance({"extraction": {"manifest": manifest}, "review": {"whole_book": {
                    "mppt_unresolved": recon["mppt_unresolved"],
                }}})
                self.assertIsNone(changed["publication_id"])
                self.assertEqual([(item["string_id"], item["status"]) for item in await review(["guided_strings"])],
                                 [("A-01", "stale"), ("B-01", "stale")])

    async def test_review_work_splits_unresolved_strings_by_dependency(self):
        def string(sid, status, **expected):
            expected.setdefault("route_ref", page_ref(1, (0, 0, 30, 5)))
            expected.setdefault("module_ids", ["M1", "M2"])
            expected.setdefault("inverter_id", "INV-A")
            expected.setdefault("mppt", "MPPT1")
            expected.setdefault("mppt_status", "confirmed")
            expected.setdefault("mppt_refs", [page_ref(2, (4, 4, 9, 9))])
            return {"string_id": sid, "status": status, "revision": f"r-{sid}",
                    "zone_ref": page_ref(1, (0, 0, 80, 12)), "expected": expected}

        result = {"status": "needs_review", "next_action": {"action": "extract", "fields": ["review.whole_book.pages"]}}

        def work(strings, seen=()):
            return next_review_work(result, {"guided_pages": [], "guided_strings": strings}, seen)

        ready = work([string("S1", "pending")])
        self.assertEqual((ready["kind"], ready["remaining"]), ("string_checks", 1))
        self.assertNotIn("needs", ready["items"][0])
        self.assertEqual(work([string("S1", "stale")])["kind"], "string_checks")
        self.assertEqual(work([string("S1", "different")])["kind"], "resolve_difference")
        # A needs_evidence row schedules the prerequisite that actually blocks it, with the fields to submit.
        route = work([string("S1", "needs_evidence", module_ids=[])])
        self.assertEqual(route["kind"], "resolve_route")
        self.assertIn("extraction.manifest", route["items"][0]["fields"])
        self.assertIn("series route", route["items"][0]["needs"][0])
        inverter = work([string("S1", "needs_evidence", inverter_id=None)])
        self.assertEqual(inverter["kind"], "resolve_inverter")
        self.assertEqual(inverter["items"][0]["fields"], ["extraction.manifest", "review.inverter_groups"])
        # A submitted string check leaves a needs_evidence string in needs_evidence, so review_work must keep
        # asking for the missing prerequisite instead of sending the caller back to string_checks.
        attempted = string("S1", "needs_evidence", inverter_id=None)
        attempted["differences"] = ["inverter_id"]
        self.assertEqual(work([attempted])["kind"], "resolve_inverter")
        for status in ("pending", "unresolved"):
            mppt = work([string("S1", "needs_evidence", mppt=None, mppt_status=status)])
            self.assertEqual(mppt["kind"], "resolve_mppt")
            self.assertEqual(mppt["items"][0]["fields"],
                             ["review.whole_book.inferences", "review.whole_book.mppt_unresolved"])
        # A reviewable row keeps the review first: the reconciler records the draft decision or the whole-book
        # inference, so re-reading settles the string while a prerequisite would keep asking for unused evidence.
        mixed = work([string("S1", "pending"), string("S2", "needs_evidence", inverter_id=None)])
        self.assertEqual((mixed["kind"], mixed["remaining"]), ("string_checks", 1))
        self.assertEqual(mixed["items"][0]["string_id"], "S1")
        recorded = work([string("S1", "pending", mppt=None, mppt_status="unresolved")])
        self.assertEqual(recorded["kind"], "string_checks")
        deferred = work([string("S1", "needs_evidence", module_ids=[]),
                         string("S2", "needs_evidence", inverter_id=None)])
        self.assertEqual(deferred["kind"], "resolve_route")

        # source-first rows hide expected but carry the original evidence refs; the round must fetch those
        # access refs too, say which strings each request covers, and admit what it cannot cover yet instead of
        # assuming four images settle twelve strings.
        source_first_rows = []
        for index in range(1, 13):
            row = string(f"S{index:02d}", "pending")
            row.pop("expected")
            row["label_ref"] = page_ref(1, (36, 4, 70, 14))
            row["route_ref"] = page_ref(1, (0, 0, 33, 5))
            row["evidence_refs"] = [page_ref(2, (4, index, 9, index + 1))]
            source_first_rows.append(row)
        # work_id names the logical object; revision binds every input a cached decision would depend on,
        # including the row revisions, the originals and the draft.
        def plan_for(revision_value, draft="d1", source="s1"):
            row = string("S1", "pending")
            row["revision"] = revision_value
            return next_review_work(
                {"status": "needs_review", "next_action": {"fields": []}, "task_revision": 4,
                 "sources": {"main": {"sha256": source}}},
                {"guided_pages": [], "guided_strings": [row], "draft_sha256": draft})

        first, second = plan_for("r1"), plan_for("r2")
        self.assertEqual(first["work_id"], second["work_id"])
        self.assertNotEqual(first["work_revision"], second["work_revision"])
        self.assertNotEqual(first["work_revision"], plan_for("r1", draft="d2")["work_revision"])
        self.assertNotEqual(first["work_revision"], plan_for("r1", source="s2")["work_revision"])
        self.assertEqual([item["revision"] for item in first["items"]], ["r1"])

        # source-first hides expected, so a needs_evidence row declares its missing evidence types itself;
        # without that the scheduler could only guess route and would misroute missing MPPT evidence.
        for missing, expected_kind in (("route", "resolve_route"), ("inverter", "resolve_inverter"),
                                       ("mppt", "resolve_mppt"), ("inverter", "resolve_inverter")):
            bare = string(f"S-{missing}-{expected_kind}", "needs_evidence")
            bare.pop("expected")
            bare["missing_prerequisites"] = [missing]
            self.assertEqual(work([bare])["kind"], expected_kind)
        plan = work(source_first_rows)
        self.assertEqual(plan["kind"], "string_checks")
        self.assertEqual(len(plan["requests"]), 4)
        self.assertEqual(plan["images"], sum(item["image_count"] for item in plan["assignment"]))
        self.assertLessEqual(plan["images"], 4)
        self.assertIn(2, {request["crops"][0]["page"] for request in plan["requests"] if request.get("crops")})
        self.assertEqual([item["request"] for item in plan["assignment"]],
                         list(range(len(plan["requests"]))))
        # Four images cap one call, not one string: every string is listed, the ones this round cannot
        # finish carry evidence_pending, and the next round fetches their remaining evidence.
        self.assertEqual(len(plan["items"]), len(source_first_rows))
        covered = [item["string_id"] for item in plan["items"] if "remaining_evidence" not in item]
        self.assertEqual(covered, ["S01", "S02", "S03"])
        self.assertEqual(plan["evidence_pending"], [f"S{index:02d}" for index in range(4, 13)])
        self.assertIn("more original evidence", plan["note"])
        # One string needing five distinct areas must still be scheduled: four images per call, the rest next
        # round. Before this, such a string was deferred with no work at all and could never be reviewed.
        five = string("S99", "pending")
        five.pop("expected")
        five["evidence_refs"] = [page_ref(2, (4, index, 9, index + 1)) for index in range(4)]
        alone = work([five])
        self.assertEqual(len(alone["requests"]), 4)
        self.assertEqual(alone["items"][0]["status"], "evidence_pending")
        self.assertEqual(alone["items"][0]["remaining_evidence"], 1)
        self.assertEqual(alone["evidence_pending"], ["S99"])
        self.assertNotIn("deferred", alone)
        first_round = [area_key("main", page=ref["page"], bbox=ref["bbox"]) for ref in [five["zone_ref"],
                                                                                     *five["evidence_refs"][:3]]]
        nxt = work([five], seen=first_round)
        self.assertEqual(len(nxt["requests"]), 1)
        self.assertNotIn("evidence_pending", nxt)
        self.assertNotIn("remaining_evidence", nxt["items"][0])
        done = work([five], seen=[*first_round, area_key("main", page=2, bbox=[4, 3, 9, 4])])
        self.assertEqual(done["requests"], [])
        zone = area_key("main", page=1, bbox=[0, 0, 80, 12])
        seen = [zone, *[area_key("main", page=2, bbox=[4, index, 9, index + 1]) for index in range(1, 4)]]
        second = work(source_first_rows, seen=seen)
        self.assertEqual(len(second["requests"]), 4)
        self.assertEqual([item["string_id"] for item in second["items"] if "remaining_evidence" not in item],
                         [f"S{index:02d}" for index in range(1, 8)])
        complete = work(source_first_rows, seen=[zone, *[area_key("main", page=2, bbox=[4, index, 9, index + 1])
                                                    for index in range(1, 13)]])
        self.assertEqual(complete["requests"], [])
        self.assertNotIn("evidence_pending", complete)
        self.assertTrue(all("remaining_evidence" not in item for item in complete["items"]))
        self.assertEqual(sorted({sid for item in plan["assignment"] for sid in item["string_ids"]}),
                         [row["string_id"] for row in plan["items"]])
        # Before the draft records any access claim, the round still points at the registered access areas
        # instead of fetching the wiring zone alone.
        bare = work([string("S1", "pending"), string("S2", "pending")])
        registered = next_review_work(result, {"guided_pages": [], "guided_strings": [
            {**string("S1", "pending"), "expected": {"route_ref": page_ref(1, (0, 0, 30, 5)),
                                                     "module_ids": ["M1"], "inverter_id": "INV-A",
                                                     "mppt": None, "mppt_status": "pending", "mppt_refs": []}},
        ], "access": [page_ref(2, (0, 0, 180, 130))]})
        self.assertEqual(len(bare["requests"]), 2)
        registered_pages = {request["crops"][0]["page"] for request in registered["requests"]}
        self.assertEqual(registered_pages, {1, 2})

    async def test_blocker_keeps_located_failure_and_can_resume_same_task(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            make_book(root)
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="book.pdf")
                task = {"task_id": found["task_id"]}
                config = book_config(found)
                del config["review"]["whole_book"]["pages"][1]
                started, _ = await invoke(session, "advance", **task, config=config)
                self.assertEqual(started["review_work"]["kind"], "pages")
                self.assertEqual(started["review_work"]["items"][0]["target"]["page"], 2)
                blocker = {"reason": "The device association is not identifiable on the original pages.",
                           "source_refs": [page_ref(2)], "string_ids": ["B-01"]}
                stopped, _ = await invoke(session, "advance", **task,
                                          config={"review": {"whole_book": {"blocker": blocker}}})
                self.assertIsNone(stopped["publication_id"])
                self.assertIsNone(stopped["next_action"])
                self.assertEqual(stopped["review_work"]["kind"], "blocked")
                report, _ = await invoke(session, "read_artifact", **task, role="whole_book_review",
                                         section=["guided_blocker"])
                self.assertEqual(report["data"], blocker)
                resumed, _ = await invoke(session, "advance", **task,
                                          config={"review": {"whole_book": {"blocker": None}}})
                self.assertEqual(resumed["review_work"]["kind"], "pages")
                self.assertEqual(resumed["task_id"], task["task_id"])
