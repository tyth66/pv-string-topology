"""Closed submission format for independent drawing observations."""
from __future__ import annotations

import json
import math
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .artifacts import fingerprint
from .units import UNIT_DECISIONS, UNIT_ROLES


Text = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]
Refs = Annotated[list[Text], Field(min_length=1)]
Positive = Annotated[int, Field(gt=0)]
Point = Annotated[list[float], Field(min_length=2, max_length=2)]
Method = Literal["observed", "computed", "reasoned"]
T = TypeVar("T")


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Observation(Record):
    refs: Refs
    basis: Text


class Survey(Observation):
    unit_id: Text
    roles: Refs
    decision: Text
    duplicate_of: Text | None = None

    @model_validator(mode="after")
    def check_survey(self):
        if self.decision not in UNIT_DECISIONS or not set(self.roles) <= set(UNIT_ROLES):
            raise ValueError("Invalid survey role or decision")
        return self


class Evidence(Record):
    id: Text
    unit_id: Text
    bbox: Annotated[list[float], Field(min_length=4, max_length=4)]
    entity_handles: Refs | None = None
    seqnos: Annotated[list[Annotated[int, Field(ge=0)]], Field(min_length=1)] | None = None
    observation: Text


class Entity(Record):
    id: Text
    refs: Refs
    original_code: Text | None = None


class Module(Entity):
    kind: Literal["module"]
    polygon: Annotated[list[Point], Field(min_length=3)]


class String(Entity):
    kind: Literal["string"]
    declared_module_count: Positive | None = None
    inferred_code: Text | None = None
    label_status: Literal["observed", "inferred"] | None = None
    label_basis: Text | None = None

    @model_validator(mode="after")
    def check_label(self):
        if self.label_status == "inferred":
            if self.inferred_code is None or self.label_basis is None:
                raise ValueError("An inferred string label requires inferred_code and label_basis")
        elif self.inferred_code is not None or self.label_basis is not None:
            raise ValueError("Only inferred string labels carry inferred_code or label_basis")
        return self


class Equipment(Entity):
    kind: Literal["inverter", "mppt", "terminal"]
    polygon: Annotated[list[Point], Field(min_length=3)] | None = None
    name: Text | None = None
    model: Text | None = None
    usage_status: Literal["used", "unused", "unknown"] | None = None

    @model_validator(mode="after")
    def check_equipment(self):
        if self.kind != "inverter" and (self.name is not None or self.model is not None):
            raise ValueError("Only inverters carry name or model")
        return self


class Judgment(Observation, Generic[T]):
    status: Literal["confirmed", "unresolved"]
    value: T | None
    method: Method | None = None

    @model_validator(mode="after")
    def check_status(self):
        if (self.value is None) != (self.status == "unresolved"):
            raise ValueError("Only unresolved judgments have null values")
        return self


class Edge(Record):
    start: Text = Field(alias="from")
    to: Text
    refs: Refs


class Relation(Record):
    id: Text
    subject: Text


class Series(Relation):
    kind: Literal["series"]
    membership: Judgment[Refs]
    order: Judgment[Refs]
    edges: list[Edge]


class Position(Judgment[Positive]):
    direction: Text | None = None

    @model_validator(mode="after")
    def check_direction(self):
        if self.status == "confirmed" and not self.direction:
            raise ValueError("Confirmed connection order requires a direction")
        return self


class Connection(Relation):
    kind: Literal["string_connections"]
    inverter: Judgment[Text]
    mppt: Judgment[Text]
    terminal: Judgment[Text]
    connection_order: Position | None = None


class Parent(Relation):
    kind: Literal["mppt_inverters", "terminal_mppts"]
    target: Judgment[Text]


class AccessSurvey(Observation):
    inverter_id: Text | None = Field(default=None, description="分逆变器调查，省略时为整站摘要")
    field: Literal["access_diagram"]
    value: Literal["present", "absent", "pending"]


class Gap(Record):
    target: Text
    field: Text
    refs: Refs
    candidates: list[Text]
    attempts: Refs
    reason: Text


