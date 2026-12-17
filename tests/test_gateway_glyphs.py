import asyncio
import base64
import json

import pytest

pytest.importorskip("fastmcp")
pytest.importorskip("jsonschema")
pytest.importorskip("langchain_core")
pytest.importorskip("mcp")
pytest.importorskip("opentelemetry")
pytest.importorskip("opensandbox")
pytest.importorskip("pydantic_settings")
pymupdf = pytest.importorskip("pymupdf")

from pv_agent.gateway import Gateway, client_for
from pv_agent.settings import AgentSettings


def _glyph_pdf(path):
    with pymupdf.open() as document:
        for _ in range(2):
            page = document.new_page(width=140, height=90)
            for x in (32, 60):
                page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
            page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
            page.draw_rect((34, 30, 37, 38), fill=(0, 0, 0), color=None)
            page.draw_rect((38.5, 30, 41.5, 38), fill=(0, 0, 0), color=None)
        document.save(path)


def _glyph_config():
    return {
        "mode": "pdf",
        "scope": {"regions": [{"pages": [1, 2], "parameters": "view"}]},
        "parameters": {"view": {
            "module": {"stroke": [.4, .4, .4], "size_pt": [20, 10], "size_tolerance_pt": .05},
            "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]],
                      "width_range": [.62, .67], "min_span": 15, "join_tolerance": .05},
            "label": {"style": "outlined_text", "id_pattern": r"(K[79])",
                      "glyph_height_pt": [5, 9], "baseline_tolerance_pt": .5,
                      "character_gap_pt": 2, "match_distance_pt": 12, "match_margin_pt": 2},
        }},
    }


def test_langchain_glyph_sheets_return_png_index_and_scoped_authorization(tmp_path):
    _glyph_pdf(tmp_path / "wire.pdf")

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), AgentSettings(_env_file=None), None,
                          lambda status, data: None)
        async with gateway.client:
            await gateway.bind("wire.pdf", {})
            lead = {tool.name: tool for tool in gateway.available("lead")}

            views = {}
            for unit_id in ("P1", "P2"):
                blocks = await lead["view_unit"].ainvoke({"unit_id": unit_id})
                assert [block["type"] for block in blocks] == ["text", "image_url"]
                views[unit_id] = json.loads(blocks[0]["text"])
                source_ref = views[unit_id]["source_ref"]
                assert source_ref["unit_id"] == unit_id
                assert source_ref["page"] == int(unit_id[1:])
                assert source_ref["coordinate_frame"] == "pdf_display_pt"

            classified = json.loads(await lead["classify_units"].ainvoke({
                "units": {unit_id: {
                    "decision": "extract", "roles": ["wiring"], "reason": "visible module array",
                } for unit_id in ("P1", "P2")},
            }))
            assert classified["classified"] == 2
            reviewed = json.loads(await lead["extract"].ainvoke({
                "extraction_config": _glyph_config(),
            }))
            assert reviewed["status"] == "needs_correction"
            assert set(reviewed["glyph_review"]["regions"]) == {"P1-R1", "P2-R1"}

            listing = json.loads(await lead["read_artifact"].ainvoke({
                "role": "glyphs", "region_id": "P1-R1",
            }))
            assert listing["glyph_review_sheets"] == ["glyph-atlas.png"]
            assert listing["glyph_count"] == 1
            assert len(listing["pages"]) == 1
            assert listing["pages"][0]["page"] == 1
            assert listing["pages"][0]["file"] == "glyph-atlas.png"
            assert len(listing["pages"][0]["glyph_ids"]) == 1
            assert listing["atlas_id"] == reviewed["glyph_review"]["regions"]["P1-R1"]["atlas_id"]

            blocks = await lead["read_artifact"].ainvoke({
                "role": "glyphs", "region_id": "P1-R1", "page": 1,
            })
            assert [block["type"] for block in blocks] == ["text", "image_url"]
            meta = json.loads(blocks[0]["text"])
            assert meta["region_id"] == "P1-R1"
            assert meta["page"] == 1
            assert meta["file"] == listing["pages"][0]["file"]
            assert meta["glyph_review_sheets"] == listing["glyph_review_sheets"]
            assert [glyph["id"] for glyph in meta["glyphs"]] == listing["pages"][0]["glyph_ids"]
            assert meta["source_page"] == views["P1"]["source_ref"]["page"]
            assert meta["bounds_pt"] == views["P1"]["source_ref"]["bbox"]
            assert meta["atlas_id"] == listing["atlas_id"]
            image_url = blocks[1]["image_url"]["url"]
            assert image_url.startswith("data:image/png;base64,")
            assert base64.b64decode(image_url.split(",", 1)[1]).startswith(b"\x89PNG\r\n\x1a\n")

            denied_analyst = await gateway.invoke(
                "analyst", "read_artifact", {"role": "glyphs", "region_id": "P1-R1"}, {"P1"}
            )
            denied_reviewer = await gateway.invoke(
                "reviewer", "read_artifact", {"role": "glyphs", "region_id": "P1-R1"}, {"P1"}
            )
            assert "error" in denied_analyst and "error" in denied_reviewer

            scoped = {tool.name: tool for tool in gateway.available("lead", {"P1"})}
            denied_scope = await scoped["read_artifact"].ainvoke({
                "role": "glyphs", "region_id": "P2-R1",
            })
            denied_scope = json.loads(denied_scope) if isinstance(denied_scope, str) else denied_scope
            assert "outside assigned scope" in denied_scope["error"]
            scoped_listing = json.loads(await scoped["read_artifact"].ainvoke({
                "role": "glyphs", "region_id": "P1-R1",
            }))
            assert scoped_listing["pages"] == listing["pages"]

            actions = [json.loads(line) for line in (tmp_path / "actions.jsonl").read_text().splitlines()]
            denied = [(event.get("role"), event.get("tool"), event.get("error")) for event in actions
                      if event.get("tool") == "read_artifact" and event.get("error")]
            assert ("analyst", "read_artifact", "ValueError") in denied
            assert ("reviewer", "read_artifact", "ValueError") in denied
            assert ("lead", "read_artifact", "ValueError") in denied

    asyncio.run(exercise())
