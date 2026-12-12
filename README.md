# 光伏电气拓扑提取

`pv_topology` 从 PDF、DXF 或 DWG 施工图中提取 **逆变器 → MPPT → 组串 → 组件** 关系。每册图纸使用一个任务，按页面或布局选择接线图和接入表，结果写入 `runs/<task_id>/result/`。

## 流程

```text
discover(source)                    绑定一份原图，返回 task_id、页/布局盘点与单元台账
view_unit(task_id, unit_id, bbox)   查看一页或一个布局，省略 bbox 时显示完整单元
classify_units(task_id, units)      记录智能体对每个单元的分诊决定
extract(task_id, config)            按 units.json 或显式 scope.regions 执行一次提取，编译并写入 result/
read_artifact(task_id, role)        读取 topology / manifest / labels / discovery / units / result / task
```

提取前检查 `classify_units` 回执中的 `unclassified`。提取后检查 `unit_results`、`label_candidates` 和 `topology.unresolved`。`done` 只说明所选范围执行成功，仍可能存在漏页、未归属组件和缺失串标。

## 单元分诊

`discover` 把每一页 PDF（`P1`）或每一个 CAD 布局（`L1`）作为一个基础单元，写入 `units.json`。单元带有组件轮廓、线迹和接入表等候选信息。`suggested` 仅供筛选，页面用途由智能体看图后判定。

智能体用 `view_unit` 看图后，用 `classify_units` 提交：

```json
{
  "P7": {"roles": ["wiring"], "decision": "extract", "reason": "module rows"},
  "P10": {"roles": ["wiring"], "decision": "extract", "parameters": "p10"},
  "P12": {"roles": ["access"], "decision": "reference"},
  "P15": {"roles": ["wiring"], "decision": "reference", "duplicate_of": "P7"},
  "P2": {"roles": ["notes"], "decision": "ignore"}
}
```

- `roles`：`wiring` / `access` / `system` / `drawing` / `notes`，可多选。
- `decision`：`extract`（需要）、`reference`（补充材料/重复）、`ignore`（无用）。
- `duplicate_of`：重复单元指向保留单元。
- `parameters`：该单元使用的参数组；不同页画法不同时分别指定。
- `labels` 用于给 PDF 单元补录串标。提交后该单元改用提供的整组标签。

`extract` 省略 `scope.regions` 时按 `units.json` 展开：只取 `decision=extract` 且 `roles` 含 `wiring` 的单元；`by_role.wiring` 指定参数组，单元可在分诊里用 `parameters` 覆盖参数组；`duplicate_of` 的单元跳过并记入 `duplicates`。给出 `scope.regions` 时完全按显式区域。

### 逐单元提取与部分失败

每个 wiring 单元单独调用一次提取器，使用自己的 `parameters`。一个单元没有模块或参数不匹配，只把该单元记为失败，不中断其他单元：

```json
{
  "status": "partial",
  "units": ["P6", "P10"],
  "unit_results": {
    "P6": {"status": "done", "modules": 1814, "routes": 0, "strings": 0, "error": null},
    "P10": {"status": "done", "modules": 1814, "routes": 0, "strings": 0, "error": null},
    "P11": {"status": "failed", "modules": 0, "routes": 0, "strings": 0,
            "error": "Selected unit produced no modules."}
  }
}
```

`status=partial` 表示部分单元失败。失败单元会写入 `topology.unresolved`（`reason=unit_failed`）。全部单元失败时 `extract` 直接报错。

### 无标签路由与标签补录

没有原生标签的单元，提取仍会保留电缆路由并生成合成 ID，同时写 `result/label_candidates.json`：

```json
{"P7": [{"route_id": "P7-wire4164.0", "bbox": [544, 125, 646, 145], "page": 7}]}
```

用 `read_artifact(task_id, "labels")` 读取候选框，再用 `view_unit(task_id, unit_id, bbox)` 看标签裁片。用 `classify_units` 重新提交该单元的完整决定，包含 `labels: [{id, bbox, count}]`。在同一任务重跑 `extract`，匹配成功的路径会使用补录串号。

