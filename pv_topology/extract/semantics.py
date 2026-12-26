"""Shared, serializable drawing vocabulary and conservative semantic matchers."""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Mapping
import re
from typing import Any
from unicodedata import normalize


_DEFAULT_ACCESS_TITLES = (
    "逆变器接入表格", "直流配置表", "光伏发电侧电气连接图", "直流侧系统图", "组串接入表",
    "inverter connection table", "dc configuration table", "string access table",
    "string connection table", "pv electrical connection", "dc string diagram", "dc system diagram",
)
_DEFAULT_WIRING_TITLES = (
    "组串平面布置图", "组串平面图", "组串接线图", "组串连接图", "直流组串图", "组件串接示意图",
    "string layout", "string wiring", "pv string layout", "pv string wiring", "module string diagram",
)
_DEFAULT_REFERENCE_TITLES = (
    "桥架平面图", "桥架平面布置图", "桥架布置图", "桥架总平面布置图", "桥架路径",
    "桥架敷设图", "交流桥架敷设图", "直流桥架布置图",
    "防雷平面图", "防雷平面布置图", "防雷接地布置图", "防雷接地平面布置图",
    "防雷接地图", "设备接地示意图", "设备及桥架接地示意图", "接地体连接安装图",
    "清洗系统平面布置图", "基础布置图", "总平面布置图", "电缆总平面布置图",
    "电缆敷设路径", "一次主接线图", "接入一次原理图", "系统原理图", "系统配置图",
    "发电系统原理图", "光伏发电系统接线图", "低压系统图", "光伏组串接线示意图",
    "逆变器电气原理图", "电气原理图", "逆变器监控系统图", "摄像头安装示意图",
    "电气盘柜底部进线口电缆防火封堵示意图", "电缆桥架及穿管封堵示意图", "电缆标志板",
    "专用配电站", "三视图", "设计说明", "光伏平面图",
    "主要设备材料清册", "电气接线图(接入前", "电气接线图(接入后", "并网计量柜基础平面图",
    "主要设备材料表",
    "电缆路径平面布置图", "运维通道平面布置图",
    "电气总平面图", "光伏系统图", "配电室平面布置图", "配电室平面图",
    "cable tray layout", "lightning protection", "single line diagram", "system diagram",
    "site plan", "electrical layout", "design notes",
)
_DEFAULT_SYSTEM_TERMS = (
    "逆变器", "汇流", "直流", "交流", "变压器", "母线", "MPPT", "MTTP", "组串", "配电",
    "开关", "箱变", "电缆", "接地", "系统图", "电气连接", "inverter", "combiner", "dc",
    "ac", "transformer", "busbar", "string", "distribution", "switchgear", "cable", "grounding",
)
_DEFAULT_HEADERS = {
    "inverter": ("逆变器编号", "逆变器", "设备编号", "inverter number", "inverter id", "inverter"),
    "mppt": ("MPPT编号", "MPPT", "tracker number", "tracker id", "mppt number", "mppt id"),
    "terminal": ("MPPT端子编号", "端子编号", "输入端子", "terminal number", "terminal", "input port", "port"),
    "string": ("组串编号", "串号", "组串", "string number", "string id", "string", "string code"),
    "count": ("组串块数", "组串数量", "组件数量", "组件数", "string quantity", "module count", "modules", "quantity", "qty"),
}
_DEFAULT_STRING_PATTERNS = (
    r"(?ix)^(?:(?:\d+\#?)?[a-z]{1,8}\d{0,3}[-_/ ]\d{1,4}(?:\(\d+\))?|"
    r"(?:pv|inv|mppt|mttp|str|string|s)[-_ /]?\d{1,4}(?:\(\d+\))?|\d{1,2}pv\d{1,4})$",
)
_DEFAULT_CAD_ACCESS_HEADER_PATTERNS = (
    r"(?ix)^([a-z0-9#\u4e00-\u9fff]+)\s*逆变器接入组串参数$",
    r"(?ix)^([a-z0-9#\u4e00-\u9fff]+)\s*(?:inverter\s*)?(?:string\s*)?(?:connection|configuration)\s*(?:parameters?|table)?$",
)
_DEFAULT_CAD_MPPT_PATTERNS = (r"(?ix)^mppt\s*([0-9]+)$", r"(?ix)^tracker\s*([0-9]+)$")
_DEFAULT_CAD_COUNT_PATTERNS = (
    r"(?ix)^([0-9]+)\s*块\s*/\s*串$",
    r"(?ix)^([0-9]+)\s*(?:modules?|panels?)\s*(?:per\s*string|/\s*string)$",
)
_DEFAULT_SEQUENCE_HEADERS = ("序号", "序", "编号", "no", "number", "seq", "sequence")


def _strings(value: Any, name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if value is None:
        return default
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)) or not value or any(not isinstance(item, str) or not item for item in value):
        raise ValueError(f"semantic_profile.{name} must be a non-empty string array")
    return tuple(dict.fromkeys(value))


