"""Investigate published drawings in a clean Pi workspace. Only return source locators."""

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from typing import Any

from pv_topology.contracts.drawing import encode
from pv_topology.tools.access_evidence import access_tables, verify_access
from pv_topology.tools.comparison import association_findings, association_trial, occupancy_report
from pv_topology.tools.inverter_evidence import model_candidates, verify_models
from pv_topology.tools.plan_evidence import plan_candidates

from . import association_review
from .association_review import ReviewIncomplete
from .budget import TaskBudgetExceeded
from .model_errors import PiModelError
from .pi_review import read_blocks
from .pi_runtime import run_experiment


PROMPT = """调查已验收拓扑的逆变器身份和接入顺序缺口。先用程序读取 /inputs/case.json 的 evidence_types。
findings 按图纸 UID 列出数量差异、未决候选和已关联的设计差异，可按 evidence_refs 回查原图。
每类的 targets 指向 case 中的核查清单，check 说明原图核查方法，locator 给出单条定位格式。
从 units 查文件和页码（从1起），station.json 查完整拓扑和证据，devices.json 仅用于对照，数组位置无意义。
截图展示原图依据和异常。candidate.json 为非空对象，键为所选证据类型，值为已核实定位的数组。
可调用 preview_association 核验当前 candidate.json 并试算，针对剩余候选继续查原图。
每台每类最多一条，无法核实则省略，全部未决时提交所查类型的空数组。服务独立核实并计算关联。
"""


@dataclass(frozen=True)
class EvidenceSource:
    needed: Callable[[Any], bool]
    prepare: Callable[[Any], tuple[list, Callable[[list], dict]]]
    targets: str
    locator: dict | str
    check: str

    def contract(self):
        return dict(targets=self.targets, locator=self.locator, check=self.check)


def _models(context):
    def verify(rows):
        return {"inverter_models": verify_models(context.snapshot, context.original_files, rows)}

    return list(model_candidates(context.snapshot, context.original_files)), verify


def _access(context):
    codes = {i["uid"]: i["original_code"] for i in context.snapshot.topology["inverters"]}
    gaps = [
        dict(inverter_uid=key, code=codes[key], unit_uid=unit, terminals=len(ports),
             unresolved_connection_order=[r["original_code"] for r in rows.values() if r["connection_order"] is None])
        for key, unit, ports, rows in access_tables(context.snapshot)
    ]

    def verify(rows):
        orders = verify_access(context.snapshot, context.original_files, rows)
        return {"orders": orders} if orders else {}

    return gaps, verify


def _plans(context):
    plans = list(plan_candidates(context.snapshot, context.original_files, context.devices, context.mapping))

    def verify(rows):
        if not rows:
            return {}
        scopes = list(context.mapping["observations"].get("inverter_scopes", []))
        partitions = []
        for i, locator in enumerate(rows):
            matches = [facts for item, facts in plans if item["locator"] == locator]
            if len(matches) != 1 or any(s in scopes for s in matches[0]["inverter_scopes"]):
                raise ValueError(f"plans[{i}]: expected a unique verified wiring and overview locator")
            scopes.extend(matches[0]["inverter_scopes"])
            partitions.extend(matches[0].get("route_partitions", []))
        return {"inverter_scopes": scopes, **({"route_partitions": partitions} if partitions else {})}

    targets = []
    for item, _ in plans:
        if "pending" in item:
            item = dict(item, claim="inverter_identity", review_if_omitted=(
                f"{item['code']} 只核查逆变器身份。{', '.join(item['pending'])} 的接线归属不影响身份核查，仍保留未决。"
                "若两页框号和整组串标已核实，请提交该定位并截图展示框号。身份仍不明确可继续省略。"
            ))
        targets.append(item)
    return targets, verify


def _pdf_candidates(context):
    return (any(unit["kind"] == "pdf_page" for unit in context.snapshot.evidence["units"])
            and any(inv["status"] == "candidate" for inv in context.mapping["inverters"].values()))


