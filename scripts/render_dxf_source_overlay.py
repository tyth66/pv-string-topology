#!/usr/bin/env python3
"""Overlay compiled module outlines and traced routes on a DXF layout."""

import argparse
import json
from pathlib import Path
import sys

from inspect_source import source_info


def manifest_bounds(manifest):
    source = manifest.get("source", {})
    crop = source.get("crop_xy")
    if isinstance(crop, list) and len(crop) == 4:
        return [float(value) for value in crop]
    regions = source.get("regions") or []
    boxes = [region.get("bounds") for region in regions if isinstance(region.get("bounds"), list)]
    if boxes:
        return [min(box[0] for box in boxes), min(box[1] for box in boxes),
                max(box[2] for box in boxes), max(box[3] for box in boxes)]
    points = [point for module in manifest["inventory"]["modules"] for point in module["polygon"]]
    if not points:
        raise ValueError("Manifest has no crop bounds or module geometry")
    return [min(point[0] for point in points), min(point[1] for point in points),
            max(point[0] for point in points), max(point[1] for point in points)]


def render(dxf, manifest, output, max_side=1800):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Polygon as MplPolygon

    source = manifest.get("source", {})
    recorded = source.get("sha256")
    actual = source_info(dxf)["sha256"]
    if recorded != actual:
        raise ValueError("The DXF must match the source SHA-256 recorded in the manifest")
    x0, y0, x1, y1 = manifest_bounds(manifest)
    width, height = x1 - x0, y1 - y0
    if width <= 0 or height <= 0:
        raise ValueError("Manifest bounds are empty")
    scale = max(width, height)
    fig_width = max(4.0, min(18.0, 12.0 * width / scale))
    fig_height = max(4.0, min(18.0, 12.0 * height / scale))
    dpi = max(60, min(240, max_side / max(fig_width, fig_height)))
    figure, axes = plt.subplots(figsize=(fig_width, fig_height), dpi=dpi)
    for module in manifest["inventory"]["modules"]:
        polygon = MplPolygon(module["polygon"], closed=True, fill=False,
                             edgecolor="#8aa0b4", linewidth=0.4)
        axes.add_patch(polygon)
    for route in manifest.get("routes", []):
        points = route.get("source_polyline_xy")
        if not points:
            continue
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        axes.plot(xs, ys, color="#d92b1f", linewidth=1.0)
        axes.plot(xs[0], ys[0], marker="o", color="#d92b1f", markersize=2.5)
        axes.text(xs[0], ys[0], route["string_id"], fontsize=3.5, color="#8c1d14")
    axes.set_xlim(x0, x1)
    axes.set_ylim(y0, y1)
    axes.set_aspect("equal")
    axes.set_axis_off()
    figure.tight_layout(pad=0.2)
    try:
        output.mkdir(parents=True)
    except FileExistsError as exc:
        raise ValueError("--out-dir must be a new directory") from exc
    path = output / "source-overlay.png"
    figure.savefig(path, dpi=dpi)
    plt.close(figure)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("drawing", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--max-side", type=int, default=1800)
    args = parser.parse_args()
    if args.max_side <= 0:
        parser.error("--max-side must be positive")
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    try:
        path = render(args.drawing, manifest, args.out_dir, args.max_side)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(path)


if __name__ == "__main__":
    sys.exit(main())
