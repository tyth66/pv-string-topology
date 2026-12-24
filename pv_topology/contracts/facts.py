"""Closed submission format for independent drawing observations."""
from __future__ import annotations

import json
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
    direction: Text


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
    protocol: Literal["drawing-facts/1"] = Field(alias="schema")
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


def parse_facts(raw: str | bytes) -> dict:
    value = json.loads(raw, object_pairs_hook=_unique)
    return DrawingFacts.model_validate(value).model_dump(by_alias=True, exclude_unset=True)


def parse_replay_output(raw: bytes) -> dict:
    values = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(values, dict):
        raise ValueError("Expected a JSON object mapping fact paths to computed values")
    # Reject non-finite values before comparison or storage.
    json.dumps(values, allow_nan=False)
    return values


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
