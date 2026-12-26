"""Neutral booklet groups and isolated first measurements over original drawings."""
from typing import Any

from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

from pv_topology.extract.discovery import LARGE_RASTER_FRACTION
from pv_topology.extract.access.pdf_tables import RASTER_ACCESS_FRACTION
from pv_topology.workflow.units import _pending_cause, _plan_region, _write_ledger, wiring_entries
from .inspection import _pdf_access_calibration
from .planning import ExtractionPlan
from .regions import collect_regions, run_regions, RegionObservations
from .repairs import run_auto_repairs
from .station import merge_wiring, match_access, compile_topology
from .validation import validate_station


def observation_groups(units):
    groups = defaultdict(list)
    for unit in units:
        s = unit["signals"]
        key = (unit["kind"], bool(s.get("array_like") or s.get("module_like") or s.get("module_layer")),
               bool(s.get("linework") or s.get("wire_layer")),
               bool(s.get("label_count")), bool(s.get("access_headings") or s.get("mppt_tokens")),
               bool(s.get("raster_fraction", 0) > .5))
        groups[key].append(unit)
    result = []
    for (kind, outline, line, labels, table, raster), entries in groups.items():
        # Sparse or dense outliers get a closer look, never an automatic exclusion.
        attention: set[Any] = set()
        for feature in ("array_like", "linework", "label_count"):
            values = [u["signals"].get(feature) or 0 for u in entries]
            typical = median(values)
            if typical and len(entries) >= 3:
                attention.update(u["unit_id"] for u, n in zip(entries, values)
                                 if n < typical / 2 or n > typical * 2)
        for i in range(0, len(entries), 8):
            ids = [u["unit_id"] for u in entries[i:i + 8]]
            detail = ids if raster or table and outline else [uid for uid in ids if uid in attention]
            result.append(dict(kind=kind, outlines=outline, lines=line, labels=labels, table_text=table,
                               raster=raster, units=ids, inspect_detail=detail))
    return result


def _cad_access(signals):
    layers = signals.get("access_layer_candidates", {})
    tables = layers.get("access_table_layer_candidates", [])
    texts = layers.get("access_text_layer_candidates", [])
    if len(tables) == 1 and texts:
        return {"access_table_layer": tables[0], "access_text_layer": texts}


def _cad_scope(unit):
    s = unit["signals"]
    if s.get("empty_sheet"):
        return dict(decision="ignore", roles=[], reason="空白图纸空间")
    if unit["source_ref"].get("layout") != "Model" and not s["label_count"]:
        return dict(decision="reference", roles=["drawing"], reason="纸空间布局无可绑定串号")
    if view := s.get("paper_view"):
        return dict(decision="reference", roles=["drawing"],
                    reason=f'{view.get("title", "纯视口布局")}，图元已在模型空间调查')
    frames = s.get("wiring_frames", [])
    if (len(frames) == 1 and frames[0].get("basis") == "module_envelope" and s["linework"]
            and not s["access_headings"] and not s["mppt_tokens"]):
        frame, = frames
        if (frame.get("label_view_offsets") and frame["component_like"] == s["module_like"]
                and frame["label_count"] * (1 + len(frame["label_view_offsets"])) == s["label_count"]):
            return dict(decision="extract", roles=["wiring"], regions=wiring_entries(unit),
                        reason=f'全部组件所在区域逐一包含 {frame["label_count"]} 个串号，其他同号标注均可逐一平移配准')
        return dict(reason="核对阵列外重复串号的范围", frames=[frame["bbox"]], draft_roles=["wiring"])
    if (not frames or s.get("wiring_review") or not s["linework"]
            or not all(f.get("title_hints") and f["label_count"] and f["component_like"] for f in frames)
            or sum(f["label_count"] for f in frames) != s["label_count"]):
        candidates = frames or s["frame_candidates"]
        if not candidates:
            return dict(reason="核对布局内容与视口")
        return dict(reason="核对图框与串号范围", frames=[f["bbox"] for f in candidates[:3]])
    regions = []
    if (s["access_headings"] or s["mppt_tokens"] or s.get("access_table_candidates")
            or s.get("access_layer_candidates") or s.get("access_table_candidate_errors")):
        access = _cad_access(s)
        if not access or s.get("access_table_candidate_errors"):
            return dict(reason="核对接入表图层与接线框", frames=[f["bbox"] for f in frames])
        regions.append(dict(role="access", access=access))
    regions.extend(wiring_entries(unit))
    regions.extend(dict(role="drawing", bounds=f["bbox"],
                        reason=f'{f["title"]}，与接线框 {f["wiring_handle"]} 的 {f["matched_modules"]} 块组件逐一匹配')
                   for f in s.get("repeated_arrays", []))
    return dict(decision="extract", roles=list(dict.fromkeys(r["role"] for r in regions)), regions=regions,
                reason=f'{len(frames)} 个接线标题框内有组件和全部 {s["label_count"]} 个串号')


