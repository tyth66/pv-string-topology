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
    async def test_single_string_can_use_a_holdout_without_using_it_for_calibration(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with pymupdf.open() as doc:
                page = doc.new_page(width=140, height=90)
                for x in (32, 60):
                    page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
                page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
                page.insert_text((34, 41), "A-01(2)", fontsize=8)
                page.insert_text((75, 18), "Group A / INV-A", fontsize=8)
                doc.save(root / "single.pdf")
            full = page_ref(1, (0, 0, 140, 90))
            device = page_ref(1, (73, 8, 139, 20))
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="single.pdf")
                task = {"task_id": found["task_id"]}
                await invoke(session, "advance", **task, config={
                    "scope": {"regions": [{"pages": [1], "decision": "extract", "reason": "One original string",
                                           "parameters": "view", "source_refs": [full]}]},
                    "review": {"whole_book": {"pages": [
                        {"source_ref": full, "reason": "Only wiring page", "wiring": [full]}]},
                        "inverter_groups": [{"group_id": "A", "inverter_id": "INV-A", "source_refs": [device]}]},
                    "extraction": {"parameters": {"view": {
                        "module": {"stroke": [.4, .4, .4], "size_pt": [20, 10], "size_tolerance_pt": .05},
                        "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]],
                                  "width_range": [.62, .67], "min_span": 15, "join_tolerance": .05},
                        "label": {"style": "native_text", "id_pattern": r"(A-\d+)\((\d+)\)",
                                  "match_distance_pt": 12, "match_margin_pt": 2},
                    }}},
                })
                preflight, _ = await invoke(session, "read_artifact", **task, role="preflight_report",
                                            section=["regions", 0, "label_readings"])
                label, = preflight["data"]
                draft, _ = await invoke(session, "advance", **task, config={"holdouts": {
                    "calibration_string_ids": [], "samples": [{
                        "string_id": "A-01", "label_ref": label["source_ref"], "route_ref": label["candidate_route_ref"],
                        "ordered_module_points": [[42, 45], [70, 45]], "inverter_id": "INV-A", "mppt": None,
                    }],
                }})
                self.assertEqual(draft["status"], "needs_review", draft["diagnostics"])
                gates, _ = await invoke(session, "read_artifact", **task, role="coverage", section=["gates"])
                self.assertEqual(gates["data"]["independent_holdout"]["status"], "pass")

    async def test_scanned_wiring_publishes_visible_members_without_series_edges(self):
        await self.check_scanned_wiring(observation_first=False)

    async def test_scanned_preflight_hides_inferred_matches_during_original_observation(self):
        await self.check_scanned_wiring(observation_first=True)

    async def check_scanned_wiring(self, *, observation_first):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with pymupdf.open() as drawing, pymupdf.open() as scan:
                art = drawing.new_page(width=215, height=130)
                art.insert_text((90, 14), "INV-A / ROOF", fontsize=8)
                for number, y in enumerate((35, 70), 1):
                    art.insert_text((12, y + 3), f"K0{number}", fontsize=10)
                    for x in (35, 65):
                        art.draw_rect((x, y - 4, x + 15, y + 4), width=.6)
                    if number == 1:
                        art.draw_polyline([(35, y - 2), (50, y + 1.5), (65, y), (84, y)], width=2)
                    else:
                        art.draw_line((50, y), (65, y), width=.6)
                    art.draw_line((80, y), (152, y), width=.6)
                    art.draw_polyline([(158, y - 9), (152, y - 9), (152, y + 15), (158, y + 15)], width=.6)
                    art.insert_text((161, y + 8), f"MPPT{number}", fontsize=10)
                pixels = art.get_pixmap(matrix=pymupdf.Matrix(4, 4), colorspace=pymupdf.csGRAY)
                page = scan.new_page(width=215, height=130)
                page.insert_image(page.rect, pixmap=pixels)
                scan.new_page(width=215, height=130).insert_text((12, 16), "Drawing notes")
                scan.save(root / "scan.pdf")
            full = page_ref(1, (0, 0, 215, 130))
            notes = page_ref(2, (0, 0, 215, 130))
            zone = page_ref(1, (1, 19, 214, 122))
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="scan.pdf")
                task = {"task_id": found["task_id"]}
                await invoke(session, "advance", **task, config={
                    "scope": {"regions": [{"pages": [1], "decision": "extract", "reason": "Scanned wiring",
                                           "parameters": "scan", "source_refs": [zone]},
                                          {"pages": [2], "decision": "reference", "reason": "General notes",
                                           "source_refs": [notes]}]},
                    "review": {"whole_book": {**({} if observation_first else {"guided": False, "source_first": False}),
                        "pages": [
                        {"source_ref": full, "reason": "Scanned wiring", "wiring": [zone]},
                        {"source_ref": notes, "reason": "General notes"}]},
                        "inverter_groups": [{"group_id": "ROOF", "inverter_id": "INV-A",
                                             "source_refs": [page_ref(1, (85, 3, 170, 18))]}]},
                    "extraction": {"calibration": {"glyph_distance": .04}, "parameters": {"scan": {
                        "label": {"style": "outlined_text", "id_pattern": r"(K[0-9]{2})", "group_id": "ROOF",
                                  "glyph_height_pt": [6, 9], "raster_outline_bounds_pt": [7, 20, 33, 115],
                                  "baseline_tolerance_pt": 1, "character_gap_pt": 2.75,
                                  "match_distance_pt": 9, "match_margin_pt": 1},
                        "raster_wiring": {"component_bounds_pt": [33, 25, 85, 115],
                                          "component_size_pt": [[13, 17], [7, 10]],
                                          "port_bounds_pt": [150, 22, 154, 122], "port_text_offsets_pt": [7, 43],
                                          "port_min_height_pt": 20, "port_arm_min_pt": 4, "port_max_gap_pt": 1.5,
                                          "row_tolerance_pt": 3, "trace_deviation_pt": 1.5, "max_gap_pt": 1,
                                          "ink_threshold": 240, "port_ink_threshold": 210},
                    }}},
                })

                async def preflight(*section):
                    result, _ = await invoke(session, "read_artifact", **task, role="preflight_report",
                                             section=["regions", 0, *section])
                    return result["data"]

                glyphs = {}
                for item, label in zip(await preflight("label_readings"), ("K01", "K02"), strict=True):
                    glyphs.update(zip(item["glyphs"], label, strict=True))
                for item, label in zip(await preflight("raster_wiring", "ports"), ("MPPT1", "MPPT2"), strict=True):
                    reading, = item["readings"]
                    glyphs.update(zip(reading["glyphs"], label, strict=True))
                await invoke(session, "advance", **task, config={"review": {"glyph_map": glyphs}})
                first, second = await preflight("label_readings")
                rows = await preflight("raster_wiring", "rows")
                self.assertEqual([row["status"] for row in rows], ["traced", "traced"])
                ids = [first["candidate_string_id"], second["candidate_string_id"]]
                draft, _ = await invoke(session, "advance", **task, config={"holdouts": {
                    "calibration_string_ids": [ids[0]], "samples": [{
                        "string_id": ids[1], "label_ref": second["source_ref"],
                        "route_ref": second["candidate_route_ref"], "ordered_module_points": [[42, 70], [72, 70]],
                        "inverter_id": "INV-A", "mppt": "MPPT2", "access_ref": rows[1]["mppt_reading"]["source_ref"],
                    }],
                }})
                self.assertEqual(draft["status"], "needs_review", draft["diagnostics"])
                report, _ = await invoke(session, "read_artifact", **task, role="whole_book_review")
                if observation_first:
                    self.assertTrue(all(row["observation_required"] for row in report["data"]["guided_strings"]))
                    decoded = await preflight("raster_wiring", "rows")
                    for earlier, pending in zip(rows, decoded, strict=True):
                        self.assertEqual(pending["source_ref"], earlier["source_ref"])
                        self.assertEqual(pending["label_ref"], earlier["label_ref"])
                        self.assertFalse({"mppt_reading", "port_index", "spans", "observed_module_ids"} & pending.keys())
                    summary, _ = await invoke(session, "read_artifact", **task, role="preflight_report")
                    for pending in summary["data"]["regions"][0]["raster_rows"]:
                        self.assertFalse({"mppt", "observed_module_count"} & pending.keys())
                    self.assertEqual(len(await preflight("raster_wiring", "ports")), 2)
                    return
                reconciliation = {"whole_book": {
                    "census": [{"source_ref": zone, "string_ids": ids}],
                    "verified": {"draft_sha256": report["data"]["draft_sha256"], "string_ids": ids},
                }}
                mismatched, _ = await invoke(session, "advance", **task, config={
                    "extraction": {"expected_counts": {"module_count": 5}}, "review": reconciliation,
                })
                self.assertEqual(mismatched["status"], "needs_input", mismatched["diagnostics"])
                self.assertIsNone(mismatched["publication_id"])
                final, _ = await invoke(session, "advance", **task, config={
                    "extraction": {"expected_counts": {"module_count": 4}},
                })
                self.assertEqual(final["status"], "completed_with_unresolved", final["diagnostics"])
                strings, _ = await invoke(session, "read_artifact", **task, role="topology", section=["strings"])
                self.assertEqual([(row["status"], len(row["member_ids"]), row["edges"]) for row in strings["data"]],
                                 [("partial", 2, []), ("partial", 2, [])])
                audited, _ = await invoke(session, "read_artifact", **task, role="audit",
                                          publication_id=final["publication_id"])
                self.assertEqual(audited["data"]["status"], final["status"])
                self.assertEqual(audited["data"]["audit"]["whole_book"]["scanned_partial_strings"], ids)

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
                self.assertEqual(missed["status"], "needs_review", missed["diagnostics"])
                self.assertIn("whole_book_pages_pending", {item["code"] for item in missed["diagnostics"]})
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
                self.assertEqual(outside["status"], "needs_review", outside["diagnostics"])
                refused, _ = await invoke(session, "finalize", task_id=task_id)
                self.assertIsNone(refused["publication_id"])
                self.assertIn("whole_book_scope", {item["code"] for item in refused["diagnostics"]})
                self.assertIn("outside the extraction scope", refused["diagnostics"][0]["message"])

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
                    "review": {"whole_book": {"guided": False, "source_first": False, "pages": pages}},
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
                manifest["routes"][1] = reversed_route
                defective, _ = await invoke(session, "finalize", task_id=task_id, config={
                    "extraction": {"manifest": manifest},
                    "review": {"whole_book": reconciled},
                })
                self.assertIsNone(defective["publication_id"])
                self.assertTrue(any("B-01: component order differs" in item["message"]
                                    for item in defective["diagnostics"]))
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

                manifest["source"]["inverter_groups"] = inverter_groups[:1]
                await invoke(session, "extract", task_id=task_id, config={"extraction": {"manifest": manifest}})
                partial_review, _ = await invoke(session, "read_artifact", task_id=task_id, role="whole_book_review")
                reconciled["verified"]["draft_sha256"] = partial_review["data"]["draft_sha256"]
                partial, _ = await invoke(session, "finalize", task_id=task_id, config={
                    "extraction": {"manifest": manifest}, "review": {"whole_book": reconciled},
                })
                self.assertEqual(partial["status"], "completed_with_unresolved", partial["diagnostics"])
                self.assertTrue(partial["publication_id"])
                connections, _ = await invoke(session, "read_artifact", task_id=task_id, role="topology",
                                              section=["electrical_topology", "string_connections"])
                first, second = connections["data"]
                self.assertEqual(first["inverter_id"], "INV-A")
                self.assertIsNone(second["inverter_id"])
                gaps, _ = await invoke(session, "read_artifact", task_id=task_id, role="topology",
                                       section=["unresolved"])
                self.assertTrue(any(gap["code"] == "inverter_unresolved" and gap["string_id"] == "B-01"
                                    and gap["source_refs"] for gap in gaps["data"]))
                audited_partial, _ = await invoke(session, "read_artifact", task_id=task_id, role="audit",
                                                  publication_id=partial["publication_id"])
                self.assertEqual(audited_partial["data"]["status"], "completed_with_unresolved",
                                 audited_partial["data"])
                manifest["source"]["inverter_groups"] = inverter_groups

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
                    # Publish through the batch census instead of the guided per-string second read.
                    "review": {"whole_book": {"guided": False, "source_first": False}},
                })
                self.assertEqual(missing["status"], "needs_review", missing["diagnostics"])
                self.assertEqual(missing["diagnostics"][-1]["code"], "whole_book_pages_pending")
                # Registering the page runs against the ready draft, not the publication path.
                draft, _ = await invoke(session, "extract", **task, config={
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
                audited, _ = await invoke(session, "read_artifact", **task, role="audit",
                                          publication_id=final["publication_id"])
                self.assertEqual(audited["data"]["audit"]["paths"]["unavailable"], ids)
                self.assertEqual(audited["data"]["audit"]["paths"]["checked_strings"], 0)
                repeated, _ = await invoke(session, "advance", **task)
                self.assertEqual(repeated["publication_id"], final["publication_id"])
                manifest["routes"][0]["source_polyline_xy"] = [[0, 0], [30, 0]]
                boundary_only, _ = await invoke(session, "advance", **task, config={
                    "extraction": {"manifest": manifest},
                })
                self.assertEqual(boundary_only["status"], "needs_input")
                self.assertTrue(any("no interior crossing" in item["message"]
                                    for item in boundary_only["diagnostics"]))
                manifest["routes"][0]["source_polyline_xy"] = [[4, 5]]
                invalid_path, _ = await invoke(session, "advance", **task, config={
                    "extraction": {"manifest": manifest},
                })
                self.assertEqual(invalid_path["status"], "needs_input")
                self.assertTrue(any("needs at least two distinct points" in item["message"]
                                    for item in invalid_path["diagnostics"]))

    async def test_failed_batch_does_not_mark_earlier_requests_as_fetched(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            Image.new("RGB", (100, 100), "white").save(root / "drawing.png")
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="drawing.png")
                task_id = found["task_id"]
                failed = await session.call_tool("view_evidence_batch", {
                    "task_id": task_id,
                    "requests": [{"kind": "bitmap"}, {"kind": "pdf_crops", "crops": [{"page": 1}]}],
                })
                self.assertTrue(failed.isError)
                ledger = root / "runs/mcp" / task_id / "result/work/evidence-seen.json"
                self.assertFalse(ledger.exists(), ledger.read_text() if ledger.exists() else "")


    async def test_electrical_and_count_conflicts_remain_unresolved_after_publication(self):
        for terminal_conflict in (True, False):
            with self.subTest(terminal_conflict=terminal_conflict), TemporaryDirectory() as temp:
                root = Path(temp)
                Image.new("RGB", (100, 100), "white").save(root / "book.png")

                def ref(bbox):
                    return {"coordinate_frame": "image_px", "bbox": bbox}

                wiring = ref([0, 0, 85, 35])
                table = ref([0, 40, 90, 90])
                ids = ["A-01", "B-01"]
                manifest = sample()
                manifest["source"]["inverter_groups"] = [
                    {"group_id": group, "inverter_id": "INV", "source_refs": [table]} for group in ("A", "B")]
                for index, (label, route) in enumerate(zip(manifest["labels"], manifest["routes"], strict=True)):
                    y = index * 15
                    label["source_ref"] = ref([31, y + 1, 50, y + 9])
                    route["source_ref"] = ref([1, y + 1, 30, y + 8])
                    route["source_polyline_xy"] = [[0, 5], [30, 5]] if index == 0 else [[20, 20], [0, 20]]
                    terminal = "PV01" if terminal_conflict else f"PV0{index + 1}"
                    label["electrical_assignment"] = {
                        "status": "confirmed", "mppt": "MPPT1", "terminal": terminal,
                        "claims": [{"mppt": "MPPT1", "terminal": terminal, "source_ref": table}],
                    }
                if not terminal_conflict:
                    label = manifest["labels"][0]
                    label["expected_count"] = None
                    label["count_claims"] = [{"count": 4, "source_ref": label["source_ref"]}]

                async with connected(root) as session:
                    found, _ = await invoke(session, "discover", source="book.png")
                    task = {"task_id": found["task_id"]}
                    manifest["source"]["sha256"] = found["sources"]["main"]["sha256"]
                    draft, _ = await invoke(session, "advance", **task, config={
                        "extraction": {"mode": "manual_image", "manifest": manifest},
                        "review": {"whole_book": {"guided": False, "source_first": False, "pages": [{
                            "source_ref": ref([0, 0, 100, 100]), "reason": "Wiring and access table",
                            "wiring": [wiring], "access": [table],
                        }]}},
                    })
                    self.assertEqual(draft["status"], "needs_review", draft["diagnostics"])
                    review, _ = await invoke(session, "read_artifact", **task, role="whole_book_review")
                    final, _ = await invoke(session, "advance", **task, config={"review": {"whole_book": {
                        "census": [{"source_ref": wiring, "string_ids": ids}],
                        "access_checks": [{"source_ref": table, "reason": "Checked both source rows"}],
                        "verified": {"draft_sha256": review["data"]["draft_sha256"], "string_ids": ids},
                    }}})
                    self.assertEqual(final["status"], "completed_with_unresolved", final["diagnostics"])
                    audited, _ = await invoke(session, "read_artifact", **task, role="audit",
                                              publication_id=final["publication_id"])
                    self.assertEqual(audited["data"]["status"], final["status"])
                    report, _ = await invoke(session, "read_artifact", **task, role="report")
                    self.assertEqual(report["data"]["coverage"]["delivery_status"], "review_required")
                    if terminal_conflict:
                        self.assertEqual(report["data"]["coverage"]["gates"]["electrical"]["status"], "fail")
                    else:
                        conflict, = report["data"]["audit"]["whole_book"]["count_conflicts"]
                        self.assertEqual(conflict["string_id"], "A-01")
                        self.assertEqual(conflict["traced_count"], 3)
                        self.assertEqual(conflict["claims"][0]["declared_module_count"], 4)