def _headers(value: Any) -> dict[str, tuple[str, ...]]:
    if value is None:
        return {key: tuple(values) for key, values in _DEFAULT_HEADERS.items()}
    if not isinstance(value, Mapping):
        raise ValueError("semantic_profile.headers must be an object keyed by field")
    result = {key: tuple(values) for key, values in _DEFAULT_HEADERS.items()}
    for key, aliases in value.items():
        if key not in result:
            raise ValueError(f"Unknown semantic_profile.headers field {key!r}")
        result[key] = _strings(aliases, f"headers.{key}", result[key])
    return result


@dataclass(frozen=True)
class SemanticProfile:
    """Drawing vocabulary shared by discovery, table parsing and extraction."""

    access_titles: tuple[str, ...] = _DEFAULT_ACCESS_TITLES
    wiring_titles: tuple[str, ...] = _DEFAULT_WIRING_TITLES
    reference_titles: tuple[str, ...] = _DEFAULT_REFERENCE_TITLES
    system_terms: tuple[str, ...] = _DEFAULT_SYSTEM_TERMS
    headers: dict[str, tuple[str, ...]] | None = None
    string_patterns: tuple[str, ...] = _DEFAULT_STRING_PATTERNS
    cad_access_header_patterns: tuple[str, ...] = _DEFAULT_CAD_ACCESS_HEADER_PATTERNS
    cad_mppt_patterns: tuple[str, ...] = _DEFAULT_CAD_MPPT_PATTERNS
    cad_count_patterns: tuple[str, ...] = _DEFAULT_CAD_COUNT_PATTERNS
    sequence_headers: tuple[str, ...] = _DEFAULT_SEQUENCE_HEADERS

    def __post_init__(self):
        object.__setattr__(self, "headers", _headers(self.headers))

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "SemanticProfile":
        if value is None:
            return cls()
        if not isinstance(value, Mapping):
            raise ValueError("semantic_profile must be an object")
        allowed = {
            "access_titles", "wiring_titles", "reference_titles", "system_terms", "headers",
            "string_patterns", "cad_access_header_patterns", "cad_mppt_patterns", "cad_count_patterns",
            "sequence_headers",
        }
        unknown = sorted(set(value) - allowed)
        if unknown:
            raise ValueError(f"Unknown semantic_profile fields {unknown}")
        return cls(
            access_titles=_strings(value.get("access_titles"), "access_titles", _DEFAULT_ACCESS_TITLES),
            wiring_titles=_strings(value.get("wiring_titles"), "wiring_titles", _DEFAULT_WIRING_TITLES),
            reference_titles=_strings(value.get("reference_titles"), "reference_titles", _DEFAULT_REFERENCE_TITLES),
            system_terms=_strings(value.get("system_terms"), "system_terms", _DEFAULT_SYSTEM_TERMS),
            headers=_headers(value.get("headers")),
            string_patterns=_strings(value.get("string_patterns"), "string_patterns", _DEFAULT_STRING_PATTERNS),
            cad_access_header_patterns=_strings(value.get("cad_access_header_patterns"), "cad_access_header_patterns",
                                                _DEFAULT_CAD_ACCESS_HEADER_PATTERNS),
            cad_mppt_patterns=_strings(value.get("cad_mppt_patterns"), "cad_mppt_patterns", _DEFAULT_CAD_MPPT_PATTERNS),
            cad_count_patterns=_strings(value.get("cad_count_patterns"), "cad_count_patterns", _DEFAULT_CAD_COUNT_PATTERNS),
            sequence_headers=_strings(value.get("sequence_headers"), "sequence_headers", _DEFAULT_SEQUENCE_HEADERS),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "access_titles": list(self.access_titles), "wiring_titles": list(self.wiring_titles),
            "reference_titles": list(self.reference_titles), "system_terms": list(self.system_terms),
            "headers": {key: list(values) for key, values in (self.headers or {}).items()},
            "string_patterns": list(self.string_patterns),
            "cad_access_header_patterns": list(self.cad_access_header_patterns),
            "cad_mppt_patterns": list(self.cad_mppt_patterns),
            "cad_count_patterns": list(self.cad_count_patterns),
            "sequence_headers": list(self.sequence_headers),
        }


DEFAULT_PROFILE = SemanticProfile()
ACCESS_TITLE_ALIASES = DEFAULT_PROFILE.access_titles
WIRING_TITLE_ALIASES = DEFAULT_PROFILE.wiring_titles
REFERENCE_TITLE_ALIASES = DEFAULT_PROFILE.reference_titles
SYSTEM_TERMS = DEFAULT_PROFILE.system_terms
HEADER_ALIASES: dict[str, tuple[str, ...]] = DEFAULT_PROFILE.headers or {}


