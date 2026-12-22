"""Isolate outlined PDF string IDs and group repeated glyph shapes for review."""
from typing import Any

from bisect import bisect_left, bisect_right
from collections import defaultdict
import hashlib
from statistics import median

from PIL import Image, ImageChops, ImageDraw


def cubic_points(start, control_a, control_b, end):
    return [[(1 - t)**3 * a + 3 * (1 - t)**2 * t * b + 3 * (1 - t) * t**2 * c + t**3 * d
             for a, b, c, d in zip(start, control_a, control_b, end)] for t in (i / 12 for i in range(13))]


def glyph_mask(path, *, allow_curves=False, scale=1):
    x0, y0, x1, y1 = path["bbox_pt"]
    def pixel(point):
        return (round((point[0] - x0) / (x1 - x0) * 28 * scale) + scale,
                round((point[1] - y0) / (y1 - y0) * 36 * scale) + scale)

    mask = Image.new("1", (32 * scale, 40 * scale))
    contour: list[Any] = []

    def paint(points):
        nonlocal mask
        if len(points) < 3:
            return
        filled = Image.new("1", mask.size)
        ImageDraw.Draw(filled).polygon(points, fill=1)
        mask = ImageChops.logical_xor(mask, filled)

    for op, *items in path["items"]:
        if op == "l" or (op == "c" and allow_curves):
            segment = items if op == "l" else cubic_points(*items)
            points = list(map(pixel, segment))
            start = points[0]
            if contour and contour[-1] != start:
                paint(contour)
                contour.clear()
            if not contour:
                contour.append(start)
            contour.extend(points[1:])
        elif op in ("qu", "re"):
            paint(contour)
            contour.clear()
            if op == "qu":
                corners = items
            else:
                ax, ay, bx, by = items[0]
                corners = [(ax, ay), (bx, ay), (bx, by), (ax, by)]
            paint(list(map(pixel, corners)))
        else:
            return None
    paint(contour)
    if scale > 1:
        # Adjacent counters in small serif glyphs can merge when rounded directly to 32x40.
        mask = mask.convert("L").resize((32, 40), Image.Resampling.BOX).point(lambda v: 255 if v >= 90 else 0, "1")
    return mask if mask.getbbox() else None


def outlined_text_runs(paths, config, bounds, fills):
    """Group adjacent filled glyphs using their lower edge and horizontal spacing."""
    left, top, right, bottom = bounds
    min_height, max_height = config["glyph_height_pt"]
    baseline = config["baseline_tolerance_pt"]
    gap_limit = config["character_gap_pt"]
    glyphs = []
    for path in paths:
        a, b, c, d = path["bbox_pt"]
        fill = tuple(path["fill"] or ())
        if (path["type"] in ("f", "fs") and fill in fills
                and left <= a < c <= right and top <= b < d <= bottom
                and min_height <= d - b <= max_height and c - a <= max_height * 1.6):
            glyphs.append((fill, d, a, path))

    rows: list[Any] = []
    for fill, baseline_y, _, path in sorted(glyphs, key=lambda glyph: glyph[:3]):
        if not rows or fill != rows[-1][0] or baseline_y - rows[-1][1] > baseline:
            rows.append((fill, baseline_y, []))
        rows[-1][2].append(path)

    for _, _, paths_in_row in rows:
        run: list[Any] = []
        for path in sorted(paths_in_row, key=lambda p: p["bbox_pt"][0]):
            if run and abs(path["bbox_pt"][0] - run[-1]["bbox_pt"][2]) > gap_limit:
                if len(run) > 1:
                    yield run
                run = []
            run.append(path)
        if len(run) > 1:
            yield run


def short_dash_config(config):
    return (config.get("style") == "dash" and config.get("prefix_glyphs", 3) == 3
            and not config.get("suffix_glyphs") and not config.get("id_pattern")
            and config.get("serial_glyphs", [1, 2]) == [1, 2])


