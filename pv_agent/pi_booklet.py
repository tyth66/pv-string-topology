"""Pi access to the service-owned booklet and its evidence gates."""

import asyncio
import base64
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from langchain_core.utils.function_calling import convert_to_openai_tool

from pv_topology.tools.trials import bind_trial_electrical
from pv_topology.workspace.io import write_json_atomic
from pv_topology.workflow.evidence import _nonoverlay_view_matches, _validate_evidence

from .acceptance import booklet_acceptance
from .confirmations import review_requirements
from .gateway import Gateway
from .pi_runtime import _run_pi, pi_executable, replay_scripts, run_experiment
from .pi_sandbox import drawing_sandbox
from .pi_workspace import Checkpoint, Workspace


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


def _content(result):
    if not isinstance(result, list):
        return [{"type": "text", "text": result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)}]
    blocks = []
    for item in result:
        if item["type"] == "image_url":
            mime, encoded = item["image_url"]["url"].split(";base64,", 1)
            blocks.append({"type": "image", "mimeType": mime.removeprefix("data:"), "data": encoded})
        else:
            blocks.append(item)
    return blocks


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
        x, y, r, b = meta["bbox"]
        if r - x >= b - y:
            boxes = [[x, y, (x+r)/2, b], [(x+r)/2, y, r, b]]
        else:
            boxes = [[x, y, r, (y+b)/2], [x, (y+b)/2, r, b]]
        meta["next_views"] = [dict(request, bbox=box) for box in boxes]
    return meta


class BookletTools:
    def __init__(self, gateway, budget, extra_tools, drawing, output, audit, *, references=None):
        self.gateway = gateway
        self.budget = budget
        self.drawing = drawing
        self.output = output
        self.audit = audit
        self.references = references
        self.tools = {tool.name: tool for tool in [*gateway.available("lead"), *extra_tools]}
        self.schemas = [convert_to_openai_tool(tool)["function"] for tool in self.tools.values()]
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
                elif name == "propose_candidate":
                    fields = ("candidate_id", "base_candidate_id", "experiment_id", "status",
                              "open_issues", "unresolved_issues", "next_query")
                    exported.update({key: result[key] for key in fields if key in result})
                elif name in {"extract", "commit_candidate"} and isinstance(result, dict):
                    exported["acceptance"] = result["acceptance"]
                blocks[index] = _content(exported)[0]
        return {"content": blocks, "details": {}}


async def investigate(gateway: Gateway, budget, source, references, automatic, extra_tools, audit):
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
    checkpoint = Checkpoint(output, sha256(data).hexdigest(), path, settings.sandbox_image, refs)
    checkpoint.binding["task_id"] = gateway._bound_task()
    bridge = BookletTools(gateway, budget, extra_tools, drawing, output, audit, references=refs)
    report = {"status": "failed", "model": settings.vlm_model, "tools": [], "model_calls": 0, "sandboxes": []}

    def create(record):
        return drawing_sandbox(settings, data, path, record, references=refs)

    try:
        async with Workspace(create, report["sandboxes"], settings.sandbox_idle_seconds) as sandbox:
            inputs = {"main": path, **{key: location for key, (location, _) in refs.items()}}
            if previous:
                report["restored"] = await checkpoint.restore(previous, sandbox)
            acceptance = await bridge.acceptance() if gateway.receipt.exists() else None
            prompt = (
                "自主调查整册图纸，核对全部页面、组件归属、串联顺序和电气接入。可自由编程或调用 "
                "python -m pv_topology，源码在 /opt/pv。专业工具绑定服务任务，view_unit 只有 can_cite=true 的原图可引用。概览可按 next_views 参数逐项重读。"
                "先看 view_unit 原图，核对当前工作稿可调用 confirmation_requirements。"
                "其 relations 列出关系，needs_confirmation 标记待核实字段，full_views 和 crop_views 分别是已记录的整页和局部原图引用，不能用关系定位框代替原图引用。"
                "大型工具结果保存为工作区文件。关系较多时用 Python 读取该文件，"
                "核实各项依据后按 confirm_booklet 参数格式生成 confirmation.json，调用 confirm_from_file。"
                "处理待分类单元与冲突，按原图调用 confirm_booklet 确认每个单元和关系，再用 request_delivery 申请验收。"
                "根据校验反馈自行纠正，无法判定的关系按证据保留未决。\n"
                + json.dumps({"inputs": inputs, "booklet": gateway.booklet, "automatic": automatic,
                              "acceptance": acceptance,
                              "expected": gateway.expected, "revision": settings.revision_finding}, ensure_ascii=False))
            await _run_pi(executable, settings, sandbox, prompt, output, report, checkpoint,
                          gateway=gateway, tools=bridge, budget=budget, audit=audit)
        report["status"] = "accepted" if gateway.delivery else "incomplete"
        return report["conclusion"]
    finally:
        write_json_atomic(output / "report.json", report)