def resolve_profile(value: SemanticProfile | Mapping[str, Any] | None = None) -> SemanticProfile:
    return value if isinstance(value, SemanticProfile) else SemanticProfile.from_mapping(value)


def compact_text(value: str) -> str:
    """Normalize labels for semantic matching while retaining the original evidence."""
    return re.sub(r"[\s\-_/:：]+", "", normalize("NFKC", str(value)).casefold())


def semantic_hits(text: str, aliases: tuple[str, ...], profile: SemanticProfile | None = None) -> list[str]:
    compact = compact_text(text)
    return [alias for alias in aliases if compact_text(alias) in compact]


def header_field(text: str, profile: SemanticProfile | None = None) -> str | None:
    for field, aliases in (resolve_profile(profile).headers or {}).items():
        if compact_text(text) in {compact_text(alias) for alias in aliases}:
            return field
    return None


def _matches(text: str, patterns: tuple[str, ...]) -> re.Match[str] | None:
    value = normalize("NFKC", str(text)).strip()
    for pattern in patterns:
        match = re.fullmatch(pattern, value)
        if match:
            return match
    return None


def is_string_label(text: str, profile: SemanticProfile | None = None) -> bool:
    value = normalize("NFKC", str(text)).strip()
    if re.fullmatch(r"(?ix)^(?:mppt|mttp|tracker|input|port)[-_ /]?[a-z0-9]+$", value):
        return False
    return _matches(value, resolve_profile(profile).string_patterns) is not None


def string_id_for(text: str, group: str | None = None, profile: SemanticProfile | None = None) -> str | None:
    value = normalize("NFKC", str(text)).strip()
    if value.isdecimal() and group:
        return f"{group}-{value}"
    if group and re.fullmatch(rf"{re.escape(normalize('NFKC', group).strip())}[-_/ ]\d+(?:\(\d+\))?",
                             value, re.IGNORECASE):
        return value
    if group:
        prefixed = re.fullmatch(r"([A-Za-z]+\d+)[-_/ ]\d+(?:\(\d+\))?", value)
        group_prefix = re.fullmatch(r"[A-Za-z]+\d+", normalize("NFKC", group).strip())
        if prefixed and group_prefix and prefixed[1].casefold() != group.casefold():
            return None
        if not value.isdecimal():
            return None
    return value if is_string_label(value, profile) else None


def is_device_value(text: str, profile: SemanticProfile | None = None) -> bool:
    value = normalize("NFKC", str(text)).strip()
    if is_named_mppt_value(value, profile) or cad_mppt(value, profile) is not None:
        return False
    return bool(re.fullmatch(r"(?i)(?:\d+#?)?[a-z]{1,8}[-_# ]?\d{1,4}", value)) and header_field(value, profile) is None


def is_mppt_value(text: str, profile: SemanticProfile | None = None) -> bool:
    value = normalize("NFKC", str(text)).strip()
    return value.isdecimal() or bool(re.fullmatch(r"(?ix)^(?:mppt|mttp|tracker|input|port)[-_ /]?[a-z0-9]+$", value)) \
        or bool(re.fullmatch(r"(?i)PV\d+", value))


def is_named_mppt_value(text: str, profile: SemanticProfile | None = None) -> bool:
    value = normalize("NFKC", str(text)).strip()
    return bool(re.fullmatch(r"(?ix)^(?:mppt|mttp|tracker|input|port)[-_ /]?[a-z0-9]+$", value)) \
        or bool(re.fullmatch(r"(?i)PV\d+", value))


def is_terminal_value(text: str, profile: SemanticProfile | None = None) -> bool:
    return bool(re.fullmatch(r"(?ix)^(?:\d+|(?:mppt|mttp|pv|in|input|port)[-_ /]?\d+)$",
                             normalize("NFKC", str(text)).strip()))


def is_count_value(text: str, profile: SemanticProfile | None = None) -> bool:
    return normalize("NFKC", str(text)).strip().isdecimal()


def is_unused_marker(text: str, profile: SemanticProfile | None = None) -> bool:
    return compact_text(text) in {"备用", "空闲", "未接入", "spare", "unused", "notconnected"}


def cad_access_header(text: str, profile: SemanticProfile | None = None) -> re.Match[str] | None:
    return _matches(text, resolve_profile(profile).cad_access_header_patterns)


def cad_mppt(text: str, profile: SemanticProfile | None = None) -> str | None:
    match = _matches(text, resolve_profile(profile).cad_mppt_patterns)
    return f"MPPT{match[1]}" if match else None


def cad_count(text: str, profile: SemanticProfile | None = None) -> int | None:
    match = _matches(text, resolve_profile(profile).cad_count_patterns)
    return int(match[1]) if match else None


def is_sequence_header(text: str, profile: SemanticProfile | None = None) -> bool:
    return compact_text(text) in {compact_text(item) for item in resolve_profile(profile).sequence_headers}