class Computation(Record):
    """采纳计算。program 在干净沙箱复跑工作区源码；engine 引用服务端保存的引擎证明。"""

    id: Text
    source: Literal["program", "engine"] | None = None
    archive: Text | None = Field(default=None, description="scripts 表示采纳的 .py 源码归档", examples=["scripts"])
    argv: Refs | None = Field(default=None, description="python、工作区相对脚本路径及参数，不经 shell 展开", examples=[["python", "analysis.py"]])
    lock: Text | None = Field(default=None, description="sandbox 绑定复跑镜像、引擎和 Python 包版本", examples=["sandbox"])
    inputs: Refs | None = Field(default=None, description="按清单顺序列出全部原图文件名", examples=[["drawing.pdf"]])
    outputs: Refs | None = Field(default=None, description="根目录下单个 JSON 文件，不能用 facts.json", examples=[["computed.json"]])
    proof_id: Text | None = Field(default=None, description="engine 计算引用的服务端引擎证明 ID")
    fact_paths: Refs = Field(description="/集合/局部 ID/字段，判断取 value，edges 取有向端点对数组",
                             examples=[["/relations/R1/membership", "/relations/R1/order"]])

    @model_validator(mode="after")
    def check_source(self):
        source = self.source or "program"
        program_fields = (self.archive, self.argv, self.lock, self.inputs, self.outputs)
        if source == "program":
            if any(value is None for value in program_fields):
                raise ValueError("Program computations require archive, argv, lock, inputs and outputs")
            if self.proof_id is not None:
                raise ValueError("Only engine computations declare proof_id")
        else:
            if self.source != "engine" or self.proof_id is None:
                raise ValueError("Engine computations require source=engine and proof_id")
            if any(value is not None for value in program_fields):
                raise ValueError("Engine computations cannot declare program replay fields")
        return self


class DrawingFacts(Record):
    protocol: Literal["drawing-facts/1", "drawing-facts/2"] = Field(alias="schema")
    inventory_id: Text
    parent: Text | None
    survey: list[Survey]
    evidence: list[Evidence]
    objects: list[Annotated[Module | String | Equipment, Field(discriminator="kind")]]
    relations: list[Annotated[Series | Connection | Parent, Field(discriminator="kind")]]
    claims: list[AccessSurvey]
    gaps: list[Gap]
    computations: list[Computation]
    scripts: Refs = Field(default_factory=list, description="采纳的全部 Python 源码相对路径，包含入口及依赖。省略时复跑工作区全部 .py 文件。")


def _unique(pairs):
    row = {}
    for key, value in pairs:
        if key in row:
            raise ValueError(f"Duplicate JSON key: {key}")
        row[key] = value
    return row


def upgrade_facts(raw: str | bytes) -> dict:
    """Migrate the envelope only. Source checks, missing ranks and gaps stay pending."""
    doc = parse_facts(raw)
    doc["schema"] = "drawing-facts/2"
    return doc


def parse_facts(raw: str | bytes) -> dict:
    value = json.loads(raw, object_pairs_hook=_unique)
    return DrawingFacts.model_validate(value).model_dump(by_alias=True, exclude_unset=True)


def parse_replay_output(raw: bytes) -> dict:
    values = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(values, dict):
        raise ValueError("Expected a JSON object mapping fact paths to computed values")
    # Reject non-finite values before comparison or storage.
    json.dumps(values, allow_nan=False)
    for value in values.values():
        validate_replay_hints(value)
    return values


def _replay_point(value, field):
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError(f"REPLAY_HINT_INVALID: {field} must contain two coordinates")
    if any(isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(item)
           for item in value):
        raise ValueError(f"REPLAY_HINT_INVALID: {field} must contain finite numbers")


def _replay_bbox(value):
    if not isinstance(value, list) or len(value) != 4:
        raise ValueError("REPLAY_HINT_INVALID: bbox must contain four coordinates")
    if any(isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(item)
           for item in value):
        raise ValueError("REPLAY_HINT_INVALID: bbox must contain finite numbers")
    if value[0] >= value[2] or value[1] >= value[3]:
        raise ValueError("REPLAY_HINT_INVALID: bbox must have positive width and height")