SOURCES = {
    "models": EvidenceSource(
        _pdf_candidates, _models, "model_candidates",
        dict(unit_uid="页UID", code_word="编号词下标", model_words=["型号各词下标"]),
        "核对原图型号完整性、换行和后缀。可复用候选定位，词下标按 PyMuPDF get_text('words') 默认顺序从0起。",
    ),
    "access": EvidenceSource(
        lambda context: any(access_tables(context.snapshot)), _access, "order_gaps",
        dict(inverter_uid="逆变器UID", unit_uid="页UID", marker_words=["各端子对应组串编号词下标"]),
        "检查接入表重号、缺号与预留。按端子物理顺序列全 PyMuPDF get_text('words') 零基下标，含空闲 / 和重号，排除无端子编号的占位列。试算会跨页复核成对重号，推断依据见 inferred_orders。",
    ),
    "plans": EvidenceSource(
        _pdf_candidates, _plans, "plan_candidates", "locator",
        "用原样 locator 中的证据 UID 查 station.json 的 evidence.evidence，按页和 bbox 放大核对接线图与总图框号及整组串标。"
        "单台只确认身份，pending 仍未决。若含 frames 和 routes，逐对核对两页框号，按 seqnos 查争议走线，"
        "检查分区、线色和连续后缀，截图展示重号及两区对照。充分才提交整个 locator，保留印刷原号。",
    ),
}


def has_work(context):
    return any(source.needed(context) for source in SOURCES.values())


def _inputs(context):
    snapshot = context.snapshot
    sources = {s["uid"]: s["sha256"] for s in snapshot.evidence["sources"]}
    originals = {sha256(data).hexdigest(): (Path(name).suffix.lower(), data)
                 for name, data in sorted(context.original_files.items())}
    if not sources or set(sources.values()) != originals.keys():
        raise ReviewIncomplete("Original drawings do not match the accepted snapshot")
    files = {uid: originals[digest] for uid, digest in sources.items()}
    primary = next((key for key, (ext, _) in files.items() if ext == ".pdf"), next(iter(files)))
    suffix, drawing = files.pop(primary)
    paths = {primary: "/inputs/drawing" + suffix}
    refs = {}
    for index, (key, (ext, data)) in enumerate(files.items()):
        paths[key] = f"/inputs/ref{index}{ext}"
        refs[key] = (paths[key], data)
    case = occupancy_report(snapshot, context.devices, context.drawing_version)
    case["findings"] = association_findings(snapshot, context.devices, context.mapping)
    case["units"] = [dict(uid=u["uid"], file=paths[u["source_uid"]], page=u["page"], layout=u["layout"])
                     for u in snapshot.evidence["units"]]
    case["evidence_types"] = {name: source.contract() for name, source in SOURCES.items()}
    verifiers = {}
    for name, source in SOURCES.items():
        case[source.targets], verifiers[name] = source.prepare(context)
    devices = [
        dict(id=inv["id"], name=inv.get("name"), sn=inv.get("sn"), model=inv.get("model"),
             mppts=[dict(id=m["id"], mpptNo=m["mpptNo"], strings=[
                 dict(id=s["id"], stringNo=s["stringNo"], isMain=s["isMain"], componentCount=s.get("componentCount"))
                 for s in m["strings"]]) for m in inv["mppts"]])
        for inv in context.devices.inverters
    ]
    for name, body in (("case", case), ("station", snapshot.bodies()), ("devices", devices)):
        refs[name] = (f"/inputs/{name}.json", encode(body))
    return suffix, drawing, refs, verifiers, case


def _verify(candidate, verifiers):
    if not isinstance(candidate, dict):
        raise ValueError("Expected a locator object")
    if not candidate or candidate.keys() - verifiers.keys():
        raise ValueError(f"Expected only {sorted(verifiers)} locators, got {sorted(candidate)}")
    findings: dict = {}
    for name, verify in verifiers.items():
        rows = candidate.get(name, [])
        if not isinstance(rows, list):
            raise ValueError(f"Expected {name} locators as an array")
        facts = verify(rows)
        overlap = findings.keys() & facts.keys()
        if overlap:
            raise ValueError(f"Conflicting evidence for {sorted(overlap)}")
        findings.update(facts)
    return findings


