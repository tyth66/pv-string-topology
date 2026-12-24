"""Scoped Pi reviews share the RPC transport, never the parent session or its files."""

import json

from langchain_core.utils.function_calling import convert_to_openai_tool

from .pi_runtime import review_originals


def _content(result):
    if not isinstance(result, list):
        return [{"type": "text", "text": result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)}]
    blocks = []
    for item in result:
        if item["type"] == "image_url":
            mime, encoded = item["image_url"]["url"].split(";base64,", 1)
            blocks.append({"type": "image", "mimeType": mime.removeprefix("data:"), "data": encoded})
        else:
            blocks.append(item)
    return blocks


class ReviewTools:
    def __init__(self, gateway, scope, *, confirmation=None):
        self.tools = {tool.name: tool for tool in gateway.available("reviewer", scope)}
        if confirmation:
            self.tools[confirmation.name] = confirmation
        self.schemas = [convert_to_openai_tool(tool)["function"] for tool in self.tools.values()]
        self.complete = False

    async def invoke(self, name, args, sandbox):
        if name not in self.tools:
            return {"error": "Tool outside review scope"}
        try:
            result = await self.tools[name].ainvoke(args)
        except (TypeError, ValueError) as exc:
            return {"error": str(exc)[:1500]}
        if name == "confirm_station_registration":
            self.complete = True
        return {"content": _content(result), "details": {}}


async def read_blocks(settings, blocks, *, role, audit=None):
    # Pi RPC appends images after the prompt. Preserve each crop's position among the text records.
    prompt, images = [], []
    for block in _content(blocks):
        if block["type"] == "image":
            images.append(block)
            prompt.append(f"[附图 {len(images)}]")
        else:
            prompt.append(block["text"])
    return await review_originals(settings, "\n".join(prompt), role=role, images=images, audit=audit)
