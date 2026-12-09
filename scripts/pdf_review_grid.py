"""Generate reviewable row and cell locations from ruled PDF table regions."""

from itertools import pairwise

from inspect_source import source_info


def line_centers(image, axis, coverage):
    from PIL import Image

    size = (1, image.height) if axis == "y" else (image.width, 1)
    projection = image.resize(size, Image.Resampling.BOX)
    found, start = [], None
    for index, value in enumerate(projection.tobytes()):
        if value >= 255 * coverage:
            if start is None:
                start = index
        elif start is not None:
            found.append((start + index) / 2)
            start = None
    if start is not None:
        found.append((start + max(size)) / 2)
    return found


def grid_candidates(source, specs, out_dir, pdf_rect):
    import pymupdf
    from PIL import Image, ImageDraw

    identity = source_info(source.resolve())
    name_ids = set()
    out_dir.mkdir(parents=True, exist_ok=True)
    blocks = []
    with pymupdf.open(source) as document:
        for spec in specs:
            block_id, page = spec["id"], spec["page"]
            if not isinstance(block_id, str) or not block_id or block_id in name_ids:
                raise ValueError("Grid blocks need distinct nonempty IDs.")
            name_ids.add(block_id)
            bounds = spec["bbox"]
            rect = pdf_rect(document, page, bounds)
            scale = spec.get("scale", 4)
            coverage = spec.get("line_coverage", .5)
            if scale <= 0 or not 0 < coverage <= 1:
                raise ValueError("Grid scale and line coverage must be positive, with coverage at most one.")
            pix = document[page - 1].get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=rect,
                                                colorspace=pymupdf.csGRAY, alpha=False)
            image = Image.frombytes("L", (pix.width, pix.height), pix.samples)
            dark = image.point(lambda value: 255 if value < 150 else 0)
            x_edges = spec.get("x_edges")
            if x_edges is None:
                x_edges = [(pix.x + x) / scale for x in line_centers(dark, "x", coverage)]
            y_edges = spec.get("y_edges")
            if y_edges is None:
                left, right = spec.get("row_scan_x_pt", (rect.x0, rect.x1))
                if not rect.x0 <= left < right <= rect.x1:
                    raise ValueError(f"{block_id}: row_scan_x_pt must be within the table.")
                row_band = dark.crop((round(left * scale - pix.x), 0, round(right * scale - pix.x), pix.height))
                if row_band.width == 0:
                    raise ValueError(f"{block_id}: row_scan_x_pt is narrower than a rendered pixel.")
                y_edges = [(pix.y + y) / scale for y in line_centers(row_band, "y", coverage)]
            for edges, lower, upper in ((x_edges, rect.x0, rect.x1), (y_edges, rect.y0, rect.y1)):
                if not all(lower <= a < b <= upper for a, b in pairwise(edges)):
                    raise ValueError(f"{block_id}: manual or detected grid edges must increase inside the table box.")
            columns = spec["columns"]
            if any(type(index) is not int or index < 0 for index in columns.values()):
                raise ValueError(f"{block_id}: columns need zero-based indices.")
            expected_rows = spec.get("expected_rows")
            usable = (len(x_edges) >= 2 and len(y_edges) >= 2
                      and all(index + 1 < len(x_edges) for index in columns.values())
                      and (expected_rows is None or len(y_edges) - 1 == expected_rows))
            rows = []
            marked = image.convert("RGB")
            draw = ImageDraw.Draw(marked)
            for x in x_edges:
                x_px = x * scale - pix.x
                draw.line((x_px, 0, x_px, pix.height), fill="#2b69a8")
            for y in y_edges:
                y_px = y * scale - pix.y
                draw.line((0, y_px, pix.width, y_px), fill="#2b69a8")
            if usable:
                for number, (y0, y1) in enumerate(pairwise(y_edges), 1):
                    cells = {field: [x_edges[index], y0, x_edges[index + 1], y1]
                             for field, index in columns.items()}
                    rows.append({"row": number, "bbox": [x_edges[0], y0, x_edges[-1], y1], "cells": cells})
                    draw.text((3, y0 * scale - pix.y + 2), str(number), fill="#c30028", stroke_width=1,
                              stroke_fill="white")
            preview = out_dir / f"table-{len(blocks) + 1:03d}.png"
            with preview.open("xb") as stream:
                marked.save(stream, "PNG")
            blocks.append({"id": block_id, "page": page, "block_bbox": bounds,
                           "status": "review_candidates" if usable else "review_grid",
                           "x_edges": x_edges, "y_edges": y_edges, "preview": str(preview), "rows": rows})
    return {"source": identity, "blocks": blocks}


def locate_grid_rows(source, grid, readings):
    if source_info(source.resolve())["sha256"] != grid["source"]["sha256"]:
        raise ValueError("Grid candidates refer to a different original.")
    blocks = {block["id"]: block for block in grid["blocks"]}
    located = []
    for reading in readings:
        block = blocks[reading["block"]]
        row = next((row for row in block["rows"] if row["row"] == reading["row"]), None)
        if row is None:
            raise ValueError(f"{reading['block']}: no usable grid row {reading['row']}.")
        cells = {**row["cells"], **reading.get("cells", {})}
        located.append({**reading, "page": block["page"], "block_bbox": block["block_bbox"], "bbox": row["bbox"],
                        "cells": {field: cells[field] for field in cells if reading.get(field) is not None}})
    return located
