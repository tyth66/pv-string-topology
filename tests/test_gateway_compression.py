import asyncio
import json

import pytest

pytest.importorskip("jsonschema")
pytest.importorskip("langchain_core")
pytest.importorskip("mcp")
pytest.importorskip("opentelemetry")
pytest.importorskip("opensandbox")
pytest.importorskip("pydantic_settings")
pymupdf = pytest.importorskip("pymupdf")
ezdxf = pytest.importorskip("ezdxf")

from pv_agent.gateway import Gateway, _document, _text_summary_reply, client_for
from pv_agent.settings import AgentSettings


def _settings():
    return AgentSettings(_env_file=None)


def _text_pdf(path):
    with pymupdf.open() as document:
        page = document.new_page(width=320, height=1000)
        for row in range(120):
            words = " ".join(f"R{row:02d}C{column:02d}" for column in range(8))
            page.insert_text((12, 12 + row * 7.5), words, fontsize=6)
        document.save(path)


def _text_dxf(path):
    document = ezdxf.new("R2010")
    modelspace = document.modelspace()
    for index in range(120):
        entity = modelspace.add_text(f"LABEL-{index:03d}", dxfattribs={"height": 2, "layer": "TEXT"})
        entity.set_placement((index % 12 * 20, index // 12 * 10))
    document.saveas(path)


def test_gateway_text_summary_keeps_one_reply_per_mcp_page_and_exact_detail(tmp_path):
    _text_pdf(tmp_path / "words.pdf")

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None, lambda status, data: None)
        async with gateway.client:
            await gateway.bind("words.pdf", {})
            lead = {tool.name: tool for tool in gateway.available("lead")}
            schema = lead["query_primitives"].args_schema
            assert schema["properties"]["detail"]["type"] == "boolean"
            assert "detail=true" in lead["query_primitives"].description
            assert "record_offset" in lead["query_primitives"].description

            async def raw_pages():
                offset = 0
                pages = []
                text_bytes = 0
                while True:
                    reply = await gateway.client.call_tool("query_primitives", {
                        "task_id": gateway.task, "unit_id": "P1", "kind": "text",
                        "offset": offset, "limit": 200,
                    })
                    page = _document(reply)
                    raw_text = json.dumps(page, ensure_ascii=False)
                    assert json.loads(raw_text) == page
                    text_bytes += len(raw_text.encode("utf-8"))
                    pages.append(page)
                    if page["next_offset"] is None:
                        return pages, text_bytes
                    offset = page["next_offset"]

            raw, raw_bytes = await raw_pages()
            assert len(raw) >= 2
            assert all(isinstance(record, dict) and "bbox_pt" in record and "line" in record
                       for page in raw for record in page["records"])

            offset = 0
            summaries = []
            while True:
                encoded = await lead["query_primitives"].ainvoke({
                    "unit_id": "P1", "kind": "text", "offset": offset, "limit": 200,
                })
                page = json.loads(encoded)
                summaries.append((page, encoded))
                if page["next_offset"] is None:
                    break
                offset = page["next_offset"]

            assert len(summaries) == len(raw)
            summary_bytes = sum(len(encoded.encode("utf-8")) for _, encoded in summaries)
            assert summary_bytes < raw_bytes * .2

            raw_records = [record for page in raw for record in page["records"]]
            raw_by_offset = {page["offset"] + index: record
                             for page in raw for index, record in enumerate(page["records"])}
            summary_records = []
            for raw_page, (page, _) in zip(raw, summaries, strict=True):
                assert page["projection"] == "text_lines"
                assert page["columns"] == [
                    "text", "bbox_approx_pt", "line", "record_offset", "record_count",
                ]
                assert page["source_record_count"] == len(raw_page["records"])
                assert page["offset"] == raw_page["offset"]
                assert page["next_offset"] == raw_page["next_offset"]
                assert page["source_ref"] == raw_page["source_ref"]
                assert "record_offset" in page["detail"] and "detail=true" in page["detail"]
                assert len(page["records"]) <= len(raw_page["records"])
                for row in page["records"]:
                    assert isinstance(row, list) and len(row) == len(page["columns"])
                    chunk = [raw_by_offset[index] for index in range(row[3], row[3] + row[4])]
                    assert row[0] == " ".join(record["text"] for record in chunk)
                    assert all(record["line"] == chunk[0]["line"] for record in chunk)
                    assert row[2] == chunk[0]["line"]
                    assert all(round(value, 1) == value for value in row[1])
                    summary_records.extend(row[0].split())

            assert summary_records == [record["text"] for record in raw_records]
            first_summary = summaries[0][0]
            exact = json.loads(await lead["query_primitives"].ainvoke({
                "unit_id": "P1", "kind": "text", "limit": 200, "detail": True,
            }))
            assert exact == raw[0]
            line = first_summary["records"][0]
            assert line[3] == 0 and line[4] > 1
            sliced = json.loads(await lead["query_primitives"].ainvoke({
                "unit_id": "P1", "kind": "text", "offset": line[3], "limit": line[4],
                "detail": True,
            }))
            assert sliced["offset"] == line[3]
            assert sliced["records"] == [raw_by_offset[index]
                                          for index in range(line[3], line[3] + line[4])]

            failure = await lead["query_primitives"].ainvoke({
                "unit_id": "P404", "kind": "text", "limit": 200,
            })
            failure = json.loads(failure) if isinstance(failure, str) else failure
            assert "error" in failure
            invalid = await lead["query_primitives"].ainvoke({
                "unit_id": "P1", "kind": "text", "limit": 200, "detail": "yes",
            })
            invalid = json.loads(invalid) if isinstance(invalid, str) else invalid
            assert "error" in invalid

    asyncio.run(exercise())


def test_gateway_cad_text_summary_preserves_locator_fields_and_fragments(tmp_path):
    _text_dxf(tmp_path / "labels.dxf")

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None, lambda status, data: None)
        async with gateway.client:
            await gateway.bind("labels.dxf", {})
            unit_id = next(unit["unit_id"] for unit in gateway.booklet["units"]
                           if unit["source_ref"]["layout"] == "Model")
            lead = {tool.name: tool for tool in gateway.available("lead")}
            raw_reply = await gateway.client.call_tool("query_primitives", {
                "task_id": gateway.task, "unit_id": unit_id, "kind": "text", "limit": 200,
            })
            raw = _document(raw_reply)
            encoded = await lead["query_primitives"].ainvoke({
                "unit_id": unit_id, "kind": "text", "limit": 200,
            })
            summary = json.loads(encoded)

            assert summary["projection"] == "text_entities"
            assert summary["columns"] == [
                "text", "type", "handle", "layer", "anchor_approx", "record_offset", "record_count",
            ]
            assert summary["next_offset"] == raw["next_offset"]
            assert summary["source_ref"] == raw["source_ref"]
            assert [row[0] for row in summary["records"]] == [record["text"] for record in raw["records"]]
            assert all(row[1] == "TEXT" and row[2] and row[3] == "TEXT" for row in summary["records"])
            assert all(len(row[4]) == 3 and all(round(value, 1) == value for value in row[4])
                       for row in summary["records"])
            raw_bytes = len(json.dumps(raw, ensure_ascii=False).encode("utf-8"))
            assert len(encoded.encode("utf-8")) < raw_bytes * .35

            exact = json.loads(await lead["query_primitives"].ainvoke({
                "unit_id": unit_id, "kind": "text", "limit": 200, "detail": True,
            }))
            assert exact == raw
            assert "alignment_end" in exact["records"][0]
            first = exact["records"][0]
            left, bottom, right, top = first["text_bbox"]
            assert left < right and bottom < top
            assert (left + right) / 2 != first["anchor"][0]

            fragment = {
                "source_ref": raw["source_ref"], "kind": "text", "offset": 0, "fragment": 0,
                "json_fragment": "{\"text\":", "next_fragment": 1, "next_offset": 0,
            }
            assert _text_summary_reply(fragment) == fragment

    asyncio.run(exercise())
