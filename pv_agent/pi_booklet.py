"""Pi access to the service-owned booklet and its evidence gates."""

import asyncio
import base64
from copy import deepcopy
from functools import cached_property
from hashlib import sha256
import json
from time import monotonic, time
from uuid import uuid4

from langchain_core.utils.function_calling import convert_to_openai_tool

from pv_topology.contracts.facts import DrawingFacts
from pv_topology.contracts.geometry import clamp_bbox
from pv_topology.tools.trials import bind_trial_electrical
from pv_topology.workflow.fact_replay import compare_outputs, workspace_file
from pv_topology.workflow.fact_validation import DrawingInventory, diagnose
from pv_topology.workflow.pdf_views import bisect_crop
from pv_topology.workspace.fact_sources import next_missing_view, persist_view, review_sources, source_coverage
from pv_topology.interfaces.compute import calculate, calculate_with_store
from pv_topology.workspace.io import write_json_atomic
from pv_topology.workflow.evidence import _nonoverlay_view_matches, _validate_evidence

from .coverage import fact_count_evidence
from .fact_feedback import check_event, draft_scope, highlights
from .fact_replay import replay_facts
from .gateway import Gateway
from .page_review import review_missing_pages
from .pi_review import _content
from .pi_runtime import _run_pi, pi_executable, replay_scripts, run_experiment
from .pi_sandbox import MAX_FACT_FILE, drawing_sandbox, sandbox_references
from .pi_workspace import Checkpoint, Workspace


CORE_LEAD_TOOLS = frozenset({
    "view_unit", "query_primitives", "calibrate_region",
    "drawing_facts", "run_engine", "record_string_count", "independent_review", "delegate_investigation", "request_resources",
})

def _wiring_config(proposal):
    """Split electrical claims from geometry until the trial assigns route IDs."""
    config = deepcopy(proposal)
    observations = config["wiring_observations"]
    if not isinstance(observations, dict):
        raise ValueError("Expected wiring_observations keyed by region_id")
    fields = {"inverter_id", "mppt", "terminal"}
    changes = []
    for region_id, region in observations.items():
        if region == "automatic":
            continue
        if not isinstance(region, dict) or not isinstance(region.get("strings"), list):
            raise ValueError(f"{region_id}: expected strings array")
        for index, row in enumerate(region["strings"]):
            if not isinstance(row, dict) or "electrical" not in row:
                continue
            item = row.pop("electrical")
            if (not isinstance(item, dict) or not fields.intersection(item)
                    or item.keys() - fields - {"source_ref", "source_refs", "basis", "status"}
                    or any(not isinstance(item[k], str) or not item[k].strip() for k in fields & item.keys())):
                raise ValueError("Expected electrical device identifiers and original evidence")
            changes.append(dict(item, type="electrical", region_id=region_id, row_index=index))
    return config, changes


async def propose_candidate(gateway: Gateway, proposal: dict) -> dict:
    """Build a candidate from independently replayed wiring or evidence-backed corrections."""
    if not isinstance(proposal, dict) or set(proposal) not in (
            {"corrections"}, {"base_candidate_id", "corrections"},
            {"wiring_observations"}, {"base_candidate_id", "wiring_observations"}):
        raise ValueError("Expected corrections or wiring_observations in candidate.json")
    wiring = "wiring_observations" in proposal
    if wiring:
        proposal, changes = _wiring_config(proposal)
    else:
        changes = proposal["corrections"]
        if not isinstance(changes, list) or not changes:
            raise ValueError("Expected nonempty corrections")
    ledger = gateway.store.read_artifact(gateway._bound_task(), "units")
    for change in changes:
        if not isinstance(change, dict) or change.get("remove"):
            raise ValueError("Expected a correction without removal")
        if change.get("type") in ("unresolved", "unresolved_group"):
            key = "issue_id" if change["type"] == "unresolved" else "group"
            if not isinstance(change.get(key), str) or not isinstance(change.get("reason"), str):
                raise ValueError(f"Expected {key} and reason for the unresolved issue")
            # The merge checks each issue's eligibility, candidates and original evidence.
            continue
        if (change.get("type") not in ("route", "electrical", "access_row", "label")
                or not isinstance(change.get("basis"), str) or not change["basis"].strip()):
            raise ValueError("Each correction requires a type and basis")
        if change["type"] == "electrical":
            if change.get("source_ref") is None and "source_refs" not in change:
                raise ValueError("Electrical corrections require source_ref or source_refs")
            _validate_evidence(ledger, change)
        elif not isinstance(change.get("source_ref"), dict) or not _nonoverlay_view_matches(ledger, change["source_ref"]):
            raise ValueError("Use an original non-overlay view_unit source_ref")

    async def call(name, **args):
        result = await gateway.invoke("lead", name, args, gateway.units, automatic=True)
        if isinstance(result, dict) and "error" in result:
            raise ValueError(result["error"])
        return result

    if "base_candidate_id" in proposal:
        config = {"corrections": changes}
        if wiring:
            config["wiring_observations"] = proposal["wiring_observations"]
        merged = await call("merge_regions", base_candidate_id=proposal["base_candidate_id"], config=config)
    else:
        plan = await call("plan_regions")
        if plan["pending_units"]:
            raise ValueError("Complete classification before proposing corrections")
        regions = [row["region_id"] for row in plan["regions"]]
        trial = await call("trial_regions", region_ids=regions, config=proposal if wiring else None)
        if trial["problems"]:
            raise ValueError(str(trial["problems"][:3]))
        if wiring and changes:
            bind_trial_electrical(trial, changes)
            proposal["corrections"] = changes
        selections = dict.fromkeys(regions, trial["trial_id"])
        merged = await call("merge_regions", selections=selections, config=proposal)
    candidate_id = merged["candidate_id"]
    await call("match_access", candidate_id=candidate_id)
    await call("compile_topology", candidate_id=candidate_id)
    return await call("validate_topology", candidate_id=candidate_id)


