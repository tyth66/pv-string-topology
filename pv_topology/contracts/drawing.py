"""Original drawing coordinates, observation identity and evidence for contract 2.0."""
from typing import Any

import hashlib
import json
from pathlib import Path

from shapely.geometry import Polygon, box


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def uid(kind, *identity):
    return kind + "_" + hashlib.sha256(encode(identity)).hexdigest()[:32]


def module_uid(unit_id, ref):
    """Keep the original observation identity through renames and geometry corrections."""
    return uid("module", unit_id, ref.get("entity_handles") or ref.get("seqnos"), ref["bbox"])


def assessment(confirmed, basis, refs, method="observed"):
    return dict(
        status="confirmed" if confirmed else "unresolved", method=method, basis=basis, evidence_uids=sorted(set(refs))
    )


def module_polygon(module, region, page_height):
    points = module["polygon"]
    if page_height is not None:
        points = [[x - region.get("offset_x_pt", 0), page_height - y] for x, y in points]
    return points[:-1] if points[0] == points[-1] else points


def transform_points(matrix, points):
    (a, c, x), (b, d, y), (g, h, i) = matrix
    result = []
    for px, py in points:
        w = g * px + h * py + i
        result.append([(a * px + c * py + x) / w, (b * px + d * py + y) / w])
    return result


def fit_controls(control, source_bounds):
    """Fit from independent correspondences and check the held-out point in target units."""
    import numpy as np

    source = np.asarray(control["source_points"], dtype=float)
    target = np.asarray(control["target_points"], dtype=float)
    tolerance = control["tolerance"]
    if source.shape != target.shape or source.ndim != 2 or source.shape[1] != 2:
        raise ValueError("Registration requires paired 2D points")
    if not (np.isfinite(source).all() and np.isfinite(target).all() and np.isfinite(tolerance) and tolerance >= 0):
        raise ValueError("Expected finite control points and nonnegative tolerance")
    model = control.get("type", "affine")
    if len(np.unique(source, axis=0)) != len(source) or len(np.unique(target, axis=0)) != len(target):
        return None
    if model == "affine":
        if len(source) < 4:
            return None
        design = np.column_stack([source[:-1], np.ones(len(source) - 1)])
        params, _, rank, _ = np.linalg.lstsq(design, target[:-1], rcond=None)
        if rank < 3:
            return None
        matrix = np.vstack([params.T, [0, 0, 1]])
    elif model == "projective":
        import cv2

        if len(source) < 5:
            return None
        matrix, _ = cv2.findHomography(source[:-1], target[:-1], 0)
        if matrix is None:
            return None
    else:
        raise ValueError("Expected affine or projective registration")
    if not np.isfinite(matrix).all() or np.linalg.matrix_rank(matrix) < 3:
        return None
    corners = np.array(box(*source_bounds).exterior.coords)
    w = corners @ matrix[2, :2] + matrix[2, 2]
    if w.min() <= 0 <= w.max():
        return None
    mapped = transform_points(matrix.tolist(), source)
    error = np.linalg.norm(target - mapped, axis=1).max()
    if error > tolerance + 1e-9:
        return None
    return matrix.tolist(), float(error)