def _adjacent_ink(left, right, height):
    a, b, c, d = left["bbox_pt"]
    x, y, u, v = right["bbox_pt"]
    return (left["type"] == right["type"] == "f" and left["fill"] == right["fill"]
            and a < c and x < u and -.03 * height <= x - c <= .5 * height
            and abs(b + d - y - v) <= .5 * height)


def short_dash_run(paths, i):
    """Read the entire span around a separator, including any extra prefix or suffix ink."""
    dash = paths[i]
    if i < 3 or i + 1 >= len(paths) or dash["type"] != "f" or len(dash["items"]) != 4:
        return
    x, y, u, v = dash["bbox_pt"]
    if not 0 < 3 * (v - y) <= u - x:
        return
    _, top, _, bottom = paths[i - 1]["bbox_pt"]
    height = bottom - top
    if not .2 * height <= u - x <= height:
        return
    start, end = i - 3, i + 2
    if end < len(paths) and _adjacent_ink(paths[end - 1], paths[end], height):
        end += 1
    if ((start and _adjacent_ink(paths[start - 1], paths[start], height))
            or (end < len(paths) and _adjacent_ink(paths[end - 1], paths[end], height))):
        return
    run = paths[start:end]
    if not all(_adjacent_ink(a, b, height) for a, b in zip(run, run[1:])):
        return
    for path in run:
        a, b, c, d = path["bbox_pt"]
        if path is not dash and not (.8 * height <= d - b <= 1.2 * height and c - a <= 1.3 * height):
            return
    return run


def glyph_runs(paths, config, bounds, fills):
    min_x, min_y, max_x, max_y = bounds
    min_width, max_width = config["dash_width_pt"]
    min_height, max_height = config["glyph_height_pt"]
    prefix = config.get("prefix_glyphs", 3)
    serial_min, serial_max = config.get("serial_glyphs", [1, 2])
    size_slack = 0.1

    def neighbor(path, dash, left, anchor_fraction):
        x0, y0, x1, y1 = path["bbox_pt"]
        a, b, c, d = dash["bbox_pt"]
        gap = a - x1 if left else x0 - c
        reach = a - x0 if left else x1 - c
        glyph_anchor = y0 + anchor_fraction * (y1 - y0)
        dash_anchor = b + anchor_fraction * (d - b)
        return (path["type"] == "f" and path["fill"] == dash["fill"]
                and min_height <= y1 - y0 <= max_height and x1 > x0
                and -size_slack <= gap and reach <= config["reach_pt"]
                and abs(glyph_anchor - dash_anchor) <= config["baseline_tolerance_pt"])

    for i, dash in enumerate(paths):
        if (dash["type"] != "f" or tuple(dash["fill"] or ()) not in fills
                or len(dash["items"]) != 4):
            continue
        x0, y0, x1, y1 = dash["bbox_pt"]
        if not (min_x <= x0 < x1 <= max_x and min_y <= y0 < y1 <= max_y
                and min_width <= x1 - x0 <= max_width and y1 - y0 <= config["dash_max_height_pt"]):
            continue
        before = paths[max(0, i - prefix):i]
        if len(before) != prefix:
            continue
        # Keep the historical top-aligned match. Apply the center match to an entire run.
        for anchor_fraction in (0, .5):
            if not all(neighbor(p, dash, True, anchor_fraction) for p in before):
                continue
            after = []
            for path in paths[i + 1:i + 1 + serial_max]:
                if not neighbor(path, dash, False, anchor_fraction):
                    break
                after.append(path)
            if len(after) < serial_min:
                continue
            suffix = []
            start = i + 1 + len(after)
            for path in paths[start:start + config.get("suffix_glyphs", 0)]:
                if not neighbor(path, dash, False, anchor_fraction):
                    break
                suffix.append(path)
            run = [*before, dash, *after, *suffix]
            if short_dash_config(config) and run != short_dash_run(paths, i):
                break
            yield run
            break


