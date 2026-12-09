#!/usr/bin/env python3
"""Overlay extracted outlines and the actual traced paths on the selected PDF sheets."""

import argparse
from collections import defaultdict
import json
from pathlib import Path

from PIL import Image, ImageDraw
import pymupdf

from inspect_source import source_info


def render(pdf, manifest, requested_pages, output, max_side, max_scale=4, *, label_boxes=False):
    def region_key(ref):
        return ref["page"], ref.get("region_id")

    regions = {region_key(item): item for item in manifest["source"]["regions"]}
    if requested_pages and not set(requested_pages) <= {number for number, _ in regions}:
        raise ValueError("Select pages recorded in the manifest source regions")
    if source_info(pdf)["sha256"] != manifest["source"]["sha256"]:
        raise ValueError("The PDF must match the source SHA-256 recorded in the manifest")
    polygons, routes, labels, gaps = (defaultdict(list) for _ in range(4))
    for module in manifest["inventory"]["modules"]:
        key = region_key(module["source_ref"])
        region = regions[key]
        offset, height = region["offset_x_pt"], region["page_height_pt"]
        polygons[key].append([(x - offset, height - y) for x, y in module["polygon"]])
    for route in manifest["routes"]:
        key = region_key(route["source_ref"])
        if "raster_trace" in route:
            for span in route["raster_trace"]["spans"]:
                routes[key].append(span["points_pt"])
                gaps[key].extend(gap["source_ref"]["bbox"] for gap in span["gaps"])
        else:
            routes[key].append(route["source_polyline_pt"])
    if label_boxes:
        for label in manifest["labels"]:
            ref = label["source_ref"]
            if ref.get("bbox"):
                labels[region_key(ref)].append(ref["bbox"])

    paths = []
    with pymupdf.open(pdf) as document:
        output.mkdir(parents=True)
        per_page = defaultdict(int)
        for key, region in regions.items():
            number, _ = key
            if requested_pages and number not in requested_pages:
                continue
            page = document[number - 1]
            clip = pymupdf.Rect(region["bounds_pt"]) & page.rect
            if clip.is_empty:
                raise ValueError(f"Page {number} has an empty plotting region")
            scale = min(max_side / max(clip.width, clip.height), max_scale)
            pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=clip, alpha=False)
            base = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples).convert("RGBA")
            ink = Image.new("RGBA", base.size)
            draw = ImageDraw.Draw(ink)

            def pixels(points):
                return [(round(x * scale - pixmap.x), round(y * scale - pixmap.y)) for x, y in points]

            for corners in polygons[key]:
                draw.polygon(pixels(corners), outline=(0, 155, 214, 115), width=1)
            for points in routes[key]:
                draw.line(pixels(points), fill=(225, 49, 22, 145), width=2)
            for x0, y0, x1, y1 in gaps[key]:
                draw.rectangle(pixels(((x0, y0), (x1, y1))), outline=(240, 160, 0, 250), width=2)
            for x0, y0, x1, y1 in labels[key]:
                draw.rectangle(pixels(((x0, y0), (x1, y1))), outline=(40, 60, 220, 210), width=1)

            if sum(n == number for n, _ in regions) > 1:
                per_page[number] += 1
                suffix = f"-region-{per_page[number]:02}"
            else:
                suffix = ""
            path = output / f"source-page-{number:02}{suffix}.png"
            Image.alpha_composite(base, ink).convert("RGB").save(path)
            paths.append(path)
    return paths


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("manifest", type=Path, help="Manifest produced by extract_pdf_strings.py build")
    parser.add_argument("--page", type=int, action="append", help="Selected source page, repeatable")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--max-side", type=int, default=1800)
    parser.add_argument("--max-scale", type=float, default=4)
    args = parser.parse_args()
    if args.max_side <= 0:
        parser.error("--max-side must be positive")
    if args.max_scale <= 0:
        parser.error("--max-scale must be positive")
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    try:
        for path in render(args.pdf, manifest, args.page, args.out_dir, args.max_side, args.max_scale):
            print(path)
    except FileExistsError:
        parser.error("--out-dir must be a new directory")
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
