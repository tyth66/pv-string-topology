"""Resolve review locators against original PDF, DXF and image sources."""

from pathlib import Path

from drawing_regions import ordered_box, overlap
from inspect_source import source_info


def _pdf_page(path, number):
    import pymupdf

    try:
        with pymupdf.open(path) as doc:
            if not 1 <= number <= len(doc):
                raise ValueError(f"PDF page {number} is outside 1..{len(doc)}.")
            page = doc[number - 1]
            return list(page.rect), {p["seqno"]: p for p in page.get_drawings()}, page.rotation_matrix
    except pymupdf.FileDataError as exc:
        raise ValueError(f"Cannot read original PDF evidence {path}: {exc}") from exc


def _bounds(boxes):
    return [operation(box[index] for box in boxes)
            for index, operation in enumerate((min, min, max, max))]


def contains(frame, box):
    return all(frame[i] <= box[i] <= box[i + 2] <= frame[i + 2] for i in (0, 1))


def pdf_item_extent(ranges, drawings, seqnos, rotation, page):
    if not isinstance(ranges, list) or not ranges:
        raise ValueError(f"PDF page {page}: path_items needs at least one original item range.")
    sections, claimed = [], set()
    for span in ranges:
        if not isinstance(span, dict):
            raise ValueError(f"PDF page {page}: each path item range must be an object.")
        seq, start, stop = (span.get(key) for key in ("seqno", "start", "stop"))
        if not all(type(value) is int for value in (seq, start, stop)) or seq not in seqnos:
            raise ValueError(f"PDF page {page}: path_items must refer to the cited drawing sequences.")
        drawing = drawings[seq]
        if drawing["type"] != "s" or not 0 <= start < stop <= len(drawing["items"]):
            raise ValueError(f"PDF page {page}: invalid stroke item range {seq}:{start}:{stop}.")
        items = drawing["items"][start:stop]
        if any(item[0] != "l" for item in items) or any(
            first[2] != second[1] for first, second in zip(items, items[1:])
        ):
            raise ValueError(f"PDF page {page}: stroke item range {seq}:{start}:{stop} is not contiguous linework.")
        points = [items[0][1], *(item[2] for item in items)]
        sections.append([tuple(point * rotation) for point in points])
        for index in range(start, stop):
            if (seq, index) in claimed:
                raise ValueError(f"PDF page {page}: stroke item {seq}:{index} is repeated.")
            claimed.add((seq, index))
    if {seq for seq, _ in claimed} != set(seqnos):
        raise ValueError(f"PDF page {page}: path_items must account for all cited drawing sequences.")
    return sections, tuple(sorted(claimed))


