import json
from pathlib import Path
import sys
import tempfile
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from pv_topology.interfaces.mcp_server import ISSUES_PAGE_BUDGET, STRINGS_PAGE_BUDGET

SERVER_MODULE = "pv_topology.interfaces.mcp_server"
TASK_ID = "0" * 31 + "1"


def issues_document():
    references = [
        {"source_id": "main", "unit_id": f"L{index}", "region_id": "roof_layouts",
         "layout": "Model", "coordinate_frame": "drawing_xy",
         "entity_handles": [f"{index:X}"], "bbox": [index, index, index + 1, index + 1]}
        for index in range(4000)]
    return {
        "issues": [
            {"type": "missing_terminal", "issue_id": "book-0001", "region_id": "P1-R1",
             "description": "terminal missing", "source_ref": references[0]},
            {"type": "unassigned_module", "issue_id": "roof_layouts-17dd8e1bc21f4077",
             "region_id": "roof_layouts", "question": "assign modules",
             "can_defer": True, "status": "open", "source_ref": references[0],
             "module_ids": list(range(4000)), "source_refs": references},
            {"type": "unresolved", "issue_id": "book-0002", "region_id": "P1-R1",
             "description": "label unread", "source_ref": references[1]},
        ],
        "open": 3,
        "unresolved": 1,
    }


def merge_records(records):
    plain, heads, slices = {}, {}, {}
    for record in records:
        part = record.get("part")
        if part is None:
            plain[record["issue_id"]] = record
            continue
        if part["field"] is None:
            heads[record["issue_id"]] = {key: value for key, value in record.items() if key != "part"}
        else:
            by_field = slices.setdefault(record["issue_id"], {}).setdefault(part["field"], {})
            by_field[part["index"]] = record[part["field"]]
    merged, done = [], set()
    for record in records:
        issue_id = record["issue_id"]
        if issue_id in done:
            continue
        done.add(issue_id)
        if issue_id in plain:
            merged.append(plain[issue_id])
            continue
        issue = dict(heads[issue_id])
        for field, parts in slices.get(issue_id, {}).items():
            values = []
            for index in range(len(parts)):
                values.extend(parts[index])
            issue[field] = values
        merged.append(issue)
    return merged


def topology_document():
    strings = [
        {"string_id": f"S-{index}", "region_id": "P1-R1", "route_id": f"P1-R1-{index}",
         "label_text": f"N218 ZC{index:02d}", "module_count": 2, "declared_module_count": 2,
         "edges": [["a", "b"], ["b", "c"]], "direction_basis": "canonical", "status": "traced"}
        for index in range(150)]
    connections = [
        {"string_id": f"S-{index}", "route_id": f"P1-R1-{index}", "region_id": "P1-R1",
         "inverter_id": "N218", "mppt": "MPPT1", "terminal": None,
         "inverter_status": "confirmed", "mppt_status": "confirmed", "terminal_status": "unresolved"}
        for index in range(150)]
    return {
        "source": {"region_id": "P1-R1"},
        "summary": {"string_count": len(strings), "series_edge_count": 2 * len(strings)},
        "modules": {}, "labels": [],
        "strings": strings,
        "electrical_topology": {"inverters": [], "mppts": [], "string_connections": connections},
        "unresolved": [{"string_id": "S-0", "type": "missing_terminal", "issue_id": "book-0001"}],
    }


