"""Pi access to the service-owned booklet and its evidence gates."""

import asyncio
import base64
from copy import deepcopy
from functools import cached_property
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from langchain_core.utils.function_calling import convert_to_openai_tool

from pv_topology.contracts.facts import DrawingFacts
from pv_topology.tools.trials import bind_trial_electrical
from pv_topology.workflow.fact_replay import compare_outputs, workspace_file
from pv_topology.workflow.fact_validation import DrawingInventory, diagnose
from pv_topology.workflow.pdf_views import bisect_crop
from pv_topology.workspace.fact_sources import observe_drawing, review_sources, source_coverage, task_inventory
from pv_topology.workspace.io import write_json_atomic
from pv_topology.workflow.evidence import _nonoverlay_view_matches, _validate_evidence

from .acceptance import booklet_acceptance
from .confirmations import review_requirements
from .coverage import fact_count_evidence
from .fact_replay import replay_facts
from .gateway import Gateway
from .pi_review import _content
from .pi_runtime import _run_pi, pi_executable, replay_scripts, run_experiment
from .pi_sandbox import drawing_sandbox
from .pi_workspace import Checkpoint, Workspace


CORE_LEAD_TOOLS = frozenset({
    "view_unit", "query_primitives", "calibrate_region",
    "drawing_facts", "run_engine", "independent_review", "delegate_investigation",
})