def _pdf_scope(unit, task):
    s = unit["signals"]
    access_titles = set(s.get("access_title_hints") or ())
    if (s["access_headings"] or s.get("access_title_hints") or s["mppt_tokens"]):
        wiring = "wiring" in unit["suggested"]["roles"]
        if not wiring and "access" in unit["suggested"]["roles"]:
            drawing = Path(task["sources"][unit["source_ref"]["source_id"]]["drawing"])
            try:
                found = _pdf_access_calibration(unit, drawing, unit["unit_id"], None, 0, 1, 0)
            except (ValueError, OSError):
                found = None
            if found and found["summary"]["status"] in {"parsed", "parsed_with_gaps"}:
                kind = "图片" if found["access"].get("raster_table") else ("原生文字" if s["word_count"] else "矢量轮廓")
                if found["access"].get("stroked_table"):
                    kind = "矢量描边"
                return dict(decision="extract", roles=["access"], access=found["access"],
                            reason=kind + f'接入表解析到 {found["summary"]["rows"]} 行')
    if access_titles and access_titles <= {"光伏发电侧电气连接图", "直流侧系统图"} \
            and not (s["access_headings"] or s["mppt_tokens"]):
        return dict(decision="reference", roles=["system"], reason="系统连接图标题")
    reference = s.get("reference_title_hints")
    if (reference and not s.get("title_hints") and not access_titles
            and all(title.casefold() in {"设计说明", "design notes"} for title in reference)):
        return dict(decision="reference", roles=["notes"], reason="设计说明标题 " + "、".join(reference))
    if (not s["module_like"] and not s["array_like"] and s.get("system_tokens", 0) >= 10
            and not s.get("title_hints")):
        return dict(decision="reference", roles=["system"], reason="无组件阵列的系统图")
    if s.get("reference_title_hints") and not s.get("title_hints"):
        role = "system" if s.get("system_tokens", 0) >= 2 else "drawing"
        return dict(decision="reference", roles=[role], reason="参考图标题 " + "、".join(s["reference_title_hints"]))
    native_wiring = (s.get("string_legend") and s.get("wiring_primary") and s["array_like"] >= 8
                     and s["label_count"] >= 2 and s["linework"])
    if s["raster_fraction"] >= LARGE_RASTER_FRACTION and not native_wiring:
        if s.get("raster_candidate") and not (s["access_headings"] or s.get("access_title_hints")):
            evidence = s["raster_candidate"]["raster_evidence"]
            return dict(decision="extract", roles=["wiring"],
                        reason=f'扫描图已读出 {evidence["rows"]} 个串号，其中 {evidence["traced"]} 行可追踪至 MPPT 端口')
        if (s["module_like"] and not s["word_count"] and not s["label_count"]
                and not s.get("title_hints") and s["raster_fraction"] >= .9):
            return dict(decision="reference", roles=["drawing"], reason="无组串编号的栅格总平面图")
        return dict(reason="扫描内容")
    if s.get("directory_page") and not (s["label_count"] or s["array_like"] >= 8 or s["access_headings"] or s["mppt_tokens"]):
        return dict(decision="reference", roles=["notes"], reason="目录中的图名")
    title = s.get("vector_title")
    if title and not s["access_headings"]:
        kind = title["kind"]
        if kind == "empty_frame":
            return dict(decision="ignore", roles=[], reason="仅有图框边线")
        if kind == "access":
            return dict(reason="核对矢量接入表")
        if kind == "wiring" and not s.get("wiring_primary"):
            return dict(reason="接线图名与走线证据待核对")
        if kind != "wiring" and "wiring" in unit["suggested"]["roles"]:
            return dict(reason="图名与接线候选冲突")
        if kind == "auxiliary":
            if not title.get("matched_wiring_page"):
                return dict(reason="辅助图阵列未匹配接线页")
            extra = len(title.get("additional_centers_pt", []))
            detail = f"，辅助图另有 {extra} 个接线图外的位置，不并入接线图" if extra else ""
            return dict(decision="reference", roles=["drawing"],
                        reason=f'矢量图名 {title["text"]}，与本册第 {title["matched_wiring_page"]} 页匹配 {title["matched_modules"]} 个组件位置{detail}')
        if kind in ("notes", "drawing", "system"):
            if "wiring" in unit["suggested"]["roles"] and s.get("wiring_review"):
                return dict(reason=f'图名含“{title["text"]}”，核对重复轮廓是否为组件')
            return dict(decision="reference", roles=[kind], reason="矢量图名 " + title["text"])
    if (not s["label_count"] and s["word_count"] and not s.get("title_hints")
            and not s.get("access_headings") and not s.get("mppt_tokens")):
        if s.get("system_tokens", 0) >= 10 and s.get("array_like", 0) <= 200:
            return dict(decision="reference", roles=["system"], reason="无组串编号的系统图")
        if (s.get("system_tokens", 0) <= 2 and
                (s.get("array_like", 0) >= 100
                 or (s.get("array_like", 0) <= 20 and s.get("linework", 0) >= 10000))):
            return dict(decision="reference", roles=["drawing"], reason="组件结构图无组串编号")
    if s.get("wiring_review") or s.get("directory_page"):
        return dict(reason="疑似接线")
    wiring = "wiring" in unit["suggested"]["roles"]
    strong_labels = s["array_like"] >= 8 and (s["title_hints"] or s["label_count"] >= 2)
    if wiring and (not s.get("wiring_primary") or not s["linework"] or s.get("reference_title_hints")
                   or s["word_count"] and not strong_labels):
        return dict(reason="接线证据不足")
    if s["access_headings"] or s.get("access_title_hints") or s["mppt_tokens"]:
        if wiring and s.get("heading_bounds") and not (s["mppt_tokens"] or s.get("access_title_hints")):
            if s.get("string_legend"):
                return dict(decision="extract", roles=["wiring"], reason="接线图标题和组件阵列，图例标明逆变器及组串编号格式")
            return dict(reason="接线已定位，核对图例或接入表", draft_roles=["wiring"],
                        bbox=[int(v) if v == int(v) else v for v in s["heading_bounds"]])
        if not wiring and "access" in unit["suggested"]["roles"]:
            drawing = Path(task["sources"][unit["source_ref"]["source_id"]]["drawing"])
            try:
                found = _pdf_access_calibration(unit, drawing, unit["unit_id"], None, 0, 1, 0)
            except (ValueError, OSError):
                return dict(reason="接入表校准失败")
            if found["summary"]["status"] in {"parsed", "parsed_with_gaps"}:
                if found["access"].get("stroked_table"):
                    kind = "矢量描边"
                return dict(decision="extract", roles=["access"], access=found["access"],
                            reason=("原生文字" if s["word_count"] else "矢量轮廓") + f'接入表解析到 {found["summary"]["rows"]} 行')
        return dict(reason="核对接入表")
    if wiring:
        basis = "接线标题" if s["title_hints"] else (f'{s["label_count"]} 个串号' if s["word_count"] else "重复走线图形")
        return dict(decision="extract", roles=["wiring"], reason=f'{basis}与 {s["module_like"]} 个轮廓共现')
    if s.get("reference_title_hints"):
        return dict(decision="reference", roles=["drawing"], reason="辅助图标题 " + "、".join(s["reference_title_hints"]))
    if not s["word_count"]:
        return dict(reason="无原生文字")
    return dict(decision="reference", roles=unit["suggested"]["roles"] or ["notes"],
                reason="有原生文字，未发现接线或接入表特征")


