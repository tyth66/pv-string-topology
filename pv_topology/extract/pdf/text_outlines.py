"""Derive a label-only vector layer from the fonts rendered by MuPDF."""

from bisect import bisect_left, bisect_right
import re
from xml.etree import ElementTree as ET

import pymupdf

from pv_topology.extract.sources import pdf_page


SVG = "{http://www.w3.org/2000/svg}"
HREF = "{http://www.w3.org/1999/xlink}href"


def copy_glyph_paths(source, target, definitions, origins):
    for node in source:
        if node.tag == SVG + "g":
            group = ET.Element(node.tag, node.attrib)
            copy_glyph_paths(node, group, definitions, origins)
            if len(group):
                target.append(group)
        elif node.tag == SVG + "use" and "data-text" in node.attrib:
            x, y = map(float, re.split(r"[, ]+", node.attrib["transform"][7:-1])[-2:])
            start = bisect_left(origins, (x - .02,))
            stop = bisect_right(origins, (x + .02, float("inf")))
            if not any(abs(other_y - y) <= .02 for _, other_y in origins[start:stop]):
                continue
            glyph = definitions.get(node.attrib[HREF])
            if glyph is not None:
                attrs = {key: value for key, value in node.attrib.items() if key not in (HREF, "data-text")}
                ET.SubElement(target, SVG + "path", attrs, d=glyph)


def text_outline_paths(page, crops):
    # The text device excludes glyphs fully hidden by PDF clipping. Only use
    # positions here. Character codes are allowed to disagree with the shapes.
    flags = (pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES) | pymupdf.TEXT_INHIBIT_SPACES
    rotation = page.rotation_matrix
    frames = [pymupdf.Rect(crop) for crop in crops]
    origins = sorted({tuple(pymupdf.Point(char["origin"]) * rotation)
                      for block in page.get_text("rawdict", flags=flags)["blocks"] if block["type"] == 0
                      for line in block["lines"] for span in line["spans"] for char in span["chars"]
                      if any(frame.intersects(pymupdf.Rect(char["bbox"]) * rotation) for frame in frames)})
    if not origins:
        return []
    source = ET.fromstring(page.get_svg_image(text_as_path=True))
    definitions = {"#" + node.attrib["id"]: node.attrib["d"]
                   for node in source.iter(SVG + "path") if "id" in node.attrib}
    layer = ET.Element(source.tag, source.attrib)
    copy_glyph_paths(source, layer, definitions, origins)
    if not len(layer):
        return []
    with pymupdf.open("svg", ET.tostring(layer)) as svg, pymupdf.open("pdf", svg.convert_to_pdf()) as paths_doc:
        paths = pdf_page(paths_doc[0], detailed=True)["paths"]
    for path in paths:
        del path["seqno"]
    return paths