def _view_metadata(meta, batch):
    if "source_ref" not in meta:
        return meta
    overview = meta.get("overview", meta.get("scale", 1) < 1)
    meta["can_cite"] = not overview and not meta["overlay"]
    if not meta["overlay"] and "text_cluster_bbox" in meta:
        meta["next_views"] = [dict(unit_id=meta["unit_id"], bbox=meta["text_cluster_bbox"])]
    if not overview or meta["overlay"] or meta["kind"] != "page":
        return meta
    request = {"unit_id": meta["unit_id"], "scale": 1}
    if batch:
        meta["next_views"] = [request]
    else:
        meta["next_views"] = [dict(request, bbox=crop) for crop in bisect_crop(meta["bbox"])]
    return meta


def _returned_view(context, unit, meta, images):
    """Bind evidence to the exact image or complete tile sequence sent to Pi."""
    import pymupdf
    from pv_topology.workflow.fact_sources import layout_view, pdf_view, render_original

    crop = meta["source_ref"]["bbox"]
    if clamp_bbox(crop, unit["bbox"]) != crop:
        return None
    data = [base64.b64decode(item["data"]) for item in images]
    if "layout" in unit:
        return layout_view(unit, crop, meta, data[0])
    scale = meta["scale"]
    if len(images) > 1:
        from pv_topology.extract.access import access_image_slices
        from pv_topology.interfaces.operations import VIEW_BATCH_LIMIT

        view, image = render_original(context, unit, bbox=crop, scale=scale)
        return view if access_image_slices(image, limit=VIEW_BATCH_LIMIT) == data else None
    return pdf_view(unit, crop, scale, scale, pymupdf.Pixmap(data[0]), data[0])