def _fragment_slots(parts, fragment_gap):
    slots: list[Any] = []
    for path in parts:
        a, b, c, d = path["bbox_pt"]
        if not slots or a > slots[-1][2] + fragment_gap:
            slots.append([a, b, c, d, [path]])
        else:
            old = slots[-1]
            old[1:4] = min(b, old[1]), max(c, old[2]), max(d, old[3])
            old[4].append(path)
    return slots


def _ink_lines(paths):
    """Collect same-colour ink in drawing order before merging overlapping glyph fragments."""
    parts: list[Any] = []
    extent = None
    top = right = bottom = 0
    for path in paths:
        if path["type"] != "fs" and not (path["type"] == "f" and len(path["items"]) >= 4):
            continue
        a, b, c, d = path["bbox_pt"]
        if a >= c or b >= d:
            continue
        if extent:
            top, right, bottom = extent
            height = max(bottom - top, d - b)
            last = parts[-1]
            if (path["fill"] != last["fill"] or path["seqno"] - last["seqno"] > 4
                    or b > bottom + height / 4 or d < top - height / 4
                    or a > right + .75 * height or c < right - height):
                yield parts
                parts = []
        extent = (min(top, b), max(right, c), max(bottom, d)) if parts else (b, c, d)
        parts.append(path)
    if parts:
        yield parts


def counted_runs(paths):
    # The shortest complete form, 1#AB1-1(1块), has eleven glyphs.
    for parts in _ink_lines(paths):
        if len(parts) < 11:
            continue
        slots = _fragment_slots(sorted(parts, key=lambda p: p["bbox_pt"][0]), .001)
        if len(slots) >= 11 and any(c - a >= 3 * (d - b) for a, b, c, d, _ in slots):
            yield slots


def stroked_glyph_runs(paths, config, bounds):
    """Find short stroke glyphs on either side of a short horizontal separator."""
    colors = {tuple(color) for color in config["strokes"]}
    pen_low, pen_high = config["stroke_width_range"]
    min_height, max_height = config["glyph_height_pt"]
    min_dash, max_dash = config["dash_width_pt"]
    reach = config["reach_pt"]
    baseline = config["baseline_tolerance_pt"]
    fragment_gap = config.get("fragment_gap_pt", 0.03)
    max_gap = config.get("character_gap_pt", max_height * .65)
    prefix = config.get("prefix_glyphs", 3)
    prefix_min, prefix_max = prefix if isinstance(prefix, list) else (prefix, prefix)
    serial_low, serial_high = config.get("serial_glyphs", [1, 2])
    suffix = config.get("suffix_glyphs", 0)
    left, top, right, bottom = bounds
    strokes = []
    for path in paths:
        if (path["type"] not in ("s", "fs") or tuple(path["stroke"] or ()) not in colors
                or not pen_low <= path["width_pt"] <= pen_high):
            continue
        a, b, c, d = path["bbox_pt"]
        if left <= a <= c <= right and top <= b <= d <= bottom and c - a <= max_height * 1.6 and d - b <= max_height:
            strokes.append(path)
    strokes.sort(key=lambda path: path["bbox_pt"][0])
    starts = [path["bbox_pt"][0] for path in strokes]

    def group(parts, dash_y):
        slots = _fragment_slots(parts, fragment_gap)
        return [slot for slot in slots if min_height <= slot[3] - slot[1] <= max_height
                and abs((slot[1] + slot[3]) / 2 - dash_y) <= baseline]

    for dash in strokes:
        a, b, c, d = dash["bbox_pt"]
        # A thin separator may be drawn as a stroked line or as the outline of a filled bar.
        if ((dash["type"] == "s" and
             (len(dash["items"]) != 1 or dash["items"][0][0] not in ("l", "qu", "re")))
                or not min_dash <= c - a <= max_dash or d - b > config["dash_max_height_pt"]):
            continue
        y = (b + d) / 2
        nearby = [
            p for p in strokes[bisect_left(starts, a - reach):bisect_right(starts, c + reach)]
            if p is not dash and p["stroke"] == dash["stroke"]
            and y - max_height / 2 - baseline <= p["bbox_pt"][1] <= p["bbox_pt"][3] <= y + max_height / 2 + baseline
        ]
        before = group([p for p in nearby if p["bbox_pt"][2] <= a + fragment_gap], y)[-prefix_max:]
        after = group([p for p in nearby if p["bbox_pt"][0] >= c - fragment_gap], y)[:serial_high + suffix]
        anchor = [a, b, c, d, [dash]]
        while before and any(second[0] - first[2] > max_gap
                             for first, second in zip(before, [*before[1:], anchor])):
            before.pop(0)
        if len(before) < prefix_min or len(after) < serial_low + suffix:
            continue
        ordered = [*before, anchor, *after]
        if all(second[0] - first[2] <= max_gap for first, second in zip(ordered, ordered[1:])):
            yield [slot[4] for slot in ordered], dash["seqno"]


