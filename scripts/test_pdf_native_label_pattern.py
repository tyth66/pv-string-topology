"""Regression: the built-in native pattern must read count-suffixed string labels.

Wiring pages whose string labels are native text shaped like ``N205ZC03(18)``
(an alphanumeric prefix followed by ``(block count)`` and no hyphen) used to
fall back to the outlined ``dash`` label style, because the built-in native
pattern only accepted the ``PREFIX-nn`` and ``Snn`` families. The dash scan
then found no glyph runs, so every label on the page stayed undecoded.
"""
import math
import tempfile
import unittest
from pathlib import Path

from shapely.geometry import box

import calibration
from extract_pdf_strings import build_manifest as build_pdf
from extract_pdf_strings import native_labels, prepare as prepare_pdf
from minimal_compile import read_json


def _strip_subpaths(ax, ay, bx, by):
    length = math.dist((ax, ay), (bx, by))
    dx, dy = (ay - by) / (2 * length), (bx - ax) / (2 * length)
    a, b = (ax + dx, ay + dy), (ax - dx, ay - dy)
    c, d = (bx + dx, by + dy), (bx - dx, by - dy)

    def segment(p, q):
        return f"{p[0]:.3f} {p[1]:.3f} m {q[0]:.3f} {q[1]:.3f} l"

    return " ".join(segment(*edge) for edge in [(a, b), (b, c), (c, a), (b, d), (d, c), (c, b)])


def ribbon_wiring_pdf(path, text, width=200, height=120):
    """Two module outlines, one filled ribbon cable and one native string label."""
    ops = ["0 0 0 RG 0.4 w"]
    for x in (30, 60):
        ops.append(f"{x} {height - 62:.1f} 20 22 re S")
    ops.append("0 0 0 rg 0 0 0 RG 0 w")
    ops.append(_strip_subpaths(25, height - 51, 110, height - 51) + " B")
    ops.append(f"0 0 0 rg BT /F1 9 Tf 34 {height - 38:.1f} Td ({text}) Tj ET")
    content = "\n".join(ops).encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
         f"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>").encode(),
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    startxref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{startxref}\n%%EOF\n").encode()
    Path(path).write_bytes(bytes(out))


def parse_native(text):
    words = [{"text": text, "bbox_pt": [10, 10, 90, 30], "line": [1, 0]}]
    return native_labels(words, {"id_pattern": calibration.NATIVE_LABEL_PATTERN}, None,
                         box(0, 0, 200, 200), {"page": 1})


class PdfNativeLabelPatternTests(unittest.TestCase):
    def test_builtin_pattern_reads_count_suffixed_prefix(self):
        label, = parse_native("N205ZC03(18)")
        self.assertEqual(label["parsed_id"], "N205ZC03")
        self.assertEqual(label["plan_count"], 18)

    def test_builtin_pattern_keeps_hyphen_and_serial_families(self):
        self.assertEqual(parse_native("Q1-01(2)")[0]["parsed_id"], "Q1-01")
        self.assertEqual(parse_native("S01(14)")[0]["parsed_id"], "S01")

    def test_builtin_pattern_ignores_a_bare_node_token(self):
        self.assertEqual(parse_native("N201"), [])

    def test_count_suffixed_label_selects_native_text_over_dash(self):
        with tempfile.TemporaryDirectory() as directory:
            drawing = Path(directory) / "wiring.pdf"
            ribbon_wiring_pdf(drawing, "N205ZC03(18)")
            candidates = calibration.candidates(drawing, {"page": 1, "bounds_pt": [0, 0, 200, 120]})
        self.assertTrue(candidates)
        self.assertTrue(all(entry["cable"]["encoding"] == "filled-stroked-ribbons" for entry in candidates))
        self.assertTrue(all(entry["label"].get("style") == "native_text" for entry in candidates))

    def test_count_suffixed_label_decodes_on_a_ribbon_page(self):
        with tempfile.TemporaryDirectory() as directory:
            drawing = Path(directory) / "wiring.pdf"
            ribbon_wiring_pdf(drawing, "N205ZC03(18)")
            options = calibration.candidates(drawing, {"page": 1, "bounds_pt": [0, 0, 200, 120]})[0]
            output = Path(directory) / "prepared"
            prepare_pdf(drawing, {"regions": [{**options, "page": 1, "region_id": "P1-R1",
                                               "bounds_pt": [0, 0, 200, 120], "labels": []}]}, output, quiet=True)
            manifest = build_pdf(read_json(output / "prepared.json"), {})
        label, = manifest["labels"]
        self.assertEqual(label["label_text"], "N205ZC03(18)")
        self.assertEqual([claim["count"] for claim in label["count_claims"]], [18])


if __name__ == "__main__":
    unittest.main()