class AssociationTools:
    schemas = [{
        "name": "preview_association",
        "description": "只读核验 /workspace/candidate.json 的原图定位，从初始状态重新试算。"
                       "file 含逐串候选依据、排除与待查字段、挂接和撤销、等价组及证据引用。试算不会提交或累加。",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    }]

    def __init__(self, context, verifiers):
        self.context = context
        self.verifiers = verifiers

    async def invoke(self, name, args, sandbox):
        if name != "preview_association" or args:
            return {"error": "Expected preview_association without arguments"}
        try:
            raw = await sandbox.read("candidate.json")
            facts = _verify(json.loads(raw), self.verifiers)
            mapping = self.context.preview(facts)
        except ValueError as exc:
            return {"error": str(exc)[:1200]}
        trial = association_trial(self.context.snapshot, self.context.devices, self.context.mapping, mapping)
        summary = mapping["summary"]
        result = dict(candidate_sha256=sha256(raw).hexdigest(), mapping_id=mapping["mapping_id"],
                      confirmed_strings=summary["confirmed_strings"], attached_modules=summary["attached_modules"],
                      candidate_strings=len(summary["candidate_device_strings"]),
                      unmatched_strings=len(summary["unmatched_device_strings"]),
                      unresolved_inverters=len(summary["unresolved_device_inverters"]),
                      inverter_groups=len(trial["inverter_groups"]),
                      attachment_changes=len(trial["attachment_changes"]),
                      revoked_strings=sum(change["before"] is not None
                                          for change in trial["attachment_changes"].values()))
        file = await sandbox.export(encode(trial))
        return {"content": [{"type": "text", "text": json.dumps(dict(result, file=file))}], "details": result}


class InvestigationProgress:
    """The last complete turn and the calls reserved since then share one fenced SQL update."""

    def __init__(self, context, scope, settings):
        self.context = context
        self.settings = settings
        previous = context.review_checkpoint
        self.state = {
            "pi_pending": scope,
            "model_calls": previous.get("model_calls", 0),
            "tool_calls": previous.get("tool_calls", 0),
            "round": 0,
            "deadline": time() + settings.task_timeout_seconds,
            "checks": [],
            "trials": [],
        }
        if previous.get("pi_pending") == scope:
            self.state = dict(previous)

    def reserve(self, counter):
        limit = self.settings.max_model_calls if counter == "model_calls" else self.settings.max_tool_calls
        used = self.state[counter]
        if used >= limit:
            raise TaskBudgetExceeded(counter, limit=limit, used=used, detail=f"Pi {counter} budget exceeded")
        self.state[counter] += 1
        self.context.save_review(dict(self.state))

    def commit(self, path, checks, *, trials):
        self.state.update(workspace=self.context.save_workspace(path), checks=list(checks), trials=list(trials))
        self.context.save_review(dict(self.state))

    def next_window(self):
        if "workspace" not in self.state or self.state["round"] >= self.settings.recovery_max_attempts:
            raise ReviewIncomplete(f"Pi association timed out: experiment limit {self.settings.task_timeout_seconds:g}s")
        self.state["round"] += 1
        self.state["deadline"] = time() + self.settings.task_timeout_seconds
        self.context.save_review(dict(self.state))

    async def run(self, source, references, validate, tools):
        while True:
            if self.state["model_calls"] >= self.settings.max_model_calls:
                raise ReviewIncomplete("Pi model budget exceeded")
            if self.state["tool_calls"] >= self.settings.max_tool_calls:
                raise ReviewIncomplete("Pi tool budget exceeded")
            if time() >= self.state["deadline"]:
                self.next_window()
            resume = None
            if "workspace" in self.state:
                resume = source.parent
                self.context.restore_workspace(self.state["workspace"], resume / "checkpoint.zip")
            remaining = self.state["deadline"] - time()
            if remaining <= 0:
                self.next_window()
                continue
            settings = self.settings.model_copy(update={"task_timeout_seconds": remaining})
            output = source.parent / f"experiment-{self.state['round']}"
            try:
                report = await run_experiment(source, output, PROMPT, settings, references=references,
                                              validate_candidate=validate, tools=tools, progress=self, resume_from=resume)
            except TimeoutError as exc:
                if time() < self.state["deadline"]:
                    detail = str(exc) or f"experiment limit {self.settings.task_timeout_seconds:g}s"
                    raise ReviewIncomplete(f"Pi association timed out: {detail}") from exc
                self.next_window()
                continue
            except (TaskBudgetExceeded, ValueError) as exc:
                raise ReviewIncomplete(f"Pi association experiment incomplete: {exc}") from exc
            return self.context.save_experiment(output), report["model_calls"]


