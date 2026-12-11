# 光伏电气拓扑提取（精简版）

从整册光伏施工图（PDF 图册、DXF/DWG、位图）提取 **逆变器 → MPPT → 组串 → 组件** 关系，一次配置、一次提取、直接落盘。

本版本只保留基础流程：**discover → extract → compile → write**。没有门禁、复核、审计、任务锁、版本号、指纹、幂等与严格配置校验。原图证据字段（`source_ref`）作为数据保留，但不做校验或复核。

## 流程

```text
discover(source)                    绑定一份原图，返回 task_id 与页/布局盘点
extract(task_id, config)            执行一次提取，编译并写入 result/
read_artifact(task_id, role)        读取 topology / manifest / discovery / result / task
```

没有阶段推进、没有第二次调用要求、没有发布目录：`extract` 成功即完成。失败直接抛异常。

## 仓库结构

```text
scripts/minimal_mcp.py       三工具 MCP（stdio）
scripts/minimal_pipeline.py  绑定、提取、落盘
scripts/minimal_compile.py   清单 → 四级拓扑（无校验）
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

DWG 输入需要 LibreDWG 的 `dwg2dxf`；DXF、PDF、位图不需要外部二进制。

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
| `mode` | `pdf` / `cad_polyline` / `cad_segmented` / `manual_pdf` / `manual_image`；省略时 PDF 用 `pdf`，CAD 用 `cad_segmented` |
| `scope.regions` | 提取区列表；带 `parameters` 的区域会被提取，`pages`/`layout` 指定位置，`bounds_pt`/`bounds` 可覆盖整页/整布局 |
| `parameters` | 具名提取参数组，按画法填写 |
| `calibration` | PDF 的 `glyph_distance`、`access_tables` |
| `glyph_map` | 描边字形串标的映射对象（`label.style` 非 `native_text` 时） |
| `manifest` | 手工模式（`manual_pdf` / `manual_image`）直接提交的清单 |

### 矢量 PDF

```json
{
  "mode": "pdf",
  "scope": {"regions": [{"pages": [1], "parameters": "view"}]},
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
  "scope": {"regions": [{"layout": "Model", "bounds": [0, 0, 20000, 12000], "parameters": "roof"}]},
  "parameters": {"roof": {"module_layer": "组件", "wire_layer": "直流线",
                             "label_layer": ["串标"], "terminal_blocks": ["PV+", "PV-"]}}
}
```

`cad_segmented` 需要 `module_size`、`size_tolerance`、`wire_color`、`label_pattern`、`join_tolerance`、`min_intersection`、`max_center_offset`、`match_distance`、`match_margin` 等参数。

### 手工清单

```json
{"mode": "manual_image", "manifest": {
  "source": {"name": "manual.png", "coordinate_frame": "image_px",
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
| `result/manifest.json` | 统一提取清单：`inventory` / `labels` / `routes` / `unresolved` |
| `result/topology.json` | 四级拓扑：`modules`、`strings`、`electrical_topology`、`unresolved`、`summary` |
| `result/result.json` | 简单回执：`status=done`、`mode`、`artifacts` |

`topology.json` 里每个组串含 `member_ids`、`ordered_module_ids`、`edges`；有序路径才生成串联边。逆变器来自 `source.inverter_groups` 或串级 `inverter_claims`，MPPT/端子来自 `electrical_assignment`，取不到就写 `null`。

## 已知限制

- 不做结构校验、门禁、整册复核与审计：输出是否正确只取决于输入的清单和参数。
- `source_ref` 只作为数据保留，不核对原图、页码或图元是否存在。
- 无任务锁与幂等：同一任务不要并发调用 `extract`。
- DWG 需要 `dwg2dxf`；位图不自动识别，只接受手工清单。

## 测试

```bash
python3 -m pytest -q
ruff check scripts
```

测试覆盖：清单 → 拓扑（网格/成员无序/电气层）、PDF 原生串标提取、CAD 单折线提取、手工清单、产物读取。