def initialize_survey(store, task_id):
    """Seed a newly discovered runner task from original signals, independently of trial results."""
    with store.lock(task_id):
        ledger = store.read_artifact(task_id, "units")
        task = store.read_task(task_id)
        hashes = Counter(u["signals"]["visual_hash"] for u in ledger["units"])
        questions = ledger["questions"] = {}
        for unit in ledger["units"]:
            uid = unit["unit_id"]
            digest = unit["signals"]["visual_hash"]
            if (digest and hashes[digest] > 1 and not unit["signals"].get("empty_sheet")
                    and not unit["signals"].get("paper_view")):
                result = dict(reason="疑似重复视图")
            elif unit["kind"] == "layout":
                result = _cad_scope(unit)
            else:
                result = _pdf_scope(unit, task)
            if "decision" in result:
                ledger["decisions"][uid] = dict(result, origin="automatic", viewed=False)
            else:
                questions[uid] = result
        _write_ledger(store.task_directory(task_id), ledger)


def investigation(ledger):
    pending, whole = {}, []
    automatic = extractable = 0
    for unit in ledger["units"]:
        uid = unit["unit_id"]
        decision = ledger["decisions"].get(uid)
        if cause := _pending_cause(ledger, uid, decision):
            question = ledger.get("questions", {}).get(uid, {"reason": cause})
            pending[uid] = question
            if not decision and question.get("draft_roles"):
                extractable += 1
            if "bbox" not in question:
                whole.append(unit)
        elif decision.get("origin") == "automatic":
            automatic += 1
            if decision["decision"] == "extract":
                extractable += 1
    scope = dict(total=len(ledger["units"]), automatic=automatic, pending=pending, extractable=extractable)
    return scope, observation_groups(whole)