def record_stroked_glyph(parts, page, atlas, tolerance):
    boxes = [path["bbox_pt"] for path in parts]
    min_x, min_y = min(b[0] for b in boxes), min(b[1] for b in boxes)
    width, height = max(b[2] for b in boxes) - min_x, max(b[3] for b in boxes) - min_y
    pen = max(max(path["width_pt"] for path in parts), 0.01)
    # Line glyphs, such as a dash, may have a zero-height geometric bounding box.
    width, height = max(width, pen), max(height, pen)
    mask = Image.new("1", (32, 40))
    painter = ImageDraw.Draw(mask)

    def pixels(points):
        return [(round((x - min_x) / width * 28) + 1, round((y - min_y) / height * 36) + 1)
                for x, y in points]

    for path in parts:
        for op, *args in path["items"]:
            if op == "l":
                points = args
            elif op == "c":
                points = cubic_points(*args)
            elif op == "re":
                x, y, u, v = args[0]
                points = [(x, y), (u, y), (u, v), (x, v), (x, y)]
            elif op == "qu":
                points = [*args, args[0]]
            else:
                return None
            painter.line(pixels(points), fill=1, width=2)
    return classify_mask(mask, width / height, page, {"seqno": parts[0]["seqno"]}, atlas, tolerance, 0.22)


def fragmented_dash_candidates(paths, bounds, page):
    """Measure separator width and character pitch from repeated three-bar patterns."""
    xmin, ymin, xmax, ymax = bounds
    bars = []
    for path in paths:
        if path["type"] != "f" or len(path["items"]) != 4 or not path["fill"]:
            continue
        x, y, u, v = path["bbox_pt"]
        if xmin <= x < u <= xmax and ymin <= y < v <= ymax and u - x >= 3 * (v - y):
            bars.append(path)

    groups = defaultdict(list)
    for index, first in enumerate(bars):
        x, y, u, v = first["bbox_pt"]
        width = u - x
        nearby = []
        for bar in bars[index + 1:index + 7]:
            a, b, c, d = bar["bbox_pt"]
            if (bar["fill"] == first["fill"] and bar["seqno"] - first["seqno"] < 170
                    and abs((y + v) - (b + d)) <= max(v - y, d - b)
                    and .75 * width <= c - a <= 1.25 * width and a > x):
                nearby.append(bar)
        matches = []
        for offset, second in enumerate(nearby):
            gap = second["bbox_pt"][0] - x
            if second["seqno"] - first["seqno"] >= 60 or not 2 * width <= gap <= 12 * width:
                continue
            for third in nearby[offset + 1:]:
                span = third["bbox_pt"][0] - x
                if third["seqno"] - second["seqno"] < 110 and abs(span - 3 * gap) <= .12 * gap:
                    matches.append((span / 9, second, third))
        if len(matches) != 1:
            continue
        pitch, second, third = matches[0]
        groups[tuple(first["fill"]), round(pitch, 1)].append((pitch, (first, second, third)))

    candidates = []
    for (fill, _), samples in sorted(groups.items(), key=lambda entry: -len(entry[1]))[:8]:
        boxes = [bar["bbox_pt"] for _, bars in samples for bar in bars]
        widths = [u - x for x, _, u, _ in boxes]
        _, example = samples[0]
        example_boxes = [bar["bbox_pt"] for bar in example]
        candidates.append({"fill": fill, "count": len(samples),
                           "pitch_pt": round(median(pitch for pitch, _ in samples), 3),
                           "dash_width_pt": [round(min(widths), 3), round(max(widths), 3)],
                           "dash_max_height_pt": round(max(v - y for _, y, _, v in boxes), 3),
                           "example": {"page": page, "bbox": [example_boxes[0][0], min(b[1] for b in example_boxes),
                                                              example_boxes[-1][2], max(b[3] for b in example_boxes)],
                                       "seqnos": [bar["seqno"] for bar in example]}})
    return candidates