class SourceLocators:
    def __init__(self, original, base=None):
        self.original = original
        self.base = base
        self.identities = {}
        self.drawings = {}
        self.pages = {}

    def resolve(self, ref):
        """Return the original locator identity, extent, and verified primitive IDs."""
        file = ref.get("file") or self.original.get("file")
        if file is None:
            raise ValueError("Evidence needs an original source file.")
        path = Path(file)
        if self.base is not None:
            path = self.base / path
        path = path.resolve()
        if path not in self.identities:
            self.identities[path] = source_info(path)["sha256"]
        digest = self.identities[path]
        expected = ref.get("sha256")
        if expected is None and self.original.get("file") and path == Path(self.original["file"]).resolve():
            expected = self.original.get("sha256")
        if expected is not None and digest != expected:
            raise ValueError(f"Original evidence fingerprint differs for {path}.")
        bbox = ref.get("bbox")
        if bbox is not None and not ordered_box(bbox):
            raise ValueError("Evidence box must have four finite, ordered coordinates.")
        ids, sections = (), None
        if path.suffix.lower() == ".pdf":
            if ref.get("coordinate_frame", "pdf_display_pt") != "pdf_display_pt":
                raise ValueError("PDF evidence requires display coordinates.")
            anchor = ref.get("page")
            if type(anchor) is not int or anchor < 1:
                raise ValueError("PDF evidence needs a positive original page number.")
            key = path, anchor
            if key not in self.pages:
                self.pages[key] = _pdf_page(path, anchor)
            frame, drawings, rotation = self.pages[key]
            seqnos = ref.get("seqnos", [])
            if not isinstance(seqnos, list) or any(type(seq) is not int or seq not in drawings for seq in seqnos):
                raise ValueError(f"PDF page {anchor} has no matching evidence drawing sequences.")
            if not seqnos and bbox is None:
                raise ValueError("PDF evidence needs a box or drawing sequence numbers.")
            if bbox is not None and not contains(frame, bbox):
                raise ValueError(f"Evidence box is outside original PDF page {anchor}.")
            if "path_items" in ref:
                sections, ids = pdf_item_extent(ref["path_items"], drawings, seqnos, rotation, anchor)
                boxes = [_bounds([[x, y, x, y] for x, y in section]) for section in sections]
            else:
                ids = tuple(sorted(set(seqnos)))
                boxes = [list(drawings[seq]["rect"] * rotation) for seq in ids]
            if bbox is None:
                bbox = _bounds(boxes)
            elif ids and any(not contains([bbox[0] - 0.01, bbox[1] - 0.01, bbox[2] + 0.01, bbox[3] + 0.01],
                                          bounds) for bounds in boxes):
                raise ValueError(f"PDF page {anchor}: box does not locate the cited drawings.")
        elif path.suffix.lower() == ".dxf":
            from ezdxf import DXFStructureError
            from ezdxf import bbox as dxf_bbox, recover

            if path not in self.drawings:
                try:
                    self.drawings[path] = recover.readfile(path)[0]
                except DXFStructureError as exc:
                    raise ValueError(f"Cannot read original DXF evidence {path}: {exc}") from exc
            drawing = self.drawings[path]
            anchor = ref.get("layout")
            ids = ref.get("entity_handles")
            if (anchor not in drawing.layout_names() or not isinstance(ids, list) or not ids
                    or any(not isinstance(handle, str) for handle in ids)):
                raise ValueError("DXF evidence needs an original layout and entity handles.")
            entities = [drawing.entitydb.get(handle.upper()) for handle in ids]
            owner = drawing.layout(anchor).layout_key
            if any(entity is None or entity.dxf.owner != owner for entity in entities):
                raise ValueError(f"DXF layout {anchor!r} has no matching evidence entity handles.")
            ids = tuple(sorted({entity.dxf.handle for entity in entities}))
            box = dxf_bbox.extents(entities)
            if box.has_data:
                bbox = [box.extmin.x, box.extmin.y, box.extmax.x, box.extmax.y]
        else:
            from PIL import Image

            anchor = None
            if ref.get("coordinate_frame") != "image_px" or bbox is None:
                raise ValueError("Image evidence needs an original pixel box.")
            with Image.open(path) as image:
                if not contains([0, 0, image.width, image.height], bbox):
                    raise ValueError("Evidence box is outside the original image.")
        resolved = {"sha256": digest, "anchor": anchor, "bbox": bbox, "ids": ids}
        if sections is not None:
            resolved["stroke_sections"] = sections
        return resolved


def same_location(first, second):
    if (first["sha256"], first["anchor"]) != (second["sha256"], second["anchor"]):
        return False
    left, right = set(first["ids"]), set(second["ids"])
    if (left & right or {item[0] for item in left if isinstance(item, tuple)} & right
            or left & {item[0] for item in right if isinstance(item, tuple)}):
        return True
    a, b = first["bbox"], second["bbox"]
    return a is not None and b is not None and all(abs(x - y) <= 0.01 for x, y in zip(a, b))


def independent_device_location(printed, device):
    if (printed["sha256"], printed["anchor"]) != (device["sha256"], device["anchor"]):
        return True
    return not (same_location(printed, device) or
                (printed["bbox"] and device["bbox"] and overlap(printed["bbox"], device["bbox"])))