def trial_plan(task_id, task, units, *, inputs):
    regions = []
    counters: dict[Any, Any] = {}
    registry: set[Any] = set()
    for unit in units:
        signals = unit["signals"]
        image_table = signals.get("access_title_hints") and signals.get("raster_fraction", 0) >= RASTER_ACCESS_FRACTION
        if unit["kind"] == "page" and (signals.get("access_headings") or signals.get("mppt_tokens") or image_table):
            regions.append(_plan_region(unit, {"decision": "extract"}, {"role": "access"}, counters, registry))
        if unit["kind"] == "layout" and (spec := _cad_access(signals)):
            regions.append(_plan_region(unit, {"decision": "extract"}, {"role": "access", "access": spec},
                                        counters, registry))
        if signals.get("wiring_review") or not (signals.get("module_layer") or "wiring" in unit["suggested"]["roles"]):
            continue
        for entry in wiring_entries(unit):
            regions.append(_plan_region(unit, {"decision": "extract"}, entry, counters, registry))
    mode = "pdf" if Path(task["drawing"]).suffix.lower() == ".pdf" else "cad_auto"
    return ExtractionPlan(task_id, task, {}, mode, {"units": units, "decisions": {}}, regions, [], [], [], inputs=inputs)


def trial_summary(plan, batches, directory=None):
    observations = RegionObservations([], [], {}, [], {})
    for batch in batches:
        observations.manifests.extend(batch.manifests)
        observations.tables.extend(batch.tables)
        observations.problems.extend(batch.problems)
        observations.results.update(batch.results)
        observations.references.update(batch.references)
    results = observations.results
    summary: dict[str, Any] = {"regions": [{"unit_id": r["unit_id"], "region_id": key, "status": r["status"],
                            "role": r["role"], "routes": r.get("routes"), "modules": r.get("modules"), "rows": r.get("rows"),
                            "source_ref": observations.references[key]} for key, r in results.items()],
               "problems": observations.problems, "topology": None}
    failed_wiring = {r["unit_id"] for r in results.values() if r["role"] == "wiring" and r["status"] != "done"}
    summary["wiring_review"] = [unit["unit_id"] for unit in plan.ledger["units"]
                                if unit["signals"].get("wiring_review") or unit["unit_id"] in failed_wiring]
    if observations.manifests or observations.tables:
        try:
            assembly = match_access(plan, merge_wiring(plan, observations))
            topology = compile_topology(assembly["manifest"])
            if directory is not None:
                plan.ledger["regions"] = [
                    {**region, "bounds": observations.references[region["region_id"]].get("bbox")}
                    if region["bounds"] is None and region["region_id"] in observations.references else region
                    for region in plan.regions]
                artifacts = validate_station(plan, assembly, topology)
                if not plan.revisions:
                    plan, artifacts, repairs, _state = run_auto_repairs(
                        None, plan.task_id, directory, plan, observations, artifacts)
                    summary["automatic_repairs"] = repairs
                topology = artifacts["topology"]
                assembly = artifacts
            summary["topology"] = topology
            summary["problems"] = assembly["manifest"].get("unresolved", [])
        except ValueError as error:
            summary["problems"].append({"type": "merge_failed", "description": str(error)})
    return summary


