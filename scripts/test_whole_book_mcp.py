"""Exercise the autonomous publication gates through MCP stdio."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import ezdxf
import pymupdf
from PIL import Image

from test_compile_topology import sample
from test_topology_mcp import connected, invoke


def page_ref(page, bbox=(0, 0, 100, 100)):
    return {"source_id": "main", "page": page, "bbox": list(bbox), "coordinate_frame": "pdf_display_pt"}


class WholeBookMCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_cad_preflight_exposes_original_components_before_route_acceptance(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            doc = ezdxf.new()
            model = doc.modelspace()
            modules = [model.add_lwpolyline([(x, 0), (x + 4, 0), (x + 4, 5), (x, 5)], close=True,
                                             dxfattribs={"layer": "modules"}) for x in (0, 6)]
            cable = model.add_lwpolyline([(-1, 2), (11, 2)], dxfattribs={"layer": "wires"})
            model.add_text("A1-01(2)", dxfattribs={"insert": (3, 4), "height": 0.6, "layer": "labels"})
            doc.saveas(root / "book.dxf")
            ref = {"source_id": "main", "layout": "Model",
                   "entity_handles": [*(entity.dxf.handle for entity in modules), cable.dxf.handle]}
            scope = {"regions": [
                {"layout": "Model", "bounds": [-2, -1, 12, 6], "decision": "extract", "reason": "Wired layout",
                 "source_refs": [ref], "parameters": "cad"},
                *({"layout": name, "decision": "exclude", "reason": "Empty layout"}
                  for name in doc.layout_names() if name != "Model"),
            ]}
            pages = [
                {"source_ref": ref, "reason": "Wired layout", "wiring": [ref]},
                *({"source_ref": {"source_id": "main", "layout": name}, "reason": "Empty layout"}
                  for name in doc.layout_names() if name != "Model"),
            ]
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="book.dxf")
                task = {"task_id": found["task_id"]}
                pending, _ = await invoke(session, "advance", **task, config={
                    "scope": scope, "review": {"whole_book": {"pages": pages}},
                    "extraction": {"mode": "cad_polyline", "parameters": {
                        "cad": {"module_layer": "modules", "wire_layer": "wires", "label_layer": ["labels"],
                                "label_distance": 6, "label_margin": 1}}},
                })
                self.assertEqual(pending["status"], "needs_input", pending["diagnostics"])
                self.assertIn("holdouts.samples", pending["next_action"]["fields"])
                seen, _ = await invoke(session, "read_artifact", **task, role="preflight_report",
                                       section=["cad_components"])
                self.assertEqual({row["source_ref"]["entity_handles"][0] for row in seen["data"]},
                                 {entity.dxf.handle for entity in modules})
                routes, _ = await invoke(session, "read_artifact", **task, role="preflight_report",
                                         section=["cad_routes"])
                self.assertEqual(routes["data"][0]["source_ref"]["entity_handles"], [cable.dxf.handle])
                self.assertNotIn("ordered_module_ids", routes["data"][0])

    async def test_full_inventory_and_wiring_outside_selected_scope(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with pymupdf.open() as doc:
                for _ in range(2):
                    doc.new_page(width=100, height=100)
                doc[0].draw_line((1, 5), (30, 5))
                doc[1].draw_line((5, 60), (45, 60))
                doc.save(root / "book.pdf")
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="book.pdf")
                task_id = found["task_id"]
                pages = [{"source_ref": page_ref(1), "reason": "First wiring page", "wiring": [page_ref(1)]}]
                scope = {"regions": [
                    {"pages": [1], "decision": "extract", "reason": "First wiring page", "source_refs": [page_ref(1)]},
                    {"pages": [2], "decision": "exclude", "reason": "Initially treated as unrelated"},
                ]}
                manifest = sample()
                manifest["source"].pop("image_size_px")
                manifest["source"].update(coordinate_frame="drawing_xy", sha256=found["sources"]["main"]["sha256"])
                missed, _ = await invoke(session, "extract", task_id=task_id, config={
                    "scope": scope, "extraction": {"mode": "manual_pdf", "manifest": manifest},
                    "review": {"whole_book": {"pages": pages}},
                })
                self.assertEqual(missed["status"], "needs_input")
                self.assertIn("whole_book_scope", {item["code"] for item in missed["diagnostics"]})
                report, _ = await invoke(session, "read_artifact", task_id=task_id, role="whole_book_review")
                self.assertEqual(report["data"]["missing_pages"], [{"source_id": "main", "page": 2}])

                wire = page_ref(2, (4, 57, 47, 63))
                pages.append({"source_ref": page_ref(2), "reason": "Wiring continuation", "wiring": [wire]})
                scope["regions"][1:] = [
                    {"pages": [2], "decision": "extract", "reason": "Candidate", "bounds_pt": [0, 0, 50, 50],
                     "source_refs": [page_ref(2, (0, 0, 50, 50))]},
                    {"pages": [2], "decision": "exclude", "reason": "Remaining area", "remainder": True},
                ]
                outside, _ = await invoke(session, "extract", task_id=task_id, config={
                    "scope": scope, "review": {"whole_book": {"pages": pages}},
                })
                self.assertEqual(outside["status"], "needs_input")
                self.assertIn("outside the extraction scope", outside["diagnostics"][0]["message"])
                refused, _ = await invoke(session, "finalize", task_id=task_id)
                self.assertIsNone(refused["publication_id"])

    async def test_reconciles_census_and_publishes_only_replayable_inference(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with pymupdf.open() as doc:
                page = doc.new_page(width=100, height=100)
                for y, label in [(5, "A-01"), (20, "B-01")]:
                    page.draw_line((1, y), (31, y))
                    page.insert_text((40, y + 5), label)
                doc.new_page(width=100, height=100).insert_text((8, 16), "Access  INV-A  INV-B  MPPT1  MPPT2")
                doc.save(root / "book.pdf")
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="book.pdf")
                task_id = found["task_id"]
                wiring = page_ref(1, (0, 0, 80, 35))
                table = page_ref(2, (2, 2, 99, 21))
                pages = [
                    {"source_ref": page_ref(1), "reason": "Two wired strings", "wiring": [wiring]},
                    {"source_ref": page_ref(2), "reason": "Access schedule", "access": [table]},
                ]
                scope = {"regions": [
                    {"pages": [1], "decision": "extract", "reason": "Wiring", "source_refs": [wiring]},
                    {"pages": [2], "decision": "reference", "reason": "Access schedule", "source_refs": [table]},
                ]}
                manifest = sample()
                manifest["source"].pop("image_size_px")
                manifest["source"].update(coordinate_frame="drawing_xy", sha256=found["sources"]["main"]["sha256"],
                    inverter_groups=[{"group_id": group, "inverter_id": f"INV-{group}", "source_refs": [table]}
                                     for group in ("A", "B")])
                for label, route, y in zip(manifest["labels"], manifest["routes"], (5, 20), strict=True):
                    label["source_ref"] = page_ref(1, (38, max(0, y - 5), 73, y + 7))
                    route["source_ref"] = page_ref(1, (1, y - 1, 32, y + 1))
                draft, _ = await invoke(session, "extract", task_id=task_id, config={
                    "scope": scope, "extraction": {"mode": "manual_pdf", "manifest": manifest},
                    "review": {"whole_book": {"pages": pages}},
                })
                self.assertEqual(draft["status"], "needs_review", draft["diagnostics"])
                review, _ = await invoke(session, "read_artifact", task_id=task_id, role="whole_book_review")
                fingerprint = review["data"]["draft_sha256"]
                wiring_without_default_frame = {key: value for key, value in wiring.items() if key != "coordinate_frame"}
                table_with_float_coordinates = {**table, "bbox": [float(point) for point in table["bbox"]]}
                reconciled = {
                    "census": [{"source_ref": wiring_without_default_frame, "string_ids": ["A-01", "B-01", "C-01"]}],
                    "access_checks": [{"source_ref": table_with_float_coordinates, "reason": "Checked all access rows"}],
                    "verified": {"draft_sha256": fingerprint, "string_ids": ["A-01", "B-01"]},
                    "mppt_unresolved": [{"string_ids": ["B-01"], "reason": "Port not shown", "source_refs": [table]}],
                    "inferences": [{"string_id": "A-01",
                                    "candidates": {"MPPT1": table, "MPPT2": table},
                                    "constraints": [{"allowed": ["MPPT2"], "source_refs": [table],
                                                     "reason": "The first input is reserved in the schedule"}]}],
                }
                missed, _ = await invoke(session, "finalize", task_id=task_id,
                                         config={"review": {"whole_book": reconciled}})
                self.assertIsNone(missed["publication_id"])
                self.assertTrue(any("C-01" in reason["message"] for reason in missed["diagnostics"]))
                reconciled["census"][0]["string_ids"].remove("C-01")
                reconciled["verified"]["string_ids"].remove("B-01")
                unverified, _ = await invoke(session, "finalize", task_id=task_id,
                                             config={"review": {"whole_book": reconciled}})
                self.assertIsNone(unverified["publication_id"])
                self.assertTrue(any("B-01" in reason["message"] for reason in unverified["diagnostics"]))
                reconciled["verified"]["string_ids"].append("B-01")

                reconciled["verified"]["draft_sha256"] = "0" * 64
                stale, _ = await invoke(session, "finalize", task_id=task_id,
                                        config={"review": {"whole_book": reconciled}})
                self.assertIsNone(stale["publication_id"])
                self.assertTrue(any("Verify physical strings" in reason["message"] for reason in stale["diagnostics"]))
                reconciled["verified"]["draft_sha256"] = fingerprint

                inverter_groups = manifest["source"]["inverter_groups"]
                second_route = manifest["routes"][1]
                reversed_route = {**second_route, "direction_basis": "source_direction",
                                  "direction_evidence": "The drawing arrow runs from left to right",
                                  "source_polyline_xy": [[0, 20], [20, 20]]}
                manifest["source"]["inverter_groups"] = inverter_groups[:1]
                manifest["routes"][1] = reversed_route
                defective, _ = await invoke(session, "finalize", task_id=task_id, config={
                    "extraction": {"manifest": manifest},
                })
                self.assertIsNone(defective["publication_id"])
                messages = [item["message"] for item in defective["diagnostics"]]
                self.assertTrue(any("B-01: inverter attribution" in message for message in messages))
                self.assertTrue(any("B-01: component order differs" in message for message in messages))
                manifest["source"]["inverter_groups"] = inverter_groups
                manifest["routes"][1] = second_route

                constraint = reconciled["inferences"][0]["constraints"][0]
                constraint["allowed"].append("MPPT1")
                ambiguous, _ = await invoke(session, "finalize", task_id=task_id,
                                            config={"review": {"whole_book": reconciled},
                                                    "extraction": {"manifest": manifest}})
                self.assertEqual(ambiguous["status"], "completed_with_unresolved", ambiguous["diagnostics"])
                unresolved, _ = await invoke(session, "read_artifact", task_id=task_id, role="topology",
                                              section=["electrical_topology", "string_connections", 0])
                self.assertIsNone(unresolved["data"]["mppt"])
                self.assertEqual(unresolved["data"]["mppt_review"]["remaining"], ["MPPT1", "MPPT2"])
                constraint["allowed"].remove("MPPT1")

                published, _ = await invoke(session, "finalize", task_id=task_id,
                                            config={"review": {"whole_book": reconciled}})
                self.assertEqual(published["status"], "completed_with_unresolved")
                graph, _ = await invoke(session, "read_artifact", task_id=task_id, role="topology",
                                        section=["electrical_topology", "string_connections"])
                first, second = graph["data"]
                self.assertEqual((first["mppt"], first["status"]), ("MPPT2", "inferred"))
                self.assertEqual(first["inference"]["excluded"][0]["mppt"], "MPPT1")
                self.assertIsNone(second["mppt"])
                audited, _ = await invoke(session, "read_artifact", task_id=task_id, role="audit",
                                          publication_id=published["publication_id"])
                self.assertEqual(audited["data"]["status"], "completed_with_unresolved")

    async def test_batch_and_advance_run_until_a_source_decision_or_publication(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            Image.new("RGB", (100, 100), "white").save(root / "book.png")
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="book.png")
                task = {"task_id": found["task_id"]}
                batch, images = await invoke(session, "view_evidence_batch", **task, requests=[
                    {"kind": "bitmap"}, {"kind": "bitmap", "bbox": [31, 1, 60, 26]},
                ])
                self.assertEqual(len(images), 2)
                self.assertEqual([item["image_offset"] for item in batch["results"]], [0, 1])
                ref, device = (item["data"]["source_ref"] for item in batch["results"])
                manifest = sample()
                manifest["source"]["sha256"] = found["sources"]["main"]["sha256"]
                manifest["source"]["inverter_groups"] = [
                    {"group_id": group, "inverter_id": "INV", "source_refs": [device]} for group in ("A", "B")]
                for index, (label, route) in enumerate(zip(manifest["labels"], manifest["routes"], strict=True)):
                    y = index * 15
                    label["source_ref"] = {**ref, "bbox": [31, y + 1, 50, y + 9]}
                    route["source_ref"] = {**ref, "bbox": [1, y + 1, 30, y + 8]}
                missing, _ = await invoke(session, "advance", **task, config={
                    "extraction": {"mode": "manual_image", "manifest": manifest},
                })
                self.assertEqual(missing["status"], "needs_input")
                self.assertEqual(missing["diagnostics"][0]["code"], "whole_book_scope")
                draft, _ = await invoke(session, "advance", **task, config={
                    "review": {"whole_book": {"pages": [
                        {"source_ref": ref, "reason": "Single image", "wiring": [ref]},
                    ]}},
                })
                self.assertEqual(draft["status"], "needs_review", draft["diagnostics"])
                report, _ = await invoke(session, "read_artifact", **task, role="whole_book_review")
                ids = ["A-01", "B-01"]
                final, _ = await invoke(session, "advance", **task, config={
                    "review": {"whole_book": {
                        "census": [{"source_ref": ref, "string_ids": ids}],
                        "verified": {"draft_sha256": report["data"]["draft_sha256"], "string_ids": ids},
                        "mppt_unresolved": [{"string_ids": ids, "reason": "No ports printed", "source_refs": [ref]}],
                    }},
                })
                self.assertEqual(final["status"], "completed_with_unresolved", final["diagnostics"])
                repeated, _ = await invoke(session, "advance", **task)
                self.assertEqual(repeated["publication_id"], final["publication_id"])
