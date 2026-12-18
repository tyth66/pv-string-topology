"""Exercise the service model protocol without sending a network request."""

from base64 import b64decode
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pv_topology.model.probe import SYSTEM, probe, probe_image


def test_probe_sends_png_to_shared_model():
    model = Mock()
    model.invoke.return_value = SimpleNamespace(text='{"visible":true,"text":"PV-OK"}')
    assert probe(model) == {"visible": True, "text": "PV-OK"}
    system, user = model.invoke.call_args.args[0]
    assert system == {"role": "system", "content": SYSTEM}
    assert model.invoke.call_args.kwargs == {"max_tokens": 256}
    url = user["content"][1]["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    assert b64decode(url.split(",")[1]) == probe_image()


@pytest.mark.parametrize("content", ['{"visible":true,"text":"wrong"}', '{"visible":false}', 'invalid'])
def test_vision_probe_rejects_unreadable_or_wrong_image(content):
    model = Mock()
    model.invoke.return_value = SimpleNamespace(text=content)
    with pytest.raises(ValueError):
        probe(model)