# The legacy engine delivery state machine stays callable for historical tasks in this
# transition, but new model sessions can only submit engineering facts.
LEGACY_DELIVERY_TOOLS = frozenset({
    "request_delivery", "confirm_booklet", "confirm_from_file", "confirmation_requirements", "review_batches",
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
    if not overview or meta["overlay"] or meta["kind"] != "page":
        return meta
    request = {"unit_id": meta["unit_id"], "scale": 1}
    if batch:
        meta["next_views"] = [request]
    else:
        meta["next_views"] = [dict(request, bbox=crop) for crop in bisect_crop(meta["bbox"])]
    return meta


class BookletTools:
    def __init__(self, gateway, budget, extra_tools, drawing, output, audit, *, references=None, fact_root=None,
                 engine_active=False):
        self.gateway = gateway
        self.budget = budget
        self.drawing = drawing
        self.output = output
        self.fact_root = fact_root or output
        self.audit = audit
        self.references = references
        self.tools = {tool.name: tool for tool in [*gateway.available("lead"), *extra_tools]}
        self.schemas = [convert_to_openai_tool(tool)["function"] for tool in self.tools.values()]
        if drawing and drawing.suffix.lower() in {".pdf", ".dxf", ".dwg"}:
            self.schemas.append({
                "name": "drawing_facts",
                "description": "全册图纸独立验算。inventory 返回原图清单，schema 返回 drawing-facts/1 格式，"
                               "validate 检查 /workspace/facts.json，可用 scope 指定组串或关系 ID，按问题 next_views 回看原图。"
                               "可选 previous 传工作区旧版事实 JSON 相对路径，delta 按 issue_id 列出新增、持续、未再出现的问题。"
                               "view 按 unit_id 和可选 bbox、scale 返回原图和 view_id。"
                               "coverage 查询全册未查看区域，next_views 可逐条用于 view，has_more 时补查后重查。"
                               "review 用 coverage_id 或 view_ids、facts_digest、basis 确认原图，可带 replay_id。改判组串总数须 difference_basis 和 independent_review_id。"
                               "compare 用 left、right 比较两份计算输出 JSON 的事实路径和值，文件名相对工作区。"
                               "from_engine 将当前引擎工作稿或指定 candidate_id 导出为可编辑事实草稿，不覆盖 facts.json。"
                               "replay 按 facts.json 的 scripts 源码清单在干净沙箱复跑 computations，省略清单时带入全部 .py。用 submit 提交 review_id 和可选 replay_id 正式验收 facts.json。",
                "parameters": {"type": "object", "properties": {
                    "action": {"enum": ["inventory", "schema", "validate", "view", "coverage", "review", "from_engine", "compare", "replay", "submit"], "type": "string"},
                    "candidate_id": {"type": "string"},
                    "previous": {"type": "string"},
                    "left": {"type": "string"},
                    "right": {"type": "string"},
                    "scope": {"type": "string", "minLength": 1},
                    "unit_id": {"type": "string"},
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
            {"name": "confirmation_requirements",
             "description": "查阅工作稿关系和原图位置。summary 和 unconfirmed_units 始终覆盖整册。pending_only=true 仅列未确认或改稿后失效的关系。missing_views 可直接传给 view_unit 补看原图，仍需另行确认。",
             "parameters": {"type": "object", "properties": {"unit_id": {"type": "string"},
                                                           "pending_only": {"type": "boolean"}},
                            "additionalProperties": False}},
            {"name": "confirm_from_file",
             "description": "提交 /workspace/confirmation.json，格式与 confirm_booklet 参数完全一致。可用 Python 分批生成。仍需逐项检查原图和关系。",
             "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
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
        self.schemas = [schema for schema in self.schemas if schema["name"] not in LEGACY_DELIVERY_TOOLS]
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
            context = task_inventory(self.gateway.store.read_task(self.gateway._bound_task()))
        return revision_inventory(context, self.gateway.settings)

    def _drawing_facts(self, action, raw, scope, previous):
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
            return diagnose(raw, context=inventory, scope=scope, previous=previous, task_id=task_id,
                            engine_proofs=proofs, previous_engine_proofs=previous_proofs)
        raise ValueError("Unknown drawing_facts action")

    def _source_review(self, args, raw):
        context = self._inventory
        task = self.gateway._bound_task()
        if args["action"] == "coverage":
            if set(args) != {"action"}:
                raise ValueError("Coverage reads all recorded station views")
            return source_coverage(self.fact_root, context, task)
        if args["action"] == "view":
            view, image = observe_drawing(self.fact_root, context, task, args["unit_id"],
                                      bbox=args.get("bbox"), scale=args.get("scale", 2))
            return [*_content(view), dict(type="image", mimeType="image/png", data=base64.b64encode(image).decode())]
        expected, independent, record = fact_count_evidence(
            self.gateway.store, task, context, self.gateway.expected, args.get("independent_review_id")
        )
        return review_sources(self.fact_root, context, raw, task_id=task, view_ids=args.get("view_ids"),
                              coverage_id=args.get("coverage_id"),
                              facts_digest=args["facts_digest"], basis=args["basis"], expected_count=expected,
                              independent=independent, difference_basis=args.get("difference_basis", ""),
                              replay_id=args.get("replay_id"), count_record=record)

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

    async def acceptance(self):
        report = await asyncio.to_thread(
            booklet_acceptance, self.gateway.store, self.gateway._bound_task(), max_groups=1)
        if report["missing_fields"]:
            report["next_query"] = {"confirmation_requirements": {"pending_only": True}}
        return report

    async def invoke(self, name, args, sandbox):
        try:
            if name == "confirmation_requirements":
                task = self.gateway._bound_task()
                store = self.gateway.store
                if not self.gateway.receipt.exists():
                    return {"error": "Select a working station first"}
                result = await asyncio.to_thread(review_requirements, store, task, **args)
            elif name == "drawing_facts" and args["action"] in ("view", "coverage", "review"):
                if "scope" in args:
                    raise ValueError("Source evidence requires the entire submission")
                raw = await sandbox.read("facts.json") if args["action"] == "review" else None
                result = await asyncio.to_thread(self._source_review, args, raw)
            elif name == "drawing_facts" and args["action"] == "submit":
                if set(args) - {"action", "review_id", "replay_id"}:
                    raise ValueError("Submit requires the entire drawing")
                result = await self.gateway.submit_facts(await sandbox.read("facts.json"), args["review_id"],
                                                         args.get("replay_id"))
            elif name == "drawing_facts" and args["action"] == "from_engine":
                if set(args) - {"action", "candidate_id"}:
                    raise ValueError("from_engine accepts only candidate_id")
                candidate_id = args.get("candidate_id")
                if candidate_id is not None and (not isinstance(candidate_id, str) or not candidate_id.strip()):
                    raise ValueError("candidate_id must be a non-empty string")
                from pv_topology.workflow.engine_facts import export_engine_facts

                task_id = self.gateway._bound_task()
                exported = await asyncio.to_thread(export_engine_facts, self.gateway.store, task_id, candidate_id)
                content = json.dumps(exported["facts"], ensure_ascii=False, allow_nan=False)
                relative = f"drafts/engine-{sha256(content.encode()).hexdigest()[:12]}.json"
                await sandbox.operation({"op": "mkdir", "path": "drafts"})
                written = await sandbox.operation({"op": "write", "path": relative, "content": content})
                if isinstance(written, dict) and written.get("error"):
                    raise ValueError(str(written["error"])[:500])
                result = {"file": relative, "summary": exported["summary"], "unresolved": exported["unresolved"],
                          "conversion_issues": exported["conversion_issues"]}
            elif name == "drawing_facts" and args["action"] == "compare":
                if set(args) != {"action", "left", "right"} or not all(
                    workspace_file(args[key], "json") for key in ("left", "right")
                ):
                    raise ValueError("Compare requires left and right workspace JSON paths")
                result = await asyncio.to_thread(compare_outputs, await sandbox.read(args["left"]),
                                                 await sandbox.read(args["right"]))
            elif name == "drawing_facts" and args["action"] == "replay":
                if set(args) != {"action"}:
                    raise ValueError("Replay reads computations and scripts from the complete facts.json")
                result = await replay_facts(self.gateway.settings, sandbox, await asyncio.to_thread(lambda: self._inventory),
                                            await sandbox.read("facts.json"), task_id=self.gateway._bound_task(),
                                            output=self.fact_root, budget=self.budget)
            elif name == "drawing_facts":
                previous = None
                if "previous" in args:
                    if args["action"] != "validate" or not workspace_file(args["previous"], "json"):
                        raise ValueError("Validate requires a relative workspace JSON path for previous")
                    previous = await sandbox.read(args["previous"])
                raw = await sandbox.read("facts.json") if args["action"] == "validate" else None
                result = await asyncio.to_thread(self._drawing_facts, args["action"], raw, args.get("scope"), previous)
            elif name == "propose_candidate":
                result = await self._propose(sandbox)
            elif name == "delegate_investigation":
                result = await self._investigate(args["prompt"])
            else:
                if name == "confirm_from_file":
                    args = json.loads(await sandbox.read("confirmation.json"))
                    if not isinstance(args, dict) or "type" in args:
                        raise ValueError("Expected confirm_booklet arguments")
                    name = "confirm_booklet"
                result = await self.tools[name].ainvoke(args)
                if name in {"confirm_booklet", "request_delivery"} and isinstance(result, str):
                    result = json.loads(result)
        except (ValueError, KeyError, TypeError) as exc:
            return {"error": str(exc)[:1500]}
        self.budget.after_tool_call("lead", name, result)
        if isinstance(result, dict) and "error" in result:
            return result
        if name in {"extract", "commit_candidate"} and isinstance(result, str):
            result = dict(json.loads(result), acceptance=await self.acceptance())
        if name == "propose_candidate" and "hypotheses" not in result and result["open_issues"]:
            result["next_query"] = {"read_candidate": {"candidate_id": result["candidate_id"],
                                                       "section": "investigation"}}
        blocks = _content(result)
        for index, block in enumerate(blocks):
            if name == "view_unit" and block["type"] == "text":
                meta = _view_metadata(json.loads(block["text"]), isinstance(args["unit_id"], list))
                block["text"] = json.dumps(meta, ensure_ascii=False)
            if block["type"] == "text" and len(block["text"]) > 16000:
                data = block["text"].encode()
                path = await sandbox.export(data)
                exported = {"file": path, "bytes": len(data), "hint": "用 Python 按需读取完整工具结果"}
                if name == "confirmation_requirements":
                    exported["summary"] = result["summary"]
                elif name == "drawing_facts":
                    exported.update({k: result[k] for k in ("review_id", "replay_id", "facts_digest", "summary") if k in result})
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
                elif name in {"extract", "commit_candidate"} and isinstance(result, dict):
                    exported["acceptance"] = result["acceptance"]
                blocks[index] = _content(exported)[0]
        return {"content": blocks, "details": {}}


async def investigate(gateway: Gateway, budget, source, references, extra_tools, audit, *, instructions, skills, recovery_issues=()):
    settings = gateway.settings
    executable = pi_executable(settings)
    drawing = gateway.root / source
    data = drawing.read_bytes()
    path = "/inputs/drawing" + drawing.suffix.lower()
    root = gateway.root / "pi"
    attempts = sorted(root.glob("attempt-*"))
    previous = next((p for p in reversed(attempts) if (p / "checkpoint.zip").is_file()), None)
    output = root / f"attempt-{len(attempts) + 1:06d}"
    output.mkdir(mode=0o700, parents=True)
    refs = {key: (f"/inputs/ref{index}{Path(name).suffix.lower()}", (gateway.root / name).read_bytes())
            for index, (key, name) in enumerate(sorted(references.items()))}
    if parent := settings._fact_parent:
        refs["parent"] = ("/inputs/parent.json", json.dumps(parent.facts, ensure_ascii=False).encode())
    for index, (key, content) in enumerate(skills.items()):
        refs["skill:" + key] = (f"/inputs/skill{index}.md", content.encode())
    checkpoint = Checkpoint(output, sha256(data).hexdigest(), path, settings.sandbox_image, refs)
    checkpoint.binding["task_id"] = gateway._bound_task()
    engine_active = previous is not None or gateway.receipt.exists() or gateway.delivery is not None
    bridge = BookletTools(gateway, budget, extra_tools, drawing, output, audit, references=refs,
                          fact_root=gateway.root / "facts", engine_active=engine_active)
    report = {"status": "failed", "model": settings.vlm_model, "tools": [], "model_calls": 0, "sandboxes": []}

    def create(record):
        return drawing_sandbox(settings, data, path, record, references=refs)

    try:
        async with Workspace(create, report["sandboxes"], settings.sandbox_idle_seconds) as sandbox:
            inputs = {"main": path, **{key: location for key, (location, _) in refs.items()}}
            if previous:
                report["restored"] = await checkpoint.restore(previous, sandbox)
            acceptance = await bridge.acceptance() if gateway.receipt.exists() else None
            assert gateway.booklet is not None
            prompt = (
                instructions
                + json.dumps({"inputs": inputs, "station": {k: gateway.booklet[k] for k in ("inventory", "units")
                                                          if k in gateway.booklet},
                              "acceptance": acceptance, "recovery_issues": recovery_issues,
                              "expected": gateway.expected, "revision": settings.revision_finding}, ensure_ascii=False))
            await _run_pi(executable, settings, sandbox, prompt, output, report, checkpoint,
                          gateway=gateway, tools=bridge, budget=budget, audit=audit)
        report["status"] = "accepted" if gateway.delivery else "incomplete"
        return report["conclusion"]
    finally:
        write_json_atomic(output / "report.json", report)