def fragmented_runs(paths, config, bounds, fills):
    min_x, min_y, max_x, max_y = bounds
    width, max_width = config["dash_width_pt"]
    pitch = config["pitch_pt"]
    height = config["glyph_height_pt"]
    y_delta = config["dash_baseline_tolerance_pt"]
    anchors = []
    filled = []
    for path in paths:
        if path["type"] not in ("f", "fs") or tuple(path["fill"] or ()) not in fills:
            continue
        a, b, c, d = path["bbox_pt"]
        filled.append(path)
        if (path["type"] == "f" and len(path["items"]) == 4
                and min_x < a < c < max_x and min_y < b < d < max_y
                and width <= c - a <= max_width and d - b <= config["dash_max_height_pt"]):
            anchors.append((path["seqno"], a, (b + d) / 2))
    seqnos = [path["seqno"] for path in filled]
    base = (width + max_width) / 4
    centers = [base + (slot - 4) * pitch for slot in range(16)]
    seen: set[Any] = set()
    for i, (first, x, y) in enumerate(anchors):
        if first in seen:
            continue
        seconds = [(s, xx, yy) for s, xx, yy in anchors[i + 1:i + 5]
                   if abs(xx - x - 3 * pitch) <= pitch * 0.16 and abs(yy - y) <= y_delta and s - first < 60]
        if len(seconds) != 1:
            continue
        second, x2, y2 = seconds[0]
        thirds = [(s, xx, yy) for s, xx, yy in anchors[i + 2:i + 7]
                  if abs(xx - x2 - 6 * pitch) <= pitch * 0.22 and abs(yy - y2) <= y_delta and s - second < 110]
        if len(thirds) != 1:
            continue
        third, _, _ = thirds[0]
        bins: Any = [[] for _ in centers]
        for path in filled[bisect_left(seqnos, first - 30):bisect_right(seqnos, third + 22)]:
            a, b, c, d = path["bbox_pt"]
            center = (a + c) / 2 - x
            if (not x - pitch * 4.4 < a < c < x + pitch * 12.4
                    or not y - height * 0.58 < b <= d < y + height * 0.60
                    or not 0 < c - a < pitch * 1.36 or not 0 < d - b < height * 1.24):
                continue
            slot = min(range(len(centers)), key=lambda j: abs(centers[j] - center))
            bins[slot].append(path)
        if bins[4] and bins[7] and bins[13]:
            seen.update((first, second, third))
            yield bins, first


def record_glyph(path, page, atlas, tolerance, *, allow_curves=False):
    mask = glyph_mask(path, allow_curves=allow_curves)
    if mask is None:
        return None
    x0, y0, x1, y1 = path["bbox_pt"]
    location = {"seqno": path["seqno"]} if "seqno" in path else {"bbox": path["bbox_pt"]}
    return classify_mask(mask, (x1 - x0) / (y1 - y0), page, location, atlas, tolerance, 0.25)