async def review(context, settings):
    async def read(blocks):
        return await read_blocks(settings, blocks, role="association-reviewer")

    try:
        if has_work(context):
            return await investigate(context, settings)
        return await association_review.investigate(
            context, read, max_calls=settings.max_model_calls,
            model_identity=("pi", settings.vlm_base_url, settings.vlm_model, settings.vlm_max_tokens),
        )
    except PiModelError as exc:
        raise ReviewIncomplete(str(exc)) from exc


async def investigate(context, settings):
    suffix, drawing, refs, verifiers, case = _inputs(context)
    models = case["model_candidates"]
    # A complete set of anchored, non-overlapping model cells has no locator choices left for Pi.
    if (models and not context.review_checkpoint
            and not any(case[s.targets] for name, s in SOURCES.items() if name != "models")
            and len({r["code"] for r in models}) == len(models) == len(context.snapshot.topology["inverters"])):
        locators = [row["locator"] for row in models]
        words = [(r["unit_uid"], index) for r in locators for index in r["model_words"]]
        if len(set(words)) == len(words):
            return verifiers["models"](locators)
    scope = sha256(encode([context.run_id, context.drawing_version, context.devices.version,
                           settings.vlm_base_url, settings.vlm_model, settings.vlm_max_tokens, settings.sandbox_image,
                           PROMPT, case["evidence_types"]])).hexdigest()

    findings: dict
    state: dict = {"pi_scope": scope}

    def validate(candidate):
        nonlocal findings
        findings = _verify(candidate, verifiers)
        locators = {name: candidate.get(name, []) for name in verifiers}
        state.update(locators, locator_sha256=sha256(encode(locators)).hexdigest())
        omitted = [item["review_if_omitted"] for name, source in SOURCES.items()
                   for item in case[source.targets] if "review_if_omitted" in item and item["locator"] not in locators[name]]
        return "\n".join(omitted) or None

    previous = context.review_checkpoint
    if previous.get("pi_scope") == scope:
        metadata = {"pi_scope", "locator_sha256", "experiment", "model_calls"}
        if previous.keys() != metadata | verifiers.keys():
            raise ReviewIncomplete("Invalid Pi evidence checkpoint fields")
        try:
            validate({name: previous[name] for name in verifiers})
        except ValueError as exc:
            raise ReviewIncomplete(f"Invalid original PDF evidence: {exc}") from exc
        if state["locator_sha256"] != previous["locator_sha256"]:
            raise ReviewIncomplete("Changed Pi evidence checkpoint locators")
        state.update(experiment=previous["experiment"], model_calls=previous["model_calls"])
    else:
        with TemporaryDirectory(prefix="pv-association-") as temp:
            source = Path(temp) / ("drawing" + suffix)
            source.write_bytes(drawing)
            progress = InvestigationProgress(context, scope, settings)
            experiment, calls = await progress.run(source, refs, validate, AssociationTools(context, verifiers))
            state.update(experiment=experiment, model_calls=calls)
    context.save_review(state)
    return findings
