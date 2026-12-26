"""Locate nested hatch symbols directly in the PDF drawing commands."""

from collections import defaultdict


def hatched_symbols(drawings, matrix):
    """A repeated frame encloses a cross hatch, inset border and square opening."""
    frames = defaultdict(list)
    for index, path in enumerate(drawings):
        if path["type"] == "s" and len(path["items"]) == 1 and path["items"][0][0] in ("re", "qu"):
            frames[tuple(round(x, 2) for x in path["rect"])].append(index)
    for bounds, indices in frames.items():
        if len(indices) < 2:
            continue
        for start in indices:
            outer = drawings[start]["rect"]
            short = min(outer.width, outer.height)
            slopes = [0, 0]
            end = start + 1
            while end < len(drawings):
                path = drawings[end]
                if path["type"] != "s" or len(path["items"]) != 1 or path["items"][0][0] != "l":
                    break
                _, a, b = path["items"][0]
                dx, dy = b[0] - a[0], b[1] - a[1]
                if path["rect"] in outer and .8 * abs(dx) <= abs(dy) <= 1.2 * abs(dx) and dx:
                    slopes[int(dx * dy > 0)] += 1
                end += 1
            if min(slopes) < 8 or end + 1 >= len(drawings):
                continue
            inset, opening = drawings[end:end + 2]
            inner, hole = inset["rect"], opening["rect"]
            if (inset["type"] == "s" and inset["items"][0][0] in ("qu", "re")
                    and inner in outer and all(0 < abs(a - b) < .05 * short for a, b in zip(inner, bounds))
                    and opening["type"] == "fs" and hole in inner
                    and .5 * short < hole.width < .9 * short and abs(hole.width - hole.height) < .05 * short):
                frame_seqnos = [drawings[i]["seqno"] for i in indices]
                yield dict(frame_seqnos=frame_seqnos, seqnos=[*frame_seqnos, inset["seqno"], opening["seqno"]],
                           bbox=list(outer * matrix), inset=list(inner * matrix))
                break
