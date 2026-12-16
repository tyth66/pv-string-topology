"""Versioned system prompts and prompt builders for automatic VLM tasks."""

from __future__ import annotations

import json

TRIAGE_SYSTEM = (
    "你是光伏施工图册自动分诊器。根据缩略图和程序测量信号，判断每个图纸单元的用途。"
    "只输出一个 JSON 对象，不要输出 Markdown 代码块、解释或额外文字。"
)
ACCESS_SYSTEM = (
    "你是光伏逆变器接入表转录器。根据图片把表格逐行转录为结构化 JSON。"
    "只输出一个 JSON 对象，不要输出 Markdown 代码块、解释或额外文字。"
)
LABEL_SYSTEM = (
    "你是光伏组串接线图识读器。根据局部原图读取串标原文和标注的组件数量。"
    "只输出一个 JSON 对象，不要输出 Markdown 代码块、解释或额外文字。"
)
ELECTRICAL_SYSTEM = (
    "你是光伏接线图和接入表核对助手。根据接入表局部图，找出指定组串行的设备字段。"
    "只输出一个 JSON 对象，不要输出 Markdown 代码块、解释或额外文字。"
)
OVERLAP_SYSTEM = (
    "你是光伏施工图册总图/分图与重复页判定助手。根据整页缩略图和程序统计，决定每页的提取用途。"
    "只输出一个 JSON 对象，不要输出 Markdown 代码块、解释或额外文字。"
)
SCAN_SYSTEM = (
    "你是光伏扫描接线页用途判定助手。判断扫描页是完整组件阵列，还是仅系统示意图、局部示意或无关页。"
    "只输出一个 JSON 对象，不要输出 Markdown 代码块、解释或额外文字。"
)
GLYPH_SYSTEM = (
    "你是光伏图纸字形图集识读助手。图集每格一个字形，按从左到右、从上到下的顺序排列。"
    "只输出一个 JSON 对象，不要输出 Markdown 代码块、解释或额外文字。"
)
OUTLINE_SYSTEM = (
    "你是光伏施工图识读助手。根据候选轮廓局部原图判断每个轮廓是光伏组件还是非组件构筑物。"
    "只输出一个 JSON 对象，不要输出 Markdown 代码块、解释或额外文字。"
)

PROMPT_VERSIONS = {
    "triage": 3,
    "access": 1,
    "label": 1,
    "electrical": 1,
    "overlap": 1,
    "scan": 1,
    "glyph": 1,
    "outline": 1,
}


def compact_signals(unit: dict) -> dict:
    signals = unit.get("signals") or {}
    if unit.get("kind") == "page":
        keys = ("module_like", "array_like", "linework", "label_count", "access_headings",
                "mppt_tokens", "word_count", "raster_fraction", "title_hints")
    else:
        keys = ("module_like", "linework", "label_count", "access_headings", "mppt_tokens",
                "system_tokens", "module_layer")
    result = {key: signals.get(key) for key in keys if signals.get(key) not in (None, [], {}, "")}
    if unit.get("kind") != "page":
        candidates = signals.get("access_layer_candidates") or {}
        if candidates:
            result["access_layers"] = {
                key: candidates.get(key) for key in
                ("access_table_layer_candidates", "access_text_layer_candidates")
                if candidates.get(key)
            }
        if signals.get("access_table_candidates"):
            result["access_table_candidates"] = len(signals["access_table_candidates"])
        if signals.get("frame_candidates"):
            result["frame_candidates"] = len(signals["frame_candidates"])
    return result