def fragment_mask(parts, *, allow_curves=False):
    boxes = [p["bbox_pt"] for p in parts]
    ax, ay = min(b[0] for b in boxes), min(b[1] for b in boxes)
    bx, by = max(b[2] for b in boxes), max(b[3] for b in boxes)
    canvas = Image.new("1", (32, 40))
    for part in parts:
        mask = glyph_mask(part, allow_curves=allow_curves)
        if mask is None:
            return None, None
        x, y, u, v = part["bbox_pt"]
        left, top = round((x - ax) / (bx - ax) * 28), round((y - ay) / (by - ay) * 36)
        right, bottom = round((u - ax) / (bx - ax) * 28) + 1, round((v - ay) / (by - ay) * 36) + 1
        crop = mask.crop((1, 1, 30, 38)).resize((right - left, bottom - top))
        canvas.paste(crop, (left + 1, top + 1), crop)
    return canvas, (bx - ax) / (by - ay)


def record_fragments(parts, page, atlas, tolerance):
    if not parts:
        return None
    canvas, aspect = fragment_mask(parts)
    if canvas is None:
        return None
    return classify_mask(canvas, aspect, page, {"seqno": parts[0]["seqno"]}, atlas, tolerance, 0.22)


def classify_mask(mask, aspect, page, location, atlas, tolerance, aspect_slack):
    bits = int.from_bytes(mask.tobytes(), "big")
    if not bits:
        return None
    best = None
    best_distance = tolerance
    for entry in atlas:
        if abs(entry["aspect"] - aspect) > aspect_slack:
            continue
        sample = entry["bits"]
        distance = (bits ^ sample).bit_count() / (bits | sample).bit_count()
        if distance <= best_distance:
            best, best_distance = entry, distance
    if best is None:
        digest = hashlib.sha1(mask.tobytes() + f"{aspect:.3f}".encode("ascii")).hexdigest()
        identifier = "G" + digest[:8]
        taken = {entry["id"] for entry in atlas}
        suffix = 2
        while identifier in taken:
            identifier = f"G{digest[:8]}-{suffix}"
            suffix += 1
        best = {"id": identifier, "mask": mask, "bits": bits, "aspect": aspect,
                "page": page, **location, "uses": 0, "max_distance": 0}
        atlas.append(best)
    best["max_distance"] = max(best["max_distance"], best_distance if best["uses"] else 0)
    best["uses"] += 1
    return best["id"]


DASH_CHARS = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"
DASH_TO_HYPHEN = str.maketrans({char: "-" for char in DASH_CHARS})


def normalize_glyph_char(char):
    """Use the ASCII hyphen for all typographic dash shapes in labels."""
    return char.translate(DASH_TO_HYPHEN)


def glyph_text(glyphs, glyph_map):
    return "".join(normalize_glyph_char(glyph_map.get(glyph, "?")) for glyph in glyphs)


def write_atlas(atlas, path):
    columns = 6
    tile_width, tile_height = 106, 122
    rows = max(1, (len(atlas) + columns - 1) // columns)
    sheet = Image.new("L", (columns * tile_width, rows * tile_height), 255)
    draw = ImageDraw.Draw(sheet)
    for i, entry in enumerate(atlas):
        x, y = (i % columns) * tile_width, (i // columns) * tile_height
        ink = entry["mask"]
        aspect = entry["aspect"]
        width = min(80, max(1, round(80 * aspect)))
        height = min(80, max(1, round(80 / aspect)))
        glyph = ImageChops.invert(ink.convert("L")).resize((width, height), Image.Resampling.NEAREST)
        sheet.paste(glyph, (x + (tile_width - width) // 2, y + 5 + (80 - height) // 2))
        draw.text((x + 12, y + 88), f'{entry["id"]}  x{entry["uses"]}', fill=0)
        location = entry["seqno"] if "seqno" in entry else ", ".join(f"{v:.0f}" for v in entry["bbox"][:2])
        draw.text((x + 12, y + 102), f'P{entry["page"]} / {location}', fill=0)
    sheet.save(path)
    if rows <= 8:
        return [path.name]
    pages = []
    for row in range(0, rows, 8):
        first, last = row * columns + 1, min((row + 8) * columns, len(atlas))
        page = path.with_name(f"{path.stem}-{first:03d}-{last:03d}.png")
        sheet.crop((0, row * tile_height, sheet.width, min(row + 8, rows) * tile_height)).save(page)
        pages.append(page.name)
    return pages