def measure_batch(plan, directory, regions):
    units = {u["unit_id"]: u for u in plan.ledger["units"]}
    prepared, failures = [], []
    for region in regions:
        if region["role"] == "access" and "page" in region:
            source = plan.task["sources"][region["source_id"]]
            key = region["unit_id"]
            try:
                calibration = _pdf_access_calibration(units[key], Path(source["drawing"]), key, None, 0, 1, 0)
            except (ValueError, OSError) as error:
                failures.append((region, {"status": "failed", "error": str(error)}))
                continue
            if calibration["access"]:
                region = {**region, "access": calibration["access"]}
        prepared.append(region)
    measured = run_regions(directory, plan.task, plan.ledger, prepared, plan.config)
    if failures:
        failed = collect_regions(failures, [])
        measured.results.update(failed.results)
        measured = measured._replace(results={
            region["region_id"]: measured.results[region["region_id"]] for region in regions
        })
        measured.references.update(failed.references)
        measured.problems.extend(failed.problems)
    return measured


def compare_scope(trial, scope):
    selected = {key for key, d in scope["decisions"].items()
                if d["decision"] == "extract" and not d.get("duplicate_of")
                and ("wiring" in d["roles"] or any(r["role"] == "wiring" for r in d.get("regions", [])))}
    measured = {r["unit_id"] for r in trial["regions"] if r["status"] == "done" and r["routes"]}
    chosen_access = {key for key, d in scope["decisions"].items()
                     if not d.get("duplicate_of") and d["decision"] != "ignore"
                     and ("access" in d["roles"] or any(r["role"] == "access" for r in d.get("regions", [])))}
    measured_access = {r["unit_id"] for r in trial["regions"] if r["status"] == "done" and r["rows"]}
    count = scope["count"]["revisions"][-1]["count"] if scope.get("count") else None
    candidate_count = (trial["topology"] or {}).get("summary", {}).get("string_count")
    groups = Counter(p.get("type") or p.get("reason") or "unknown" for p in trial["problems"])
    conflicts = sorted({p["string_id"] for p in trial["problems"] if p.get("string_id")
                        and p.get("type") in {"access_table_conflict", "access_table_count_conflict", "shared_access_row"}})
    return {"access_conflict_count": len(conflicts), "access_conflict_examples": conflicts[:10],
            "access_outside_scope": sorted(measured_access - chosen_access),
            "access_not_measured": sorted(chosen_access - measured_access),
            "wiring_review": trial.get("wiring_review", []), "independent_count": count,
            "count_difference": candidate_count - count if candidate_count is not None and count is not None else None,
            "problem_groups": dict(groups), "outside_scope": sorted(measured - selected), "not_measured": sorted(selected - measured),
            "summary": (trial["topology"] or {}).get("summary"), "regions": trial["regions"][:20],
            "region_count": len(trial["regions"]), "problems": [{k: p[k] for k in ("unit_id", "region_id", "type", "reason", "string_id", "source_ref")
                                                      if k in p} for p in trial["problems"][:5]],
            "problem_count": len(trial["problems"])}
