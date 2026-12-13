import json
from pathlib import Path
import sys
import tempfile
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from test_minimal_pipeline import unlabeled_pdf


class McpTests(unittest.IsolatedAsyncioTestCase):
    async def test_five_tools_and_targeted_correction(self):
        with tempfile.TemporaryDirectory() as work:
            unlabeled_pdf(Path(work) / "wire.pdf")
            server = StdioServerParameters(command=sys.executable, cwd=work,
                                           args=["-B", str(Path(__file__).with_name("minimal_mcp.py").resolve())])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()
                self.assertEqual({tool.name for tool in (await session.list_tools()).tools},
                                 {"discover", "view_unit", "classify_units", "extract", "read_artifact"})

                async def call(name, **arguments):
                    response = await session.call_tool(name, arguments)
                    self.assertFalse(response.isError, response.content[0].text)
                    if name == "view_unit":
                        self.assertEqual(response.content[1].mimeType, "image/png")
                    return json.loads(response.content[0].text)

                task = (await call("discover", source="wire.pdf"))["task_id"]
                view = await call("view_unit", task_id=task, unit_id="P1", bbox=[-5, 20, 91.5, 95], scale=3)
                reference = view["source_ref"]
                self.assertEqual(reference, {"source_id": "main", "unit_id": "P1", "page": 1,
                                             "coordinate_frame": "pdf_display_pt", "bbox": [0, 20, 91.5, 90]})
                await call("classify_units", task_id=task, units={
                    "P1": {"decision": "extract", "roles": ["wiring"], "reason": "module array"}})
                totals = {"module_count": 2, "source_ref": reference}
                initial = await call("extract", task_id=task, config={"declared_totals": totals})
                self.assertEqual(initial["status"], "needs_correction")
                issues = (await call("read_artifact", task_id=task, role="issues"))["issues"]
                missing, = [issue for issue in issues if issue["type"] == "missing_label"]
                target = {key: missing[key] for key in ("region_id", "route_id")}
                crop = await call("view_unit", task_id=task, unit_id="P1", bbox=missing["source_ref"]["bbox"], overlay=True)
                self.assertTrue(crop["overlay"])
                result = await call("extract", task_id=task, config={"corrections": [
                    {**target, "type": "label", "string_id": "A-01", "count": 2, "bbox": [25, 35, 50, 45]},
                    {**target, "type": "electrical", "inverter_id": "A", "mppt": "MPPT1", "terminal": "PV1",
                     "basis": "Synthetic table"}]})
                self.assertEqual(result["status"], "completed")
                self.assertTrue(result["region_results"]["P1-R1"]["reused"])
                self.assertEqual(result["topology_summary"]["series_edge_count"], 1)
                repeated = await call("extract", task_id=task)
                self.assertEqual(repeated["status"], "completed")
                settings = json.loads((Path(work) / "runs" / task / "settings.json").read_text())
                self.assertEqual(settings["declared_totals"], totals)
