"""Resolve drawing identities using direct identifiers and evidence of closed coverage."""
from collections import Counter
import re
import unicodedata

from .drawing import uid


def _key(value):
    return unicodedata.normalize("NFKC", value or "").strip().upper()


def _identifier(value):
    text = _key(value)
    match = re.fullmatch(r"(?:INV[- ]?|逆变器)?(\d+)(?:[号#]逆变器)?(?:\([^()]*\))?", text)
    return f"INV{int(match[1])}" if match else text


def inverter_choices(drawings, devices):
    choices = {}
    direct = {}
    for drawing in drawings:
        key = drawing["uid"]
        names = {_key(drawing.get(k)) for k in ("original_code", "name", "sn")} - {""}
        serial = {d["id"] for d in devices if _key(d.get("sn")) in names}
        codes = {_identifier(n) for n in names}
        identifiers = {d["id"] for d in devices if _identifier(d.get("name")) in codes}
        model = _key(drawing.get("model"))
        compatible = {d["id"] for d in devices if not model or not d.get("model") or _key(d["model"]) == model}
        choices[key] = serial or identifiers or compatible
        if (serial or identifiers) and len(choices[key]) == 1:
            direct[key] = next(iter(choices[key]))
    counts = Counter(direct.values())
    fixed = {key: value for key, value in direct.items() if counts[value] == 1}
    for key in choices.keys() - fixed.keys():
        choices[key] -= set(fixed.values())
    return choices, fixed


def _perfect_edges(choices):
    """One perfect matching plus alternating cycles gives every feasible pair."""
    owners: dict[str, str] = {}

    def augment(node, seen):
        for target in sorted(choices[node] - seen):
            seen.add(target)
            if target not in owners or augment(owners[target], seen):
                owners[target] = node
                return True
        return False

    for node in sorted(choices):
        if not augment(node, set()):
            return None

    reachable = {}
    for node in choices:
        reached = {node}
        pending = [node]
        while pending:
            current = pending.pop()
            for target in choices[current]:
                owner = owners[target]
                if owner not in reached:
                    reached.add(owner)
                    pending.append(owner)
        reachable[node] = reached
    return {node: {target for target in targets if node in reachable[owners[target]]}
            for node, targets in choices.items()}


def resolve_scopes(kind, choices, fixed, scopes, device_ids, groups, conflicts):
    """Restrict only explicitly closed, disjoint scopes. A complete matching alone proves no closure."""
    used_drawings: set[str] = set()
    used_devices: set[str] = set()
    for scope in scopes:
        left = set(scope["drawing_uids"])
        right = set(scope["device_ids"])
        if (not left or not left <= choices.keys() or not right <= device_ids
                or left & used_drawings or right & used_devices
                or len(left) != len(scope["drawing_uids"]) or len(right) != len(scope["device_ids"])):
            raise ValueError(f"Invalid or overlapping {kind} scope")
        used_drawings.update(left)
        used_devices.update(right)
        restricted = {node: choices[node] & right for node in left}
        feasible = _perfect_edges(restricted) if len(left) == len(right) else None
        if not feasible or any(value in right for node, value in fixed.items() if node not in left):
            conflicts.append({"kind": kind, "scope": scope, "reason": "no_perfect_matching"})
            continue
        choices.update(feasible)
        for node in choices.keys() - left:
            choices[node] -= right
        pending = set()
        for node, targets in feasible.items():
            if len(targets) == 1:
                fixed[node] = next(iter(targets))
            else:
                pending.add(node)
        while pending:
            members = {min(pending)}
            candidates: set[str] = set()
            while True:
                for node in members:
                    candidates.update(choices[node])
                connected = {node for node in pending if choices[node] & candidates}
                if connected == members:
                    break
                members = connected
            pending -= members
            groups.append(dict(
                id=uid("group", kind, sorted(members), sorted(candidates)), kind=kind,
                set_status="confirmed", member_status="unresolved", drawing_uids=sorted(members),
                candidates_by_device={target: sorted(n for n in members if target in choices[n])
                                      for target in sorted(candidates)},
                evidence_refs=scope["evidence_uids"], basis=scope["basis"],
            ))