class BookletTools:
    def __init__(self, gateway, budget, extra_tools, drawing, output, audit, *, references=None, fact_root=None,
                 engine_active=False):
        self.gateway = gateway
        self.budget = budget
        self.drawing = drawing
        self.output = output
        self.fact_root = fact_root or output
        self.prepared_digest = None
        self.audit = audit
        self.references = references
        self.tools = {tool.name: tool for tool in [*gateway.available("lead"), *extra_tools]}
        self.schemas = [convert_to_openai_tool(tool)["function"] for tool in self.tools.values()]
        if drawing and drawing.suffix.lower() in {".pdf", ".dxf", ".dwg"}:
            self.schemas.append({
                "name": "drawing_facts",
                "description": "新任务用 prepare 提取、创建 facts.json 并做全册 validate，不覆盖已有稿。无阻断时逐幅审图并返回 observations。"
                               "核对原图后，未改动的 prepare 稿用 approve，只传 action 和 basis。工具绑定原稿，复核通过后提交全站。"
                               "inventory 返回原图清单，schema 返回兼容 drawing-facts/1 与 drawing-facts/2 的统一格式，"
                               "可自由写 JSON 或用 pv_topology.engineering 的 facts.new('/inputs/inventory.json')。"
                               "原生 PDF 路径和表格逐串一一对应时，可在 analysis.py 中 from pv_topology.engineering import compose，"
                               "调用 compose.from_pages(wiring_pages={接线单元ID:调查依据},access_pages={表格单元ID:调查依据},program='analysis.py').save('facts.json')。"
                               "validate 默认检查 facts.json，可传 file=工作区局部稿相对路径做局部诊断（仅 validate 支持，不计入整站验收）。scope 指定组串或关系 ID，next_views 定位原图。"
                               "可选 previous 传工作区旧版事实 JSON 相对路径，delta 对照前后阻断及独立核验支持的增减，affected_tasks 列出须重做的证明。"
                               "view 按 unit_id 和可选 bbox、scale 返回原图和 view_id，或用 unit_id 和 next_missing=true 精确查看该页首个未覆盖区域。"
                               "survey 由只读复核员逐幅查看尚未覆盖的原图，每次最多32幅，complete=false 时继续调用。"
                               "coverage 查询全册未查看区域，next_views 可逐条用于 view，has_more 时补查后重查。"
                               "其他稿件用 review，传 coverage_id 或 view_ids、facts_digest、basis。只有自行编程计算才传 replay_id。改判组串总数须 difference_basis 和 independent_review_id。"
                               "compare 用 left、right 比较两份计算输出 JSON 的事实路径和值，文件名相对工作区。"
                               "from_engine 将当前引擎工作稿或指定 candidate_id 导出为可编辑事实草稿，不覆盖 facts.json。"
                               "replay 按 facts.json 的 scripts 源码清单在干净沙箱复跑 computations，省略清单时带入全部 .py。复核通过后，用返回的 submission 对象原样调用本工具提交整站。",
                "parameters": {"type": "object", "properties": {
                    "action": {"enum": ["prepare", "approve", "inventory", "schema", "validate", "view", "survey", "coverage", "review", "from_engine", "compare", "replay", "submit"], "type": "string"},
                    "candidate_id": {"type": "string"},
                    "previous": {"type": "string"},
                    "file": {"type": "string", "minLength": 1},
                    "left": {"type": "string"},
                    "right": {"type": "string"},
                    "scope": {"type": "string", "minLength": 1},
                    "unit_id": {"type": "string"},
                    "next_missing": {"type": "boolean"},
                    "bbox": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
                    "scale": {"type": "number", "exclusiveMinimum": 0},
                    "coverage_id": {"type": "string"},
                    "view_ids": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
                    "facts_digest": {"type": "string"},
                    "review_id": {"type": "string"},
                    "replay_id": {"type": "string"},
                    "basis": {"type": "string"},
                    "difference_basis": {"type": "string"},
                    "independent_review_id": {"type": "string"},
                }, "required": ["action"], "additionalProperties": False},
            })
        self.schemas.extend([
            {"name": "request_resources",
             "description": "在任务总上限内申请额外模型或工具调用。说明调查进展、剩余问题和用途，可附工作区产物路径。按可核实进展和剩余额度裁决。",
             "parameters": {"type": "object", "properties": {
                 "model_calls": {"type": "integer", "minimum": 0},
                 "tool_calls": {"type": "integer", "minimum": 0},
                 "progress": {"type": "string", "minLength": 1},
                 "remaining": {"type": "string", "minLength": 1},
                 "purpose": {"type": "string", "minLength": 1},
                 "artifacts": {"type": "array", "items": {"type": "string"}}},
                 "required": ["model_calls", "tool_calls", "progress", "remaining", "purpose"],
                 "additionalProperties": False}},
            {"name": "propose_candidate",
             "description": "复跑工作区 analysis.py 生成 candidate.json。可提交 corrections 数组，或按区提交 wiring_observations 对象，"
                            "修订已验证的候选时提交 {base_candidate_id,corrections}，复用原试算，生成新候选。"
                            "并列试验用 {base_candidate_id,hypotheses:{假设名:{corrections:[...]},另一假设:{wiring_observations:{...}}}}。每项均从同一候选出发。"
                            "absent 表示问题编号不再出现，可能因身份变化。多个候选通过时，按原图比较后用 rationale 和 evidence_refs 提交选择。"
                            "用 read_candidate 的 investigation 查询问题，按 views 逐项调用 view_unit 核对，再用 diff_candidates 比较。"
                            "首次 wiring_observations 须列出每个 wiring region_id；带 base_candidate_id 时只列替换的区，原区的标注、走线和电气修订一并替换。"
                            "自编算法区填 {source_ref,basis,strings} 并使用 view_unit 原图，沿用引擎的区填字符串 automatic。"
                            "每串 {string_id,group_id?,label,modules,path,electrical?}，electrical 可填 inverter_id、mppt、terminal，需 basis 和 source_ref 或 source_refs，推断注明 status=inferred。"
                            "PDF label 为本页 words 零基序号或矢量字形 {seqnos:[...]}（extract.glyph.recognition.original_labels）。modules 按串联顺序列闭合轮廓 seqno 或 query_primitives 的 rectangles 记录。"
                            "path 为连续接线 seqno 数组，三角填充线用 filled_cables 的 seqnos。无可读标注的 PDF 分图走线可将 string_id 与 label 同时置 null，等候跨页核验。CAD 三者改用实体 handle。CAD 可另填 terminal_handles=[正极,负极]，限走线端点的正负或 +/- 圆形图块。"
                            "可保留的未决问题用 corrections 中的 {type:'unresolved',issue_id,reason,checked_refs}，"
                            "issues 分组可用 {type:'unresolved_group',group,reason,checked_refs}。"
                            "checked_refs 引用已查阅原图。候选使用 investigation 的 group，RG- 复核组仅适用于工作稿。"
                            "返回隔离候选，需复核后另行选择。",
             "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
            {"name": "delegate_investigation",
             "description": "委派独立 Pi 在新沙箱调查主图与参考图。传一个任务或两个并行任务，按输入顺序返回候选和图片。子任务没有正式工具权限。",
             "parameters": {"type": "object", "properties": {"prompt": {"anyOf": [
                 {"type": "string", "minLength": 1},
                 {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "string", "minLength": 1}},
             ]}},
                            "required": ["prompt"], "additionalProperties": False}},
        ])
        if not engine_active:
            for schema in self.schemas:
                if schema["name"] not in CORE_LEAD_TOOLS:
                    schema["defaultActive"] = False
        self.default_active_tools = tuple(
            schema["name"] for schema in self.schemas if schema.get("defaultActive", True)
        )
        self.deferred_tools = tuple(
            schema["name"] for schema in self.schemas if schema.get("defaultActive") is False
        )

    @cached_property
    def _inventory(self):
        from .fact_baseline import revision_inventory

        if self.drawing.suffix.lower() == ".pdf" and not self.references:
            context = DrawingInventory.from_bytes(self.drawing.read_bytes())
        else:
            return self.gateway.drawing_inventory
        return revision_inventory(context, self.gateway.settings)

    async def _drawing_facts(self, action, raw, scope, previous, fragment):
        if action == "schema":
            return DrawingFacts.model_json_schema()
        inventory = self._inventory
        if action == "inventory":
            return inventory.manifest()
        if action == "validate":
            from pv_topology.workspace.engine_proofs import load_engine_proofs

            task_id = self.gateway._bound_task()
            proofs = load_engine_proofs(self.fact_root, raw)
            previous_proofs = load_engine_proofs(self.fact_root, previous) if previous is not None else None
            report = await calculate("diagnose", diagnose, raw, context=inventory, scope=scope,
                                     previous=previous, task_id=task_id, fragment=fragment, cached=True,
                                     engine_proofs=proofs, previous_engine_proofs=previous_proofs)
            if not fragment and not scope:
                coverage = source_coverage(self.fact_root, inventory, task_id)
                report["source_coverage"] = dict(
                    complete=coverage["complete"], missing_units=coverage["missing_units"],
                    view_count=coverage["view_count"], next_views=coverage["next_views"][:2],
                )
                if coverage["complete"]:
                    report["source_coverage"]["coverage_id"] = coverage["coverage_id"]
            return report
        raise ValueError("Unknown drawing_facts action")

    async def _source_review(self, args, raw):
        from pv_topology.workflow.fact_sources import render_review_view
        from pv_topology.workspace.fact_sources import persist_review

        context = self._inventory
        task = self.gateway._bound_task()
        if args["action"] == "survey":
            if set(args) != {"action"}:
                raise ValueError("Survey takes no input beyond action")
            return await review_missing_pages(self.fact_root, context, task, self.gateway.settings,
                                              self.budget, self.audit)
        if args["action"] == "coverage":
            if set(args) != {"action"}:
                raise ValueError("Coverage reads all recorded station views")
            return source_coverage(self.fact_root, context, task)
        if args["action"] == "view":
            unit = context.resolve_unit_id(args["unit_id"])
            if unit is None:
                raise ValueError(context.unit_error(args["unit_id"]))
            if args.get("next_missing"):
                if set(args) != {"action", "unit_id", "next_missing"}:
                    raise ValueError("next_missing uses the exact coverage bounds and scale. Supply only unit_id.")
                args = next_missing_view(self.fact_root, context, task, unit)
            original, image = await calculate("render", render_review_view, context=context, unit=context.units()[unit],
                                              task_id=task, bbox=args.get("bbox"), scale=args.get("scale", 2),
                                              cached=True)
            view = persist_view(self.fact_root, context, task, original)
            if view["can_cite"]:
                coverage = source_coverage(self.fact_root, context, task)
                if coverage["complete"]:
                    view["coverage_id"] = coverage["coverage_id"]
            return [*_content(view), dict(type="image", mimeType="image/png", data=base64.b64encode(image).decode())]
        expected, independent, record = fact_count_evidence(
            self.gateway.store, task, context, self.gateway.expected, args.get("independent_review_id")
        )
        from pv_topology.tools.regions import source_errors

        registered = self.gateway.store.read_task(task)
        if (context.hashes != {key: row["sha256"] for key, row in registered["sources"].items()}
                or await calculate("review_inputs", source_errors, registered)):
            raise ValueError("INVENTORY_MISMATCH")
        result = await calculate(
            "review", review_sources, self.fact_root, context, raw, task_id=task,
            view_ids=args.get("view_ids"), coverage_id=args.get("coverage_id"),
            facts_digest=args["facts_digest"], basis=args["basis"], expected_count=expected,
            independent=independent, difference_basis=args.get("difference_basis", ""),
            replay_id=args.get("replay_id"), count_record=record, cached=True, persist=False,
        )
        if "pending_review" in result:
            persist_review(self.fact_root, result.pop("pending_review"))
        return result

    async def _propose(self, sandbox):
        raw = await sandbox.read("candidate.json")
        proposal = json.loads(raw)
        scripts = await sandbox.snapshot(scripts_only=True)
        script = await sandbox.read("analysis.py")
        replay: dict = {}
        await replay_scripts(self.gateway.settings, self.drawing.read_bytes(), "/inputs/drawing" + self.drawing.suffix.lower(),
                             replay, scripts, script, raw, references=self.references)
        experiment = isinstance(proposal, dict) and set(proposal) == {"base_candidate_id", "hypotheses"}
        if experiment:
            hypotheses = proposal["hypotheses"]
            if not isinstance(hypotheses, dict) or len(hypotheses) < 2 or any(not k.strip() for k in hypotheses):
                raise ValueError("Expected at least two named hypotheses")
            result = dict(experiment_id=uuid4().hex, base_candidate_id=proposal["base_candidate_id"], hypotheses={})
        else:
            result = await propose_candidate(self.gateway, proposal)
        root = self.output / "proposals" / (result["experiment_id"] if experiment else result["candidate_id"])
        root.mkdir(parents=True)
        (root / "scripts.tar.gz").write_bytes(scripts)
        (root / "candidate.json").write_bytes(raw)
        write_json_atomic(root / "replay.json", dict(replay, candidate_sha256=sha256(raw).hexdigest(),
                                                     scripts_sha256=sha256(scripts).hexdigest()))
        if experiment:
            base = proposal["base_candidate_id"]
            for index, (name, alternative) in enumerate(hypotheses.items()):
                if index:
                    self.budget.reserve_tool_call("lead")
                try:
                    if not isinstance(alternative, dict) or "base_candidate_id" in alternative:
                        raise ValueError("Each hypothesis must use the shared base and supply corrections or wiring_observations")
                    child = await propose_candidate(self.gateway, dict(alternative, base_candidate_id=base))
                except ValueError as error:
                    branch = {"error": str(error)[:1000]}
                else:
                    branch = await self._comparison(base, child)
                result["hypotheses"][name] = branch
                write_json_atomic(root / "comparison.json", result)
        return result

    async def _comparison(self, base, child):
        args = dict(candidate_a=base, candidate_b=child["candidate_id"])
        diff = await self.gateway.invoke("lead", "diff_candidates", args, self.gateway.units, automatic=True)
        if "error" in diff:
            raise ValueError(diff["error"])
        fields = ("candidate_id", "status", "open_issues", "unresolved_issues", "relations", "invalidations")
        return {
            **{key: child[key] for key in fields if key in child},
            "open_by_group": {g["group"]: g["open"] for g in child["issue_groups"]["groups"] if g["open"]},
            "issue_changes": diff["issue_changes"],
            "changed_regions": diff["inputs"]["changed_regions"],
            "changed_records": {key: sum(map(len, diff[key].values()))
                                for key in ("strings", "modules", "connections")},
        }

    async def _delegate(self, prompt):
        folder = self.output / "children" / uuid4().hex
        report = await run_experiment(self.drawing, folder, prompt, self.gateway.settings,
                                      budget=self.budget, audit=self.audit, references=self.references)
        result = {"experiment": folder.name, "conclusion": report["conclusion"],
                  "candidate": json.loads((folder / "candidate.json").read_bytes())}
        return [*_content(result), {"type": "image", "mimeType": "image/png",
                                    "data": base64.b64encode((folder / "evidence.png").read_bytes()).decode()}]

    async def _investigate(self, prompt):
        if isinstance(prompt, str):
            return await self._delegate(prompt)
        if not isinstance(prompt, list) or len(prompt) != 2 or not all(isinstance(p, str) and p.strip() for p in prompt):
            raise ValueError("Expected one prompt or two parallel prompts")
        tasks = [asyncio.create_task(self._delegate(item)) for item in prompt]
        try:
            first, second = await asyncio.gather(*tasks)
            return [*first, *second]
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _record_budget(self, events, request=None):
        if self.audit and (events or request):
            self.audit.record("runtime", "budget_decision", budget=self.budget.snapshot(),
                              changes=[e.get("milestone") or e.get("kind") or e["event"] for e in events],
                              reason=request["reason"] if request else None,
                              granted=request["granted"] if request else None,
                              sequence=request["sequence"] if request else None)

    async def invoke(self, name, args, sandbox):
        from .fact_feedback import operation_code

        facts = name == "drawing_facts"
        event = {"operation": name, "started": time()}
        if facts:
            event["action"] = args.get("action")
        kind = "fact_operation" if facts else "professional_operation"
        try:
            result = await self._invoke(name, args, sandbox)
        except asyncio.CancelledError:
            event.update(cancelled=time(), code="CANCELLED")
            raise
        else:
            if facts and "error" in result:
                result["code"] = operation_code(result["error"])
                event["code"] = result["code"]
            return result
        finally:
            if self.audit:
                self.audit.record("runtime", kind, **event, returned=time())

    async def _invoke(self, name, args, sandbox):
        raw = None
        prepared = None
        approve = name == "drawing_facts" and args.get("action") == "approve"
        started = monotonic()
        fragment = False
        try:
            if approve:
                if not self.prepared_digest or set(args) != {"action", "basis"}:
                    raise ValueError("approve 仅适用于本次 prepare 无阻断的原稿，且只传 action 和 basis。")
                coverage = source_coverage(self.fact_root, self._inventory, self.gateway._bound_task())
                if not coverage["complete"]:
                    raise ValueError("请先用 survey 补齐原图观察。")
                args = dict(action="review", facts_digest=self.prepared_digest,
                            coverage_id=coverage["coverage_id"], basis=args["basis"])
            if name == "drawing_facts" and "next_missing" in args and args["action"] != "view":
                raise ValueError("next_missing requires action=view")
            if name == "drawing_facts" and "file" in args:
                if args["action"] != "validate" or not workspace_file(args["file"], "json"):
                    raise ValueError("INVALID_DRAFT_PATH: file 仅用于 validate，需为工作区 JSON 相对路径")
                fragment = args["file"] != "facts.json"
            if name == "request_resources":
                result = await asyncio.to_thread(self.budget.request_resources, **args)
            elif name == "drawing_facts" and args["action"] in ("view", "survey", "coverage", "review"):
                if "scope" in args:
                    raise ValueError("Source evidence requires the entire submission")
                raw = await sandbox.read("facts.json", limit=MAX_FACT_FILE) if args["action"] == "review" else None
                result = await self._source_review(args, raw)
            elif name == "drawing_facts" and args["action"] == "submit":
                unexpected = sorted(set(args) - {"action", "review_id", "replay_id"})
                if unexpected or not args.get("review_id"):
                    raise ValueError(f"INVALID_SUBMISSION: 只提交整站。使用 review 返回的 submission 原值，"
                                     f"必填 action=submit 和 review_id，程序稿加 replay_id。多余字段 {unexpected}")
                result = await self.gateway.submit_facts(await sandbox.read("facts.json", limit=MAX_FACT_FILE), args["review_id"],
                                                         args.get("replay_id"))
            elif name == "drawing_facts" and args["action"] in ("prepare", "from_engine"):
                initialize = args["action"] == "prepare"
                if initialize:
                    if set(args) != {"action"} or self.gateway.settings.revision_finding or self.gateway.settings._fact_parent:
                        raise ValueError("prepare 只用于新任务，不能带其他参数。")
                    if not (await sandbox.operation({"op": "access", "path": "facts.json"})).get("error"):
                        raise ValueError("已存在 facts.json，使用 validate 验算现有稿。")
                    result = await self.tools["run_engine"].ainvoke({})
                    if "error" in result or result["investigation"]["pending"]:
                        return {"error": result.get("error") or result["guidance"]}
                if set(args) - {"action", "candidate_id"}:
                    raise ValueError("from_engine accepts only candidate_id")
                candidate_id = args.get("candidate_id")
                if candidate_id is not None and (not isinstance(candidate_id, str) or not candidate_id.strip()):
                    raise ValueError("candidate_id must be a non-empty string")
                from pv_topology.workflow.engine_facts import prepare_engine_facts
                from pv_topology.workspace.engine_proofs import save_engine_proof

                task_id = self.gateway._bound_task()
                exported, proof = await calculate_with_store(
                    "export_engine", prepare_engine_facts, self.gateway.store, task_id, candidate_id)
                save_engine_proof(self.gateway.store.root / "facts", proof)
                content = json.dumps(exported["facts"], ensure_ascii=False, allow_nan=False)
                if initialize:
                    relative = "facts.json"
                else:
                    relative = f"drafts/engine-{sha256(content.encode()).hexdigest()[:12]}.json"
                    await sandbox.operation({"op": "mkdir", "path": "drafts"})
                written = await sandbox.operation({"op": "write", "path": relative, "content": content,
                                                   "exclusive": initialize})
                if isinstance(written, dict) and written.get("error"):
                    raise ValueError(str(written["error"])[:500])
                result = {"file": relative, "summary": exported["summary"], "unresolved": exported["unresolved"],
                          "conversion_issues": exported["conversion_issues"], **draft_scope(exported["facts"])}
                if initialize:
                    prepared = result
                    raw = content.encode()
                    args = {"action": "validate"}
                    result = await self._drawing_facts("validate", raw, None, None, False)
            elif name == "drawing_facts" and args["action"] == "compare":
                if set(args) != {"action", "left", "right"} or not all(
                    workspace_file(args[key], "json") for key in ("left", "right")
                ):
                    raise ValueError("Compare requires left and right workspace JSON paths")
                result = await asyncio.to_thread(compare_outputs, await sandbox.read(args["left"], limit=MAX_FACT_FILE),
                                                 await sandbox.read(args["right"], limit=MAX_FACT_FILE))
            elif name == "drawing_facts" and args["action"] == "replay":
                if set(args) != {"action"}:
                    raise ValueError("Replay reads computations and scripts from the complete facts.json")
                raw = await sandbox.read("facts.json", limit=MAX_FACT_FILE)
                result = await replay_facts(self.gateway.settings, sandbox, await asyncio.to_thread(lambda: self._inventory),
                                            raw, task_id=self.gateway._bound_task(),
                                            output=self.fact_root, budget=self.budget)
            elif name == "drawing_facts":
                previous = None
                if "previous" in args:
                    if args["action"] != "validate" or not workspace_file(args["previous"], "json"):
                        raise ValueError("Validate requires a relative workspace JSON path for previous")
                    previous = await sandbox.read(args["previous"], limit=MAX_FACT_FILE)
                raw = await sandbox.read(args.get("file", "facts.json"), limit=MAX_FACT_FILE) if args["action"] == "validate" else None
                result = await self._drawing_facts(args["action"], raw, args.get("scope"), previous, fragment)
            elif name == "propose_candidate":
                result = await self._propose(sandbox)
            elif name == "delegate_investigation":
                result = await self._investigate(args["prompt"])
            else:
                result = await self.tools[name].ainvoke(args)
        except (ValueError, KeyError, TypeError) as exc:
            return {"error": str(exc)[:1500]}
        progress = result
        if name == "drawing_facts":
            action = args["action"]
            if action == "view":
                view = json.loads(result[0]["text"])
                progress = dict(view, action=action, unit_bbox=self._inventory.units()[view["unit_id"]]["bbox"])
            elif action in ("survey", "coverage", "submit"):
                progress = dict(result, action="coverage" if action == "survey" else action)
            elif action in ("validate", "review", "replay") and "verification" in result:
                progress = dict(result, action=action, raw=raw if result["facts_digest"] else None)
                progress.pop("source_coverage", None)
                if action == "review" and result.get("review_id"):
                    result["submission"] = {"action": "submit", "review_id": result["review_id"]}
                    if result.get("replay_id"):
                        result["submission"]["replay_id"] = result["replay_id"]
                if result["issues"]:
                    from pv_topology.engineering.facts import diagnostics
                    from pv_topology.engineering.fact_problems import feedback_from_problem_report

                    file = args.get("file", "facts.json") if action == "validate" else "facts.json"
                    grouped = diagnostics(result, doc=raw, file=file, limit=2)
                    result["feedback"] = {k: grouped[k] for k in ("summary", "prerequisites", "awaiting_replay")}
                    result["feedback"]["problems"] = feedback_from_problem_report(
                        grouped["problem_report"], groups=4, examples=2,
                    )
                    if not result["facts_digest"]:
                        result["clusters"] = grouped["clusters"]
                        result["feedback"]["clusters"] = [
                            dict(field=group["field"], relation_type=group["relation_type"], count=group["count"],
                                 reason=group["error_reason"][:240], example=group["pointers"][:1])
                            for group in grouped["clusters"][:5]
                        ]
                if self.audit:
                    self.audit.record("runtime", "fact_check", seconds=round(monotonic()-started, 4),
                                      elapsed_seconds=self.budget.snapshot()["elapsed_seconds"],
                                      **check_event(action, result, raw))
        if not fragment:
            events = self.budget.after_tool_call("lead", name, progress)
            self._record_budget(events, result if name == "request_resources" else None)
        if approve and "submission" in result:
            return await self.invoke(name, result["submission"], sandbox)
        if prepared:
            report_path = await sandbox.export(json.dumps(result, ensure_ascii=False).encode())
            result = dict(draft=prepared, validation_file=report_path, **highlights(result, prepared=prepared))
            if not result["summary"]["blocking"]:
                self.prepared_digest = result["facts_digest"]
                notes = []
                while not result["source_coverage"]["complete"]:
                    try:
                        survey = await self._source_review({"action": "survey"}, None)
                    except ValueError as exc:
                        result["survey_error"] = str(exc)[:500]
                        result["source_coverage"] = source_coverage(
                            self.fact_root, self._inventory, self.gateway._bound_task())
                        break
                    notes.extend(survey.pop("observations"))
                    result["source_coverage"] = survey
                    self._record_budget(self.budget.after_tool_call("lead", name, dict(survey, action="coverage")))
                result["observations"] = notes
                if result["source_coverage"]["complete"]:
                    result["next_action"] = (
                        "原图已全部逐幅查看，记录在 observations。对照本次返回的数量、推断和差异，"
                        "认可原稿就直接调用 drawing_facts(action=approve, basis=核对依据)。"
                        "只对具体矛盾追加调查，无须查询 coverage、survey、文件或 replay_id。"
                    )
        if isinstance(result, dict) and "error" in result:
            return result
        if name in {"extract", "commit_candidate"} and isinstance(result, str):
            result = json.loads(result)
        if name == "propose_candidate" and "hypotheses" not in result and result["open_issues"]:
            result["next_query"] = {"read_candidate": {"candidate_id": result["candidate_id"],
                                                       "section": "investigation"}}
        blocks = _content(result)
        for index, block in enumerate(blocks):
            if name == "view_unit" and block["type"] == "text":
                meta = _view_metadata(json.loads(block["text"]), isinstance(args["unit_id"], list))
                if meta.get("can_cite") and self.drawing:
                    source = self._inventory.unit_info(meta["unit_id"])
                    count = meta.get("overlapping_tiles", 1)
                    images = blocks[index + 1:index + 1 + count]
                    original = None
                    if source and len(images) == count and all(item["type"] == "image" for item in images):
                        original = await calculate(
                            "view_receipt", _returned_view, self._inventory if count > 1 else None, source, meta, images,
                        )
                    meta["can_cite"] = bool(original and original["can_cite"])
                    if meta["can_cite"]:
                        saved = persist_view(self.fact_root, self._inventory, self.gateway._bound_task(), original)
                        meta["view_id"] = saved["view_id"]
                        if index + 1 + count == len(blocks):
                            coverage = source_coverage(self.fact_root, self._inventory, self.gateway._bound_task())
                            if coverage["complete"]:
                                meta["coverage_id"] = coverage["coverage_id"]
                        changes = self.budget.after_tool_call(
                            "lead", "drawing_facts", dict(saved, action="view", unit_bbox=source["bbox"]),
                        )
                        self._record_budget(changes)
                block["text"] = json.dumps(meta, ensure_ascii=False)
            if block["type"] == "text" and len(block["text"]) > 16000:
                data = block["text"].encode()
                path = await sandbox.export(data)
                exported = {"file": path, "bytes": len(data), "hint": "用 Python 按需读取完整工具结果"}
                if name == "drawing_facts":
                    if isinstance(result, dict):
                        exported.update(highlights(result))
                    if prepared:
                        if "next_action" in result:
                            exported["next_action"] = result["next_action"]
                        exported.update(validation_file=report_path, facts_digest=result["facts_digest"],
                                        draft={k: prepared[k] for k in ("file", "summary", "membership_counts")})
                        if result.get("observations"):
                            exported["hint"] = "逐幅原图观察在 file 的 observations，读取后对照 source_counts 再签收。"
                elif name == "propose_candidate":
                    fields = ("candidate_id", "base_candidate_id", "experiment_id", "status",
                              "open_issues", "unresolved_issues", "next_query")
                    exported.update({key: result[key] for key in fields if key in result})
                elif name == "run_engine" and isinstance(result, dict):
                    for key in ("instructions", "guidance", "status", "strings", "membership_supported",
                                "label_bindings_supported"):
                        if key in result:
                            exported[key] = result[key]
                    if "investigation" in result:
                        scope = result["investigation"]
                        exported["investigation"] = {
                            key: scope[key] for key in ("total", "automatic", "extractable") if key in scope
                        }
                        if "pending" in scope:
                            exported["investigation"]["pending"] = len(scope["pending"])
                blocks[index] = _content(exported)[0]
        return {"content": blocks, "details": {}}


