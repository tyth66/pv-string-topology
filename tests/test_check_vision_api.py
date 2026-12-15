"""Tests for the live vision API probe script."""

import unittest

from pv_topology.model.probe import SYSTEM, probe, probe_image


class FakeClient:
    def __init__(self):
        self.kwargs = None

    def ask_json(self, **kwargs):
        self.kwargs = kwargs
        return {"visible": True, "text": "PV-OK"}


class VisionProbeTests(unittest.TestCase):
    def test_probe_image_is_png_and_probe_sends_it_as_json(self):
        image = probe_image()
        self.assertTrue(image.startswith(b"\x89PNG\r\n\x1a\n"))
        fake = FakeClient()
        self.assertEqual(probe(fake), {"visible": True, "text": "PV-OK"})
        self.assertEqual(fake.kwargs["system"], SYSTEM)
        self.assertIn("JSON", fake.kwargs["prompt"])
        self.assertEqual(fake.kwargs["max_tokens"], 256)
        self.assertEqual(len(fake.kwargs["images"]), 1)
        self.assertEqual(fake.kwargs["images"][0], image)


if __name__ == "__main__":
    unittest.main()