class IssuesPagingTests(unittest.IsolatedAsyncioTestCase):
    async def test_issues_page_is_bounded_and_merges_back(self):
        original = issues_document()
        with tempfile.TemporaryDirectory() as work:
            result = Path(work) / "runs" / TASK_ID / "result"
            result.mkdir(parents=True)
            (result / "issues.json").write_text(json.dumps(original), encoding="utf-8")
            server = StdioServerParameters(command=sys.executable, cwd=work,
                                           args=["-B", "-m", SERVER_MODULE])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()

                async def call(**arguments):
                    response = await session.call_tool("read_artifact", arguments)
                    self.assertFalse(response.is_error, response.content[0].text)
                    return response.content[0].text

                self.assertEqual(json.loads(await call(task_id=TASK_ID, role="issues")), original)

                first = json.loads(await call(task_id=TASK_ID, role="issues", page=1))
                self.assertEqual(first["issues_total"], len(original["issues"]))
                self.assertEqual((first["open"], first["unresolved"]), (3, 1))
                self.assertGreater(first["pages"], 1)

                records, sizes = [], []
                for number in range(1, first["pages"] + 1):
                    text = await call(task_id=TASK_ID, role="issues", page=number)
                    sizes.append(len(text.encode("utf-8")))
                    page = json.loads(text)
                    self.assertEqual((page["page"], page["pages"]), (number, first["pages"]))
                    records.extend(page["records"])

                self.assertLessEqual(max(sizes), ISSUES_PAGE_BUDGET)
                self.assertEqual(merge_records(records), original["issues"])
                split = [record for record in records if record.get("part")]
                self.assertGreater(len(split), 1)
                self.assertEqual(sum(1 for record in split if record["part"]["field"] is None), 1)
                references = [record for record in split if record["part"]["field"] == "source_refs"]
                self.assertGreater(len(references), 1)
                self.assertEqual(references[0]["part"]["count"], len(references))

                beyond = await session.call_tool("read_artifact",
                                                 {"task_id": TASK_ID, "role": "issues",
                                                  "page": first["pages"] + 1})
                zero = await session.call_tool("read_artifact",
                                               {"task_id": TASK_ID, "role": "issues", "page": 0})
                string_id = await session.call_tool("read_artifact",
                                                    {"task_id": TASK_ID, "role": "issues",
                                                     "string_id": "A"})
                topology = await session.call_tool("read_artifact",
                                                   {"task_id": TASK_ID, "role": "topology",
                                                    "page": 1})
                self.assertTrue(beyond.is_error)
                self.assertTrue(zero.is_error)
                self.assertTrue(string_id.is_error)
                self.assertTrue(topology.is_error)

    async def test_issue_group_reads_one_root_cause_in_bounded_pages(self):
        original = issues_document()
        with tempfile.TemporaryDirectory() as work:
            result = Path(work) / "runs" / TASK_ID / "result"
            result.mkdir(parents=True)
            (result / "issues.json").write_text(json.dumps(original), encoding="utf-8")
            server = StdioServerParameters(command=sys.executable, cwd=work,
                                           args=["-B", "-m", SERVER_MODULE])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()

                async def call(**arguments):
                    response = await session.call_tool("read_artifact", arguments)
                    self.assertFalse(response.is_error, response.content[0].text)
                    return response.content[0].text

                expected = [issue for issue in original["issues"]
                            if issue["type"] == "unassigned_module"]
                first_text = await call(task_id=TASK_ID, role="issues", group="unassigned_module")
                first = json.loads(first_text)
                self.assertEqual((first["group"], first["page"], first["group_total"]),
                                 ("unassigned_module", 1, len(expected)))
                self.assertEqual(first["issues_total"], len(original["issues"]))
                self.assertGreater(first["pages"], 1)

                records, sizes = [], [len(first_text.encode("utf-8"))]
                records.extend(first["records"])
                for number in range(2, first["pages"] + 1):
                    text = await call(task_id=TASK_ID, role="issues", group="unassigned_module", page=number)
                    sizes.append(len(text.encode("utf-8")))
                    records.extend(json.loads(text)["records"])
                self.assertLessEqual(max(sizes), ISSUES_PAGE_BUDGET)
                self.assertEqual(merge_records(records), expected)
                self.assertTrue(all(record["issue_id"] == expected[0]["issue_id"] for record in records))

                unknown = await session.call_tool("read_artifact",
                                                  {"task_id": TASK_ID, "role": "issues", "group": "nope"})
                wrong_role = await session.call_tool("read_artifact",
                                                     {"task_id": TASK_ID, "role": "topology",
                                                      "group": "unassigned_module"})
                self.assertTrue(unknown.is_error)
                self.assertTrue(wrong_role.is_error)

    async def test_topology_string_listing_is_compact_and_paged(self):
        topology = topology_document()
        with tempfile.TemporaryDirectory() as work:
            result = Path(work) / "runs" / TASK_ID / "result"
            result.mkdir(parents=True)
            (result / "topology.json").write_text(json.dumps(topology), encoding="utf-8")
            server = StdioServerParameters(command=sys.executable, cwd=work,
                                           args=["-B", "-m", SERVER_MODULE])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()

                async def call(**arguments):
                    response = await session.call_tool("read_artifact", arguments)
                    self.assertFalse(response.is_error, response.content[0].text)
                    return json.loads(response.content[0].text)

                self.assertEqual(await call(task_id=TASK_ID, role="topology"), topology)
                first = await call(task_id=TASK_ID, role="topology", page=1)
                self.assertEqual((first["role"], first["projection"], first["string_total"], first["page"]),
                                 ("topology", "strings", 150, 1))
                self.assertGreater(first["pages"], 1)

                records, sizes = list(first["records"]), []
                for number in range(2, first["pages"] + 1):
                    text = await session.call_tool("read_artifact",
                                                   {"task_id": TASK_ID, "role": "topology", "page": number})
                    self.assertFalse(text.is_error, text.content[0].text)
                    sizes.append(len(text.content[0].text.encode("utf-8")))
                    records.extend(json.loads(text.content[0].text)["records"])
                self.assertLessEqual(max(sizes), STRINGS_PAGE_BUDGET)
                self.assertEqual([row["string_id"] for row in records],
                                 [string["string_id"] for string in topology["strings"]])
                head = records[0]
                self.assertEqual((head["region_id"], head["route_id"], head["label_text"]),
                                 ("P1-R1", "P1-R1-0", "N218 ZC00"))
                self.assertEqual((head["module_count"], head["edge_count"], head["direction_basis"]),
                                 (2, 2, "canonical"))
                self.assertEqual((head["inverter_id"], head["inverter_status"], head["terminal_status"]),
                                 ("N218", "confirmed", "unresolved"))
                self.assertEqual(head["open_issues"], 1)
                self.assertEqual(sum(row["edge_count"] for row in records),
                                 topology["summary"]["series_edge_count"])

                beyond = await session.call_tool("read_artifact",
                                                 {"task_id": TASK_ID, "role": "topology",
                                                  "page": first["pages"] + 1})
                self.assertTrue(beyond.is_error)


if __name__ == "__main__":
    unittest.main()
