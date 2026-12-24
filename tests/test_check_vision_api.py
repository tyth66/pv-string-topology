"""Exercise the service model protocol without sending a network request."""

from base64 import b64decode
import asyncio
from unittest.mock import AsyncMock

import pytest

from pv_topology.model.probe import SYSTEM, probe, probe_image


def test_probe_sends_png_to_shared_model():
    read = AsyncMock(return_value='{"visible":true,"text":"PV-OK"}')
    assert asyncio.run(probe(read)) == {"visible": True, "text": "PV-OK"}
    assert read.await_args.args[0].startswith(SYSTEM)
    image, = read.await_args.kwargs["images"]
    assert image["mimeType"] == "image/png"
    assert b64decode(image["data"]) == probe_image()


@pytest.mark.parametrize("content", ['{"visible":true,"text":"wrong"}', '{"visible":false}', 'invalid'])
def test_vision_probe_rejects_unreadable_or_wrong_image(content):
    with pytest.raises(ValueError):
        asyncio.run(probe(AsyncMock(return_value=content)))