class Drawing:
    def __init__(self, job_id, files, scope, manifest):
        self.sources = {}
        self.units = {}
        self.frames = {}
        self.evidence = {}
        self.transforms = []
        self.regions = {r["region_id"]: r for r in manifest["source"].get("regions", [])}
        self.locations = {}
        if files is None:
            for unit in scope["units"]:
                key = unit["source_ref"].get("source_id", "main")
                self.sources[key] = dict(uid=uid("source", job_id, key), role="main" if key == "main" else "reference")
        for name, item in sorted((files or {}).items()):
            key = Path(name).stem
            self.sources[key] = dict(
                uid=uid("source", job_id, key),
                object_id=item["object_key"],
                role=item.get("source_role", "main" if key == "main" else "reference"),
                **({"booklet_id": item["booklet_id"]} if "booklet_id" in item else {}),
                filename=item.get("filename", name),
                media_type=item["content_type"],
                sha256=item["sha256"],
                size_bytes=item["size"],
            )
        for unit in scope["units"]:
            key, ref = unit["unit_id"], unit["source_ref"]
            decision = scope["decisions"].get(key, {})
            source = ref.get("source_id", "main")
            page, layout = ref.get("page"), ref.get("layout")
            self.locations[source, page, layout] = key
            signals = unit["signals"]
            kind = "pdf_page" if page else ("cad_model" if str(layout).lower() == "model" else "cad_layout")
            bounds = signals["bounds"]
            if not bounds:
                boxes = [r["bounds"] for r in scope["regions"] if r["unit_id"] == key and r.get("bounds")]
                boxes.extend(
                    r["block_source_ref"]["bbox"]
                    for r in manifest.get("access_rows", [])
                    if (r.get("block_source_ref") or {}).get("unit_id") == key and r["block_source_ref"].get("bbox")
                )
                boxes.extend(
                    v["source_ref"]["bbox"]
                    for v in scope.get("views", [])
                    if v["unit_id"] == key and v["source_ref"].get("bbox")
                )
                if not boxes:
                    raise ValueError(f"Missing layout extent: {key}")
                bounds = [
                    min(b[0] for b in boxes),
                    min(b[1] for b in boxes),
                    max(b[2] for b in boxes),
                    max(b[3] for b in boxes),
                ]
            frame = dict(
                uid=uid("frame", key),
                type="pdf_display" if page else kind,
                unit="pt" if page else signals.get("drawing_unit", "drawing_unit"),
                origin=[0, 0],
                x_direction="right",
                y_direction="down" if page else "up",
                bounds=bounds,
                rotation_deg=signals.get("rotation_deg", 0),
                registration_status="independent",
            )
            self.frames[key] = frame
            duplicate = decision.get("duplicate_of")
            self.units[key] = dict(
                uid=uid("unit", key),
                source_uid=self.sources[source]["uid"],
                **({"booklet_id": self.sources[source]["booklet_id"]} if "booklet_id" in self.sources[source] else {}),
                kind=kind,
                page=page,
                layout=layout,
                frame_uid=frame["uid"],
                decision=decision.get("decision", "pending"),
                duplicate_of=uid("unit", duplicate) if duplicate else None,
                reason=decision.get("reason") or "待分类",
            )
        controls = manifest["source"].get("registration_controls")
        if controls:
            self.register_controls(controls)
        else:
            self.register(scope.get("regions", []))

    def register(self, regions):
        # Explicit region transforms operate on extraction coordinates (PDF y up).
        groups: dict[Any, list[Any]] = {}
        for region in regions:
            if region.get("physical_id") and region.get("role") == "wiring":
                groups.setdefault(region["physical_id"], []).append(region)
        if len(groups) != 1:
            return
        selected = next(iter(groups.values()))
        if not any(r.get("transform") for r in selected):
            return
        matrices: dict[Any, Any] = {}
        for r in selected:
            key = r["unit_id"]
            frame = self.frames[key]
            a, b, c, d, x, y = r.get("transform") or [1, 0, 0, 1, 0, 0]
            if frame["type"] == "pdf_display":
                meta = self.regions.get(r["region_id"], {})
                offset, height = meta.get("offset_x_pt", 0), meta.get("page_height_pt", frame["bounds"][3])
                x, y = x + a * offset + c * height, y + b * offset + d * height
                c, d = -c, -d
            matrix = [[a, c, x], [b, d, y], [0, 0, 1]]
            if not a * d - b * c or matrices.setdefault(key, matrix) != matrix:
                return
        if len(matrices) < 2:
            return
        primary = next((r for r in selected if not r.get("transform")), selected[0])
        base = dict(self.frames[primary["unit_id"]], y_direction="up")
        pairs = {}
        for key, matrix in matrices.items():
            reason = self.units[key]["reason"]
            pairs[key] = (matrix, "affine", reason, [self.observe({"unit_id": key}, reason)])
        self.install_transforms(base, primary["physical_id"], pairs)

    def register_controls(self, controls):
        base_key = self.locate(controls[0]["target_ref"])
        base = self.frames[base_key]
        pairs = {}
        for control in controls:
            key = self.locate(control["source_ref"])
            if key == base_key or key in pairs or self.locate(control["target_ref"]) != base_key:
                raise ValueError("Registration needs one common target and a single mapping per source")
            for side, frame in (("source", self.frames[key]), ("target", base)):
                xmin, ymin, xmax, ymax = control[side + "_ref"]["bbox"]
                left, top, right, bottom = frame["bounds"]
                if not all(max(xmin, left) <= x <= min(xmax, right) and max(ymin, top) <= y <= min(ymax, bottom)
                           for x, y in control[side + "_points"]):
                    raise ValueError("Control point outside reviewed area")
            result = fit_controls(control, self.frames[key]["bounds"])
            if result is None:
                continue
            matrix, error = result
            reason = f"{control['basis']}，含独立核对点的最大偏差 {error:.6g} {base['unit']}"
            refs = [self.observe(control[side + "_ref"], reason) for side in ("source", "target")]
            pairs[key] = (matrix, control.get("type", "affine"), reason, refs)
        if not pairs:
            return
        all_refs = [ref for _, _, _, refs in pairs.values() for ref in refs]
        pairs[base_key] = ([[1, 0, 0], [0, 1, 0], [0, 0, 1]], "affine", "以控制点目标图为全站坐标基准", all_refs)
        self.install_transforms(base, base_key, pairs)

    def install_transforms(self, base, identity, pairs):
        corners = []
        for key, (matrix, _, _, _) in pairs.items():
            corners.extend(transform_points(matrix, box(*self.frames[key]["bounds"]).exterior.coords))
        root = dict(
            base,
            uid=uid("frame", "station", identity),
            type="station_local",
            registration_status="root",
            rotation_deg=0,
            bounds=[
                min(x for x, y in corners),
                min(y for x, y in corners),
                max(x for x, y in corners),
                max(y for x, y in corners),
            ],
        )
        self.frames[None] = root
        for key, (matrix, kind, reason, refs) in pairs.items():
            frame = self.frames[key]
            frame["registration_status"] = "registered"
            self.transforms.append(
                dict(
                    uid=uid("transform", key),
                    source_frame_uid=frame["uid"],
                    target_frame_uid=root["uid"],
                    type=kind,
                    matrix=matrix,
                    assessment=assessment(True, reason, refs, "computed"),
                )
            )

    def locate(self, ref):
        return ref.get("unit_id") or self.locations[ref.get("source_id", "main"), ref.get("page"), ref.get("layout")]

    def observe(self, ref, description):
        key = self.locate(ref)
        frame = self.frames[key]
        left, top, right, bottom = frame["bounds"]
        x0, y0, x1, y1 = ref.get("bbox") or frame["bounds"]
        bounds = [max(left, x0), max(top, y0), min(right, x1), min(bottom, y1)]
        if bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
            bounds = frame["bounds"]
        record = dict(
            unit_uid=self.units[key]["uid"], coordinate_frame_uid=frame["uid"], bbox=bounds, description=description
        )
        for field in ("entity_handles", "seqnos"):
            if ref.get(field):
                record[field] = sorted(set(ref[field]))
        identifier = uid("ev", record)
        self.evidence[identifier] = dict(uid=identifier, **record)
        return identifier

    def geometry(self, module):
        ref = module["source_ref"]
        frame = self.frames[self.locate(ref)]
        region = self.regions.get(ref.get("region_id"), {})
        height = region.get("page_height_pt", frame["bounds"][3]) if frame["type"] == "pdf_display" else None
        return self.device_geometry(ref, module_polygon(module, region, height))

    def device_geometry(self, ref, points):
        frame = self.frames[self.locate(ref)]
        if points[0] == points[-1]:
            points = points[:-1]
        polygon = Polygon(points)
        if not polygon.is_valid or not polygon.area or not box(*frame["bounds"]).buffer(1e-6).covers(polygon):
            raise ValueError(f"Invalid drawing outline: {ref}")
        return dict(coordinate_frame_uid=frame["uid"], polygon=points)

    def endpoint(self, entity):
        geometry = entity["geometry"]
        frame_id = geometry["coordinate_frame_uid"]
        frame = next(f for f in self.frames.values() if f["uid"] == frame_id)
        points = geometry["polygon"]
        if frame["registration_status"] == "registered":
            transform = next(t for t in self.transforms if t["source_frame_uid"] == frame_id)
            points = transform_points(transform["matrix"], points)
            frame = self.frames[None]
        polygon = Polygon(points)
        return (
            frame["uid"],
            polygon.centroid.x,
            polygon.centroid.y * (1 if frame["y_direction"] == "down" else -1),
            polygon.bounds[3] - polygon.bounds[1],
            entity["uid"],
        )

    def orient(self, order):
        left, right = self.endpoint(order[0]), self.endpoint(order[-1])
        same = left[0] == right[0]
        if not same:
            reverse = left[4] > right[4]
        elif abs(left[2] - right[2]) <= min(left[3], right[3]) / 2:
            reverse = (left[1], left[2], left[4]) > (right[1], right[2], right[4])
        else:
            reverse = left[2] > right[2]
        if reverse:
            order.reverse()
        return same