def triage_prompt(units: list[dict]) -> str:
    lines = [
        "请判断以下图纸单元的用途。图片按下列顺序排列，每张图对应一个单元。",
        "图片顺序：" + "、".join(f"图片{index + 1}={unit['unit_id']}" for index, unit in enumerate(units)),
        "返回 JSON 结构：",
        '{"units": [{"unit_id": "P1", "decision": "extract|reference|ignore", '
        ' "roles": ["wiring|access|system|drawing|notes"], "reason": "一句可见用途", '
        ' "regions": [{"role": "wiring|access", "bounds": [x0, y0, x1, y1]}]}]}',
        "规则：",
        "1. decision=extract 表示需要提取接线或接入表；reference 表示作为参考但不提取；ignore 表示空白页、目录或无关内容。",
        "2. wiring 是能够提取组件—组串接入关系的图纸；access 是逐串列出组串编号、MPPT/端子和块数的接入表/直流配置表；system 是系统图/单线图；drawing 是纯图形底图；notes 是说明、目录或文字页。",
        "3. 单元只包含一个提取角色（wiring 或 access）时可省略 regions；同一单元若同时包含多个需要用区域划分的图纸（例如左边接线图、右边接入表；或 CAD 布局中的多个图框），必须给出 regions。",
        "4. regions 的 bounds 是相对该图片的归一化坐标 [x0,y0,x1,y1]，范围 0-1000，原点在图片左上角，x 向右、y 向下；请框住完整接线区域或完整接入表并留少量边距。",
        "5. roles 只能使用 wiring、access、system、drawing、notes；不要编造不可见的设备编号或数量。",
        "6. 必须为以下每个 unit_id 各返回一个对象。",
        "7. 组件布置图/平面图需要看是否有组串级信息：若只有组件阵列、尺寸、支架、线槽/桥架、土建防雷等内容而没有组串编号标签，"
        "属于 drawing 或 reference，不要标 wiring；若图上沿组件阵列标有组串编号（可带块数或 MPPT 信息）——"
        "即使缩略图上连线较细、看不清或标题为组件布置图/组串平面图——应标 wiring，MPPT/逆变器端点可在同册其它页。"
        "只有逆变器/MPPT 与组串编号示意、没有组件阵列和组件间串接路径的直流侧系统图/单线图，标 system 或 reference，"
        "不要标 wiring。",
        "8. access 必须是逐串列出组串编号与 MPPT/端子/块数的表格；设计说明、设备材料表、参数汇总表、单线系统图不是 access："
        "设计说明/材料表标 notes 或 reference，系统图/单线图标 system 或 reference。",
        "单元与程序信号：",
    ]
    for unit in units:
        summary = {"unit_id": unit["unit_id"], "kind": unit.get("kind"), "signals": compact_signals(unit)}
        lines.append(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
    return "\n".join(lines)


def access_prompt(tile_count: int = 1, native_conflict: dict | None = None) -> str:
    lines = [
        "请转录图片中的逆变器接入表。",
        '返回 JSON：{"columns": ["group_id","inverter_id","mppt","terminal","string_id","count"], "rows": [[...], ...]}。',
        "规则：",
        "1. 按原表从上到下逐行转录，保留备用/空串号行；string_id 为空时用 null，count 为空时用 null，备用位计数为印出的 0。",
        "2. group_id 是表头分组或逆变器分区标题原文；inverter_id 是表中单独印出的逆变器编号，没有单独列时用 null；mppt 是 MPPT 编号原文；terminal 是 MPPT 端子编号原文；string_id 是组串编号原文；count 是组串块数整数。",
        "3. 单元格跨行/跨列时按对应列复制或按最接近的列对齐；不要合并不同 MPPT 的行。",
        "4. 只转录图片中真实可见的文字，读不清时用 null 并保持列数一致；没有可读表格时返回 {\"columns\":[],\"rows\":[]}。",
        "5. rows 中每个元素必须是与 columns 等长的数组，按原表顺序输出全部行。",
        "6. 表内可能有多个逆变器分区、多个 MPPT 列或合并表头；同一行组串编号只输出一次，"
        "MPPT/端子取该串号所在分区或行，不要把一个串号复制给多个 MPPT。",
        "7. 合并单元格的组串编号/块数只作用于其覆盖的行；跨列子表按各自行对齐，columns 按实际表头字段对齐。",
    ]
    if tile_count > 1:
        lines[1:1] = [
            f"以下 {tile_count} 张图片是同一张表的纵向分片，按从上到下顺序排列，相邻分片有重叠；"
            "请合并为一份完整表格转录，每条数据行只输出一次，不要重复重叠区域的行，并保持原表顺序。",
        ]
    if native_conflict and native_conflict.get("sample"):
        lines.insert(-2, "程序初读发现这些串号可能被分配到多个 MPPT（示例："
                          + json.dumps(native_conflict["sample"], ensure_ascii=False, separators=(",", ":"))
                          + "）；请核对原表行对齐，同一串号只保留其真实行，不要把相邻 MPPT 列混入。")
    return "\n".join(lines)


def label_prompt() -> str:
    return "\n".join([
        "图片是组串接线图的一张局部原图。请读取图中这条接线路径旁（或路径末端）的组串标注原文。",
        '返回 JSON：{"found": true|false, "label_text": "标注原文或 null", "string_id": "去掉括号内块数后的组串编号或 null", "count": 整数或null}。' ,
        "规则：",
        "1. 若标注形如 Q1-01(2) 或 S01(14)，string_id 是括号前的编号（如 Q1-01、S01），count 是括号中的块数。",
        "2. string_id 保持原图中的编号原样，不要改写或补前缀。",
        "3. 只读取图中实际可见的标注；看不清或没有标注时 found=false。",
        "4. 不要根据相邻图页、记忆或推测补全。",
    ])


def electrical_prompt(string_id: str) -> str:
    return "\n".join([
        f"图片是逆变器接入表的一张局部原图。请找到组串编号为 {string_id!r} 的行，读取其设备字段。",
        '返回 JSON：{"found": true|false, "inverter_id": "逆变器编号或 null", '
        ' "mppt": "MPPT 编号或 null", "terminal": "MPPT 端子编号或 null"}。',
        "规则：",
        "1. 只在图中可见的文字中查找，不要根据前缀或记忆补全。",
        "2. 找不到该组串编号时 found=false，其余字段可为 null。",
        "3. terminal 是 MPPT 端子编号，不是正负极。",
        "4. 保持表格原文拼写。",
    ])


def overlap_prompt(review: dict) -> str:
    counts = review.get("outline_counts") or {}
    labels = review.get("label_counts") or {}
    lines = [
        "以下图片是同一册中可能存在总图/分图重叠或重复的整页接线图。请决定每页最终用途，"
        "目标是保留覆盖完整、标签最清晰的一页用于提取，避免重复统计同一批组件。",
        "图片顺序：" + "、".join(f"图片{index + 1}={unit_id}" for index, unit_id in enumerate(counts)),
        "程序统计的轮廓数量：" + json.dumps(counts, ensure_ascii=False, separators=(",", ":")),
        "返回 JSON 结构：",
        '{"units": [{"unit_id": "P1", "decision": "extract|reference|ignore", '
        '"duplicate_of": "另一个 unit_id 或 null", "reason": "一句可见依据"}]}',
        "规则：",
        "1. 至少保留一页 decision=extract，通常选覆盖完整且串标更清晰的一页。",
        "2. 若一页是总图而分图是它的重复/局部放大，可只保留其中一页 extract，其余设为 reference 或 duplicate_of；"
        "若分图共同覆盖总图且标签更完整，可让分图 extract、总图 reference。",
        "3. duplicate_of 只用于内容重复的整页，必须指向本次候选中的一页，且目标必须为 extract。",
        "4. 无法确定从属关系时使用 reference 并说明理由；ignore 仅用于空白或无关页。",
    ]
    if labels:
        lines.insert(3, "程序统计的完整串标候选数：" + json.dumps(labels, ensure_ascii=False, separators=(",", ":")))
    return "\n".join(lines)


def scan_prompt(unit_ids: list[str]) -> str:
    return "\n".join([
        "以下图片是缺少可计算矢量组件轮廓的扫描接线页；图片顺序："
        + "、".join(f"图片{index + 1}={unit_id}" for index, unit_id in enumerate(unit_ids)) + "。",
        "请判断每页用途。只有包含完整、按行排列、可逐串提取的组件阵列时才用 extract；"
        "仅画了几个符号、局部放大、系统示意图、接入示意或与提取无关时用 reference；空白页用 ignore。",
        '返回 JSON：{"units": [{"unit_id": "P2", "decision": "extract|reference|ignore", "reason": "一句可见依据"}]}',
        "无法确认是否为完整阵列时用 reference，不要猜测组件数量或串号。",
    ])


def glyph_prompt(glyph_ids: list[str]) -> str:
    return "\n".join([
        "以下图片是同一张字形图集的连续分片，按从左到右、从上到下的顺序排列；每格一个字形，"
        "字形下方的编号/使用次数只是调试信息，可忽略。",
        f"请按给定顺序识别 {len(glyph_ids)} 个字形，每个只返回一个字符（字母、数字、连字符等）；无法确认用 \"?\"。",
        '返回 JSON：{"glyphs": ["N", "B", ...]}，元素数量必须与给定字形数量一致。',
        "字形顺序：" + ",".join(glyph_ids),
    ])


def outline_prompt(count: int) -> str:
    return "\n".join([
        f"图片依次是光伏接线图中被程序标记为斜线交叉填充的 {count} 个候选轮廓局部原图。",
        "请逐个判断每个轮廓是光伏组件（规则矩形组件/组件阵列的一部分，与周围组件一致）"
        "还是非组件构筑物（屋面开口、设备/构筑物、阴影、压型钢板屋面纹理等）。",
        '返回 JSON：{"items": [{"index": 1, "is_module": true|false, "reason": "简短可见依据"}]}。',
        "规则：",
        "1. 必须为全部候选各返回一个对象，index 按给定图片顺序从 1 开始；",
        f"2. 候选总数为 {count}；",
        "3. reason 只写图像中可见的形态依据。",
    ])
