"""Resolve a copied string-label column against distinct inverter blocks and wiring."""
from collections import Counter, defaultdict
import re

from pv_topology.extract.glyph.recognition import PLAN_LABEL


_LABEL = re.compile(r"([A-Z]+\d+)\s*(ZC\d+)")


def reconcile_duplicate(owner, ports, annotations):
    """Resolve a single repeated number only if the wiring independently identifies both inputs."""
    if len(ports) < 3:
        return []
    codes = [f"{owner}-{i:02d}" for i in range(1, len(ports) + 1)]
    mismatch = [i for i, ((code, _, _), expected) in enumerate(zip(ports, codes)) if code != expected]
    if len(mismatch) != 1 or set(annotations) != set(codes):
        return []
    index, = mismatch
    duplicate = ports[index][0]
    if duplicate not in codes or ports[index][1] == ports[codes.index(duplicate)][1]:
        return []
    for code, (_, mppt, count) in zip(codes, ports):
        readings = annotations[code]
        if not readings:
            return []
        for text, members in readings:
            match = PLAN_LABEL.fullmatch(text)
            if (not match or match[1] != code or "MPPT" + match[2] != mppt
                    or int(match[3]) != count or members != count):
                return []
    return codes


def copied_prefixes(blocks, labels):
    """A complete suffix set must have its own owner in both the table and the plan."""
    plans: dict[str, Counter[str]] = defaultdict(Counter)
    for code in labels:
        if match := _LABEL.fullmatch(code.upper()):
            plans[match[1]][match[2]] += 1
    result = {}
    for owner, rows in blocks.items():
        printed = [code for _, _, code in rows]
        if len(printed) < 2 or not all(printed):
            continue
        matches = [m for code in printed if (m := _LABEL.fullmatch(code.upper()))]
        if len(matches) != len(printed):
            continue
        groups = {item[1] for item in matches}
        if len(groups) != 1 or owner in groups:
            continue
        original = groups.pop()
        suffixes = Counter(item[2] for item in matches)
        # A complete copied column must also agree row by row with the original
        # port and MPPT positions. Equal suffix sets alone can conceal a permutation.
        if (max(suffixes.values()) != 1 or plans[owner] != suffixes or plans[original] != suffixes
                or blocks.get(original) != rows or len({port for _, port, _ in rows}) != len(rows)):
            continue
        result[owner] = {code: owner + match[2] for code, match in zip(printed, matches, strict=True)}
    return result
