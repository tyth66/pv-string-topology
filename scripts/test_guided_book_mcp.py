"""Exercise guided whole-book review over MCP stdio."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import ezdxf
import pymupdf

from test_compile_topology import sample
from test_topology_mcp import connected, invoke
from test_whole_book_mcp import page_ref


def make_book(root):
    with pymupdf.open() as doc:
        page = doc.new_page(width=100, height=100)
        page.draw_line((1, 5), (30, 5))
        page.draw_line((1, 20), (20, 20))
        page.insert_text((38, 10), "A-01")
        page.insert_text((38, 24), "B-01")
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
        "review": {"whole_book": {"guided": True, "pages": pages}},
    }


class GuidedBookMCPTests(unittest.IsolatedAsyncioTestCase):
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
                draft, _ = await invoke(session, "advance", **task, config={"holdouts": {
                    "calibration_string_ids": [], "samples": [sample], "access_blocks": [block["source_ref"]],
                }})
                self.assertEqual(draft["status"], "needs_review", draft["diagnostics"])
                gates, _ = await invoke(session, "read_artifact", **task, role="coverage", section=["gates"])
                self.assertEqual(gates["data"]["independent_holdout"]["status"], "pass")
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
                table, = native["tables"]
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

    async def test_source_first_review_hides_draft_order_and_requires_original_module_refs(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            make_book(root)
            async with connected(root) as session:
                found, _ = await invoke(session, "discover", source="book.pdf")
                task = {"task_id": found["task_id"]}
                config = book_config(found)
                book = config["review"]["whole_book"]
                book["source_first"] = True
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
                page_report, _ = await invoke(session, "read_artifact", **task, role="whole_book_review",
                                              section=["guided_pages"])
                entries, _ = await invoke(session, "read_artifact", **task, role="whole_book_review",
                                          section=["guided_strings"])
                self.assertTrue(all("expected" not in row for row in entries["data"]))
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
                                         "label_ref": label["source_ref"], "route_ref": route["source_ref"],
                                         "ordered_module_refs": boxes[:3] if index == 0 else boxes[3:][::-1],
                                         "inverter_id": f"INV-{'AB'[index]}", "inverter_refs": [table],
                                         "mppt": None, "mppt_status": "unresolved", "mppt_refs": [table],
                                         "reason": "Read the original drawing in order."})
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
                advanced, _ = await invoke(session, "advance", **task, config={"review": {"whole_book": reconciled}})
                self.assertIsNone(advanced["publication_id"])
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