def _replay_seqno(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("REPLAY_HINT_INVALID: seqno must be a non-negative integer")


def validate_replay_hints(result) -> None:
    """Validate the optional, closed hint wrapper without consulting source drawings."""
    if not isinstance(result, dict) or "hints" not in result:
        return
    if result.keys() != {"value", "identity", "hints"}:
        raise ValueError("REPLAY_HINT_INVALID: hinted results require exactly value, identity and hints")
    hints = result["hints"]
    if not isinstance(hints, list) or not hints:
        raise ValueError("REPLAY_HINT_INVALID: hints must be a non-empty list")
    for hint in hints:
        if not isinstance(hint, dict):
            raise ValueError("REPLAY_HINT_INVALID: each hint must be an object")
        kind = hint.get("kind")
        if kind not in {"text", "segment", "curve", "outline", "junction", "terminal", "continuation"}:
            raise ValueError(f"REPLAY_HINT_INVALID: unknown hint kind {kind!r}")
        if kind == "continuation":
            allowed = {"kind", "unit_ids", "points"}
        elif kind == "junction":
            allowed = {"kind", "unit_id", "point", "seqnos"}
        else:
            allowed = {
                "text": {"kind", "unit_id", "bbox", "text"},
                "segment": {"kind", "unit_id", "seqno", "points"},
                "curve": {"kind", "unit_id", "seqno", "points"},
                "outline": {"kind", "unit_id", "bbox", "module_id"},
                "terminal": {"kind", "unit_id", "bbox", "text"},
            }[kind]
        if not set(hint) <= allowed:
            raise ValueError(f"REPLAY_HINT_INVALID: unexpected fields for {kind} hint")
        if kind == "continuation":
            unit_ids = hint.get("unit_ids")
            if (not isinstance(unit_ids, list) or len(unit_ids) != 2
                    or any(not isinstance(item, str) or not item.strip() for item in unit_ids)
                    or unit_ids[0] == unit_ids[1]):
                raise ValueError("REPLAY_HINT_INVALID: continuation requires two distinct unit_ids")
            points = hint.get("points")
            if not isinstance(points, list) or len(points) != 2:
                raise ValueError("REPLAY_HINT_INVALID: continuation requires two endpoint points")
            for index, point in enumerate(points):
                _replay_point(point, f"points[{index}]")
            continue

        unit_id = hint.get("unit_id")
        if not isinstance(unit_id, str) or not unit_id.strip():
            raise ValueError("REPLAY_HINT_INVALID: unit_id must be a non-empty string")
        if kind in {"text", "outline", "terminal"}:
            if "bbox" not in hint:
                raise ValueError(f"REPLAY_HINT_INVALID: {kind} hint requires bbox")
            _replay_bbox(hint["bbox"])
        if kind in {"text", "terminal"} and "text" in hint:
            if not isinstance(hint["text"], str) or not hint["text"].strip():
                raise ValueError(f"REPLAY_HINT_INVALID: {kind} hint text must be non-empty")
        if kind == "outline" and "module_id" in hint:
            if not isinstance(hint["module_id"], str) or not hint["module_id"].strip():
                raise ValueError("REPLAY_HINT_INVALID: module_id must be a non-empty string")
        if kind in {"segment", "curve"}:
            if "seqno" not in hint:
                raise ValueError(f"REPLAY_HINT_INVALID: {kind} hint requires seqno")
            _replay_seqno(hint["seqno"])
            if "points" in hint:
                points = hint["points"]
                if not isinstance(points, list) or (kind == "segment" and len(points) != 2):
                    raise ValueError(f"REPLAY_HINT_INVALID: {kind} points have the wrong length")
                if kind == "curve" and len(points) < 2:
                    raise ValueError("REPLAY_HINT_INVALID: curve points require at least two samples")
                for index, point in enumerate(points):
                    _replay_point(point, f"points[{index}]")
        if kind == "junction":
            if "point" not in hint:
                raise ValueError("REPLAY_HINT_INVALID: junction hint requires point")
            _replay_point(hint["point"], "point")
            if "seqnos" in hint:
                seqnos = hint["seqnos"]
                if not isinstance(seqnos, list) or len(seqnos) != 2 or seqnos[0] == seqnos[1]:
                    raise ValueError("REPLAY_HINT_INVALID: junction seqnos require two distinct paths")
                for seqno in seqnos:
                    _replay_seqno(seqno)


def normalized_facts(doc: dict) -> dict:
    """Normalize sets, retaining ordered paths, geometry and program arguments."""
    def normalized(value, field=""):
        if isinstance(value, dict):
            return {k: normalized(v, "membership" if field == "membership" and k == "value" else k)
                    for k, v in value.items()}
        if isinstance(value, list):
            items = [normalized(item) for item in value]
            if field in {"refs", "membership", "roles", "seqnos", "entity_handles", "candidates", "scripts"}:
                return sorted(items)
            if field in {"objects", "relations", "evidence", "computations"}:
                return sorted(items, key=lambda item: item["id"])
            if field in {"survey", "claims", "gaps", "edges"}:
                return sorted(items, key=fingerprint)
            return items
        return value

    return normalized(doc)


def facts_digest(doc: dict) -> str:
    return fingerprint(normalized_facts(doc))
