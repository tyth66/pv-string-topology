"""Send a tiny image to the configured vision API and print its JSON response."""

from __future__ import annotations

import argparse
from io import BytesIO
import json
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from pv_topology.model.vision_client import DeepSeekVisionClient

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
    return client.ask_json(system=SYSTEM, prompt=PROMPT, images=[probe_image()], max_tokens=256)


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description="Check live DeepSeek multimodal API connectivity").parse_args(argv)
    try:
        client = DeepSeekVisionClient()
        result = probe(client)
    except Exception as error:
        print(f"check_vision_api: {type(error).__name__}: {error}")
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