补录标签会从 `id` 前缀推断组和逆变器，例如 `12NB1-01` 默认生成 `group_id=12NB1` 和 `inverter_id=12NB1`。可在标签中显式覆盖。前缀推断无法确认 MPPT。

`access` 单元通常标为 `reference`，可以在分诊里直接携带表规格：

```json
"P2": {"roles": ["access"], "decision": "reference",
       "access": {"title": "直流配置表", "data_x_bounds_pt": [65, 120],
                  "row_tolerance_pt": 1, "column_tolerance_pt": 3,
                  "inverter_id_pattern": "Q[0-9]+"}}
```

`extract` 会把 PDF 表规格并入 `calibration.access_tables`。`cad_polyline` 可用同布局的 `access_table_layer`、`access_text_layer`、`access_line_tolerance` 和 `inverter_group` 关联接入表。`cad_segmented` 当前不应用接入表。

### 多单元合并

同一个 `string_id` 在多个 wiring 单元出现时：

- 模块顺序完全相同：视为重复，保留一条，记入 `merge.duplicate_routes`。
- 模块集合不相交：视为跨页续接候选，重命名为 `ID@n`，记入 `merge.continuations`，并写一条 `unresolved`。
- 有交集但不相同：视为冲突，重命名为 `ID@n`，记入 `merge.conflicts`，并写一条 `unresolved`。

`manifest.source.unit_merge` 保存合并记录。PDF 组件 ID 包含页码，跨页重复图需要在分诊时标记 `duplicate_of`。续接候选不自动拼接顺序。

## 仓库结构

```text
scripts/minimal_mcp.py       五工具 MCP 服务入口（stdio）
scripts/minimal_pipeline.py  绑定、提取、落盘
scripts/minimal_compile.py   清单 → 四级拓扑（无校验）
scripts/minimal_units.py     页/布局单元台账与智能体分诊
scripts/extract_pdf_*.py     矢量 PDF 组件轮廓、线迹、串标
scripts/pdf_raster_*.py      扫描 PDF 轮廓与走线
scripts/extract_dxf_*.py     CAD 两种画法（polyline / segmented）
scripts/discover_topology.py 页/布局盘点与候选签名
scripts/inspect_source.py    PDF/DXF 原图读取
```

## 安装

```bash
python3 -m pip install -r requirements.txt       # 提取与编译
python3 -m pip install -r requirements-mcp.txt   # 额外安装 MCP 服务端
```

DWG 输入需要 LibreDWG 的 `dwg2dxf`；DXF 与 PDF 不需要外部二进制。

## MCP 注册

```toml
[mcp_servers.pv_topology]
command = "python3"
args = ["scripts/minimal_mcp.py"]
cwd = "/path/to/pv-string-topology"
```

`cwd` 决定任务目录：任务写入 `$cwd/runs/<task_id>/`。

## 配置

`config` 是一个普通对象，不按 schema 校验。公共字段：

| 字段 | 内容 |
|---|---|
| `mode` | `pdf` / `cad_polyline` / `cad_segmented` / `manual_pdf`；省略时 PDF 用 `pdf`，CAD 用 `cad_segmented` |
| `scope.regions` | 提取区列表；带 `parameters` 的区域会被提取，`pages`/`layout` 指定位置，`bounds_pt`/`bounds` 可覆盖整页/整布局 |
| `parameters` | 具名提取参数组，按画法填写 |
| `calibration` | PDF 的 `glyph_distance`、`access_tables` |
| `glyph_map` | 描边字形串标的映射对象（`label.style` 非 `native_text` 时） |
| `manifest` | `manual_pdf` 直接提交的清单 |

### 矢量 PDF

```json
{
  "mode": "pdf",
  "by_role": {"wiring": "view"},
  "parameters": {"view": {
    "module": {"stroke": [0.4, 0.4, 0.4], "size_pt": [20, 10], "size_tolerance_pt": 0.05},
    "cable": {"encoding": "stroked-polylines", "stroke": [[0, 0.5, 0]],
               "width_range": [0.62, 0.67], "min_span": 15, "join_tolerance": 0.05},
    "label": {"style": "native_text", "id_pattern": "(Q1-\\d+)\\((\\d+)\\)",
              "match_distance_pt": 12, "match_margin_pt": 2}
  }},
  "calibration": {"access_tables": [{"page": 2, "title": "直流配置表",
                    "data_x_bounds_pt": [65, 120], "row_tolerance_pt": 1,
                    "column_tolerance_pt": 3, "inverter_id_pattern": "Q[0-9]+"}]}
}
```

