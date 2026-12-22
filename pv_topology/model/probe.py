"""Send a tiny image to the configured vision API and print its JSON response."""

from __future__ import annotations
from pv_topology.contracts.boundary import boundary_adapter

import argparse
from base64 import b64encode
from io import BytesIO
import json
from typing import Any

from PIL import Image, ImageDraw, ImageFont


SYSTEM = "你是图像识读助手，只输出一个 JSON 对象，不要输出 Markdown 代码块或解释。"
PROMPT = "读取图中文字，返回 JSON：{\"visible\": true, \"text\": \"看到的内容\"}。"


def probe_image() -> bytes:
    image = Image.new("RGB", (320, 120), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((8, 8, 312, 112), outline="black", width=3)
    draw.text((72, 35), "PV-OK", fill="black", font=ImageFont.load_default(size=42))
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def probe(client: Any) -> dict:
    image = "data:image/png;base64," + b64encode(probe_image()).decode("ascii")
    response = client.invoke([
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": [
            {"type": "text", "text": PROMPT},
            {"type": "image_url", "image_url": {"url": image}},
        ]},
    ], max_tokens=256)
    result = json.loads(response.text)
    if result.get("visible") is not True or result.get("text") != "PV-OK":
        raise ValueError("Vision model did not identify the probe text")
    return result


@boundary_adapter
def main(argv: list[str] | None = None) -> int:
    from pv_agent.model import build_model
    from pv_agent.settings import AgentSettings

    argparse.ArgumentParser(description="Check configured multimodal API connectivity").parse_args(argv)
    try:
        client = build_model(AgentSettings())
        result = probe(client)
    except Exception as error:
        print(f"check_vision_api: {type(error).__name__}")
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