async def investigate(gateway: Gateway, budget, source, references, extra_tools, audit, *, instructions, skills, recovery_issues=()):
    settings = gateway.settings
    executable = pi_executable(settings)
    drawing = gateway.root / source
    context = gateway.drawing_inventory
    data = context.source
    path = "/inputs/" + context.filenames["main"]
    root = gateway.root / "pi"
    attempts = sorted(root.glob("attempt-*"))
    output = root / f"attempt-{len(attempts) + 1:06d}"
    output.mkdir(mode=0o700, parents=True)
    refs = sandbox_references(context)
    if parent := settings._fact_parent:
        refs["parent"] = ("/inputs/parent.json", json.dumps(parent.facts, ensure_ascii=False).encode())
    for index, (key, content) in enumerate(skills.items()):
        refs["skill:" + key] = (f"/inputs/skill{index}.md", content.encode())
    checkpoint = Checkpoint(output, sha256(data).hexdigest(), path, settings.sandbox_image, refs)
    checkpoint.binding["task_id"] = gateway._bound_task()
    checkpoint_paths = checkpoint.candidates(attempts)
    engine_active = (
        any(path.is_file() for path in checkpoint_paths)
        or gateway.receipt.exists() or gateway.delivery is not None
    )
    bridge = BookletTools(gateway, budget, extra_tools, drawing, output, audit, references=refs,
                          fact_root=gateway.root / "facts", engine_active=engine_active)
    report = {"status": "failed", "model": settings.vlm_model, "tools": [], "model_calls": 0, "sandboxes": []}

    def create(record):
        return drawing_sandbox(settings, data, path, record, references=refs)

    try:
        async with Workspace(create, report["sandboxes"], settings.sandbox_idle_seconds) as sandbox:
            inputs = {"main": path, **{key: location for key, (location, _) in refs.items()}}
            restored = await checkpoint.restore_latest(checkpoint_paths, sandbox)
            if restored is not None:
                report["restored"] = restored
            assert gateway.booklet is not None
            station: dict = {"engine_unit_ids": {
                row["unit_id"]: row.get("engine_unit_id", row["unit_id"]) for row in gateway.booklet["units"]
            }}
            if "inventory" in gateway.booklet:
                station["inventory"] = gateway.booklet["inventory"]
            prompt = (
                instructions
                + json.dumps({"inputs": inputs, "station": station,
                              "recovery_issues": recovery_issues,
                              "expected": gateway.expected, "revision": settings.revision_finding},
                             ensure_ascii=False, separators=(",", ":")))
            await _run_pi(executable, settings, sandbox, prompt, output, report, checkpoint,
                          gateway=gateway, tools=bridge, budget=budget, audit=audit)
        report["status"] = "accepted" if gateway.delivery else "incomplete"
        return report["conclusion"]
    finally:
        if audit:
            audit.record("runtime", "investigation_end", budget=budget.snapshot(), status=report["status"],
                         startup_seconds=[s["startup_seconds"] for s in report["sandboxes"] if "startup_seconds" in s])
        write_json_atomic(output / "report.json", report)
