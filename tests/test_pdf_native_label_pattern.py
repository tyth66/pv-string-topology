"""Regression: the built-in pattern reads count-suffixed native string labels.

A wiring page whose string labels are native text shaped ``AB12CD3(18)`` (an
alphanumeric prefix that carries a letter, then ``(block count)``) used to miss
the built-in pattern. Auto-calibration then fell back to the outlined ``dash``
style, found no glyph runs, and decoded nothing.
"""
import tempfile
import unittest
from pathlib import Path

from shapely.geometry import box

import pv_topology.extract.calibration as calibration
from pv_topology.extract.pdf.strings import build_manifest as build_pdf
from pv_topology.extract.pdf.strings import native_labels, prepare as prepare_pdf
from pv_topology.topology.compile import read_json


def ribbon_wiring_pdf(path, text, width=200, height=120):
    """Two module outlines, one filled ribbon cable and one native string label."""
    ax, bx, ay = 25, 110, height - 51
    a, b, c, d = (ax, ay + .5), (ax, ay - .5), (bx, ay + .5), (bx, ay - .5)
    line = lambda p, q: f"{p[0]:.3f} {p[1]:.3f} m {q[0]:.3f} {q[1]:.3f} l"
    ribbon = " ".join(line(*edge) for edge in [(a, b), (b, c), (c, a), (b, d), (d, c), (c, b)])
    ops = ["0 0 0 RG 0.4 w", *(f"{x} {height - 62:.1f} 20 22 re S" for x in (30, 60)),
           "0 0 0 rg 0 0 0 RG 0 w", ribbon + " B",
           f"0 0 0 rg BT /F1 9 Tf 34 {height - 38:.1f} Td ({text}) Tj ET"]
    content = "\n".join(ops).encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
         f"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>").encode(),
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    startxref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{startxref}\n%%EOF\n").encode()
    Path(path).write_bytes(bytes(out))


def parse_native(text):
    words = [{"text": text, "bbox_pt": [10, 10, 90, 30], "line": [1, 0]}]
    return native_labels(words, {"id_pattern": calibration.NATIVE_LABEL_PATTERN}, None,
                         box(0, 0, 200, 200), {"page": 1})


class PdfNativeLabelPatternTests(unittest.TestCase):
    def test_reads_count_suffixed_alnum_prefix(self):
        label, = parse_native("AB12CD3(18)")
        self.assertEqual((label["parsed_id"], label["plan_count"]), ("AB12CD3", 18))

    def test_keeps_hyphen_and_serial_families(self):
        self.assertEqual(parse_native("Q1-01(2)")[0]["parsed_id"], "Q1-01")
        self.assertEqual(parse_native("S01(14)")[0]["parsed_id"], "S01")

    def test_rejects_pure_numeric_and_bare_node_tokens(self):
        self.assertEqual(parse_native("12(34)"), [])
        self.assertEqual(parse_native("N201"), [])

    def test_ribbon_page_selects_native_text_and_decodes(self):
        with tempfile.TemporaryDirectory() as directory:
            drawing = Path(directory) / "wiring.pdf"
            ribbon_wiring_pdf(drawing, "AB12CD3(18)")
            candidates = calibration.candidates(drawing, {"page": 1, "bounds_pt": [0, 0, 200, 120]})
            self.assertTrue(candidates)
            self.assertTrue(all(entry["cable"]["encoding"] == "filled-stroked-ribbons" for entry in candidates))
            self.assertTrue(all(entry["label"].get("style") == "native_text" for entry in candidates))
            output = Path(directory) / "prepared"
            prepare_pdf(drawing, {"regions": [{**candidates[0], "page": 1, "region_id": "P1-R1",
                                               "bounds_pt": [0, 0, 200, 120], "labels": []}]}, output, quiet=True)
            manifest = build_pdf(read_json(output / "prepared.json"), {})
        label, = manifest["labels"]
        self.assertEqual(label["label_text"], "AB12CD3(18)")
        self.assertEqual([claim["count"] for claim in label["count_claims"]], [18])


if __name__ == "__main__":
    unittest.main()