`cable.encoding` 支持 `stroked-polylines`、`filled-triangles`、`filled-stroked-ribbons`。扫描件的组件与走线用 `raster_wiring`，串标用 `label.style: outlined_text` 与 `raster_outline_bounds_pt`。

### CAD

```json
{
  "mode": "cad_polyline",
  "by_role": {"wiring": "roof"},
  "parameters": {"roof": {"module_layer": "组件", "wire_layer": "直流线",
                             "label_layer": ["串标"], "terminal_blocks": ["PV+", "PV-"]}}
}
```

`cad_segmented` 需要 `module_size`、`size_tolerance`、`wire_color`、`label_pattern`、`join_tolerance`、`min_intersection`、`max_center_offset`、`match_distance`、`match_margin` 等参数。

### 手工清单

```json
{"mode": "manual_pdf", "manifest": {
  "source": {"name": "manual.pdf", "coordinate_frame": "drawing_xy",
             "inverter_groups": [{"group_id": "A", "inverter_id": "INV-A"}]},
  "inventory": {"type": "explicit", "modules": [
    {"module_id": "M1", "bbox": [0, 0, 10, 4]},
    {"module_id": "M2", "bbox": [20, 0, 30, 4]}]},
  "labels": [{"string_id": "A-01", "group_id": "A", "expected_count": 2,
              "electrical_assignment": {"mppt": "MPPT1", "terminal": "PV1"}}],
  "routes": [{"string_id": "A-01", "status": "traced", "ordered_module_ids": ["M1", "M2"]}],
  "unresolved": []
}}
```

清单也支持规则网格（`inventory.type: grid` + `row_bounds`/`column_bounds`/`occupied_runs`，路径用 `row_runs`）。

## 输出

任务目录 `runs/<task_id>/` 下：

| 文件 | 内容 |
|---|---|
| `task.json` | 原图路径、DWG 转换件路径、参考件 |
| `discovery.json` | 页/布局盘点、线型与文字候选 |
| `units.json` | 单元台账（`P1`/`L1`）与智能体分诊决定 |
| `result/manifest.json` | 统一提取清单：`inventory` / `labels` / `routes` / `unresolved` |
| `result/label_candidates.json` | 按 PDF 页记录缺少串标的路径和裁片位置，使用 `role="labels"` 读取 |
| `result/topology.json` | 四级拓扑：`modules`、`strings`、`electrical_topology`、`unresolved`、`summary` |
| `result/result.json` | 简单回执：`status=done/partial`、`mode`、`units`、`unit_results`、`duplicates`、`merge`、`label_candidates`、`artifacts` |

`topology.json` 里每个组串含 `member_ids`、`ordered_module_ids`、`edges`；有序路径才生成串联边。逆变器来自 `source.inverter_groups` 或串级 `inverter_claims`，MPPT/端子来自 `electrical_assignment`，取不到就写 `null`。

## 已知限制

- 不做结构校验、门禁、整册复核与审计：输出是否正确只取决于输入的清单和参数。
- `source_ref` 只作为数据保留，不核对原图、页码或图元是否存在。
- 无任务锁与幂等：同一任务不要并发调用 `extract`。
- 输入只支持 PDF、DXF、DWG；DWG 需要 `dwg2dxf`。位图输入已移除。
- `view_unit` 一次渲染一个单元；大 CAD 布局渲染约 9 秒，整册浏览逐页调用。

## 测试

```bash
python3 -m pytest -q
ruff check scripts
```

测试覆盖单元分诊、PDF 矢量走线和扫描轮廓、CAD 折线与分段追踪、接入表、跨区合并、串标补录、拓扑编译及产物读取。
