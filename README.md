# 光伏电气拓扑提取

`pv_topology` 从一册 PDF、DXF 或 DWG 施工图及本次指定的参考图中提取逆变器、MPPT、端子、组串和组件关系。每册使用一个任务，所有区域汇入同一份整站拓扑。

[光伏电气拓扑提取架构](docs/光伏电气拓扑提取架构.md) 记录流程、模块边界和验收口径。[智能体操作说明](SKILL.md) 说明如何从原图判断和纠错。

## 启动

```bash
python3 -m pip install -r requirements-mcp.txt
python3 scripts/minimal_mcp.py
```

MCP 使用 stdio。在客户端注册时替换项目目录和解释器路径。DWG 需要 LibreDWG 的 `dwg2dxf`，转换件保存在本次任务内。

```toml
[mcp_servers.pv_topology]
command = "python3"
args = ["scripts/minimal_mcp.py"]
cwd = "/path/to/pv-string-topology"
```

## 一册图纸的处理过程

| 工具 | 输入与用途 |
|---|---|
| `discover(source, reference_sources, label_pattern)` | 绑定原图、可选的具名参考图和 CAD 串标提示正则，返回 `task_id`、盘点与全部单元 |
| `view_unit(task_id, unit_id, bbox, scale, overlay)` | 返回原图 PNG。省略 `bbox` 查看整页或布局，提取后可设 `overlay=true` 查看原始几何 |
| `classify_units(task_id, units)` | 增量保存每页、布局及区域的用途和范围，返回分类数量 |
| `extract(task_id, config)` | 无参数时按图元测量并试提取。可补充参数组或局部修正。每次重新融合并检查整站 |
| `read_artifact(task_id, role)` | 读取 `task`、`discovery`、`units`、`corrections`、`manifest`、`labels`、`issues`、`topology` 或 `result` |

`discover` 的 `reference_sources` 形如 `{"接入图":"连接表.dxf"}`。主图 `source_id` 为 `main`，参考图使用指定名称。页和布局的 `unit_id` 形如 `P1`、`L1`、`ref1-L1`，以返回值为准。PDF 使用旋转后显示坐标和点单位，CAD 使用图纸坐标。以下编号与坐标均为示例。

### 划定范围

从 PDF 整页 PNG 放大局部时，使用当前页原始预览像素，按 `x = bbox[0] + px / scale`、`y = bbox[1] + py / scale` 换算两角，再把 `[x0,y0,x1,y1]` 作为 `view_unit` 的 `bbox`。公式中的 `bbox` 和 `scale` 来自当前整页预览的返回值。换页时重新选框，即便同为竖版，图幅也可能不同。`source_ref` 中已有的 PDF 显示坐标直接使用。

先对每页和布局调用 `view_unit` 并阅读原图。`discover` 的候选只用于安排查看顺序。`reason` 每种用途只记一个可见依据。整页提取 `wiring` 只记页码或局部位置与串线穿行、折返或端点特征，`access` 只描述表头或分组。串标、圆形端点和线槽不能证明串线接入了哪台设备。建筑名称和出线去向留到区分实体或核对接入时另附完整原图，不从相邻页沿用。航拍底图需查看叠加标注。目录与图内名称冲突时保留各自出处。未查看或缺少判断依据的单元仍待分类。先填分类再看图的单元需重新提交决定。

若 PDF 页的 `signals.word_count` 和 `signals.label_count` 均为零，且拟提取整页或区域的 `wiring`，分类前逐页放大阵列和折返线路旁的串标。核读局部原图，整页预览和路径叠图不能代替。分类理由只描述线路特征，描边串标的精确拼写留到字形图集核读。

`classify_units` 每次返回当前整册已分类的接线单元 `wiring_units`、接入单元 `access_units` 和重复项到保留项的映射 `duplicate_of`。混合页可同时进入两份清单。整页接线去重前分别放大总图和分图对应区域，确认完整覆盖后只保留一套接线。`reason` 记两侧页码、局部原图位置和对应的阵列缺口、折返或端点。精确串标、块数及端口在提取后按原图核读。仅局部重复时按区域处理，不能整页排除。核实清单后单独调用 `extract`。

分类完成后，主 PDF 有至少三张按整页提取的接线页时，程序复用组件轮廓测量。恰好选中两张整页接线图时，若另有唯一一张盘点建议接线、分类为参考且未标重复的主图整页，也将它纳入复核，提取清单保持不变。如果其中一页的候选数等于其余页之和，返回 `overlap_review`，其中 `overview` 为疑似总图，`outline_counts` 为各页组件轮廓数。采用三横线串标的页面另返回 `label_counts`，为完整串标候选数。`label_count=0` 仍可能存在描边串标。放大所有提示页核对实物范围；覆盖等价且某页串标更完整时，从该页提取并保留其余页为参考，不能据数量删页、补写缺失字形或把总图文字写成分图原文。数量吻合的独立屋面仍全部保留，未触发提示的页面也可能局部重叠。

PDF 接入区域缺少规格时，`access_review` 按区域列出原因。按表内行距和列间隔补交完整的 `access` 对象，包括 `row_tolerance_pt` 和 `column_tolerance_pt`。也可通过 `config.calibration.access_tables` 补齐。提取会先核对合并后的规格，再开始处理各区域。

以下对象是 `classify_units` 的 `units` 参数。

```json
{
  "P1": {"decision": "reference", "roles": ["notes"], "reason": "P1 图纸目录"},
  "P2": {"decision": "extract", "reason": "左侧串线穿过阵列，右侧为直流配置表", "regions": [
    {"region_id": "roof-A", "role": "wiring", "bounds": [10, 10, 610, 510]},
    {"region_id": "table-A", "role": "access", "bounds": [630, 10, 810, 510],
     "access": {"row_tolerance_pt": 1, "column_tolerance_pt": 3}}
  ]},
  "P3": {"decision": "reference", "roles": ["wiring"], "duplicate_of": "P2", "reason": "P3 detail 与 P2 overview 折返位置对应"},
  "P4": {"decision": "ignore", "roles": [], "reason": "空白页"},
  "ref1-L1": {"decision": "reference", "roles": ["access"], "reason": "表格列出 Q1 的端子和组串",
              "access": {"access_table_layer": "表格", "access_text_layer": ["文字"],
                         "inverter_group": ["Q1=INV-A"]}}
}
```

- 非重复的整页 `reference/notes` 只记录页码和原图可见用途，如封面、图纸目录、材料表或设计说明。区分实体需要的图号另附同页放大原图。
- 整页接线图使用 `{"decision":"extract","roles":["wiring"],"reason":"P1 串线在阵列内折返"}`。默认区域编号为 `P1-R1`。同页多图框用 `regions`，每个区域提供独立的 `region_id`、`role`、`bounds`。移除单个区域用 `{"region_id":"roof-A","remove":true}`。
- `wiring` 提取路径，`access` 解析表格，`system`、`drawing`、`notes` 供智能体核对。`reference` 下的接入表参与整册关联。重复单元或区域用 `duplicate_of` 指向保留对象。
- PDF `access.title` 精确匹配表内每个逆变器分区的标题，默认“逆变器接入表格”。只在原文不同时覆盖，不能用概括图名代替。空表返回 `needs_correction`，检查区域边界、实际标题和行标签后重新分类。
- 标准 PDF 接入表从每个分区的“逆变器编号”列读取唯一原生文字，省略 `inverter_id_pattern`。无此列的非标准表可按原文指定该正则。编号缺失、多值或与显式规则冲突时，查看对应分区和候选原文。`data_x_bounds_pt` 默认使用区域横向范围，需包含完整 MPPT 单元格及其两侧分隔线。
- `scope.regions` 也写入这份台账。例如在已看图分类的两页上应用 `{"scope":{"regions":[{"pages":[1,2],"role":"wiring"}]}}`。CAD 使用 `layout` 和 `bounds`。范围参数不能替代原图核对。未决定的单元仍列在 `pending_units` 中。
- 系统对同一实体以及视觉和几何均相符的 PDF 副本去重。智能体确认不同视图代表同一物理区域时，可给相关区域指定相同 `physical_id`。`transform` 是把该区域的组件多边形映射到共同坐标系的六个数 `[a,b,c,d,e,f]`，对应 `(a*x+c*y+e, b*x+d*y+f)`。相同串号本身不足以证明重复或续接。

### 参数与证据

新任务默认调用 `extract(task_id)`。程序根据当前区域的组件轮廓、线色、宽度、图层及文字选择候选。小字用 `view_unit` 从原图重渲染。若有覆盖提取范围的材料表或设计汇总，取完整一行使材料名、单位和数量同框，或取包含总量的完整说明句。首次调用原样传入该视图的 `source_ref`，同一任务后续自动沿用。需调整范围时重新调用 `view_unit`，不要按显示像素另算出处。缺少依据的字段省略。

```python
config = {"declared_totals": {"module_count": 2, "source_ref": view["source_ref"]}}
```

合并后 `module_check` 对照设计量 `design`、组件数 `inventory`、唯一归属数 `assigned` 和逐串声明块数合计 `string_total`。任一串缺少块数时合计为 `null`。`consistent` 为 `false` 时按 `issues` 的原图位置回查，包括逐串差异相互抵消的情况。范围未完成或缺证且未发现矛盾时为 `null`。`true` 仅说明数量一致，仍需核实线路与设备。

候选不唯一时先检查 `issues` 和原图，需要指定画法时再提供具名参数组。单组配置自动选用该组，示例中的 `view` 是自定义名称。

```json
{
  "mode": "pdf",
  "parameters": {"view": {
    "module": {"stroke": [0.4, 0.4, 0.4], "size_pt": [20, 10], "size_tolerance_pt": 0.05},
    "cable": {"encoding": "stroked-polylines", "stroke": [[0, 0.5, 0]],
              "width_range": [0.62, 0.67], "min_span": 15, "join_tolerance": 0.05},
    "label": {"style": "native_text", "id_pattern": "(Q1-\\d+)\\((\\d+)\\)",
              "match_distance_pt": 12, "match_margin_pt": 2}
  }}
}
```

区域 `parameters`、`unit_parameters`、`by_role.wiring` 按此顺序选择 `config.parameters` 中已定义的组。显式指定 `unit_parameters` 后，单组参数不再自动套用到未指定的其他页。规划时若选中未知组名，本次提取会在写入台账和更新结果之前停止。同一任务会沿用上次配置，旧任务已保存的错误角色选择可用 `{"by_role":{}}` 清除。

`classify_units` 的 `scan_review` 提示检查缺少组件轮廓的扫描接线页。若用首尾几个符号示意整串，按 `decision=reference`、`roles=["system"]` 登记。纯系统页 `reason` 只记同页已核读的局部视图名或取景框及图形特征，如简化组件串接至输入端、开关柜一次接线。串号、设备号和端口编号留到放大完整设备框后逐串反查。确有完整阵列的整页扫描接线图，选用含 `raster_wiring` 的参数组。整页栅格且未发现组件轮廓时，无扫描参数的整页 `wiring` 保留在 `pending_units`，其余有效区域仍可计算。

实体路径确定后，核对设备号与屋面图注，从每串的串标和末块沿线读到 MPPT，再从该输入端逐条反查，保留跳号及同端多串。用 `electrical` 和系统图裁片位置补充实体路径的设备关系。

PDF 支持 `stroked-polylines`、`filled-triangles`、`filled-stroked-ribbons`。自动校准会归并同色、大小相近的组件轮廓，按当前尺寸组确定串标匹配距离。原生文字可识别 `Q1-01(2)` 和 `S01(14)` 等标注。短串号只表示局部编号，重号时需结合区域或逆变器核实归属。描边字形可提供 `calibration.glyph_distance` 和 `glyph_map`。扫描件使用 `raster_wiring` 及 `label.raster_outline_bounds_pt`，需根据原图指定参数。扫描 PDF 与单独的位图文件有不同的输入格式，服务只接受 PDF、DXF 和 DWG。

PDF 串标中心附近没有候选线路、且能读出串号和块数时，按原距离从文字框边缘补查。只有唯一近线、组件穿越无歧义、块数相符且无其他标注占用或竞争时，才保留这条推断关联。`match_evidence.method` 为 `unique_bbox_declared_count`，候选距离从文字框量起。

自动校准比较完整轮廓及按同色边段闭合的矩形数量，优先试算穿过多个组件的线路。有原生串标的带状线会比较拼接前后结果。若只找到轮廓，区域返回 `needs_correction`，保留区域证据，不计入有效拓扑。

若 `region_results` 出现 `outline_review`，逐处核对原图后，向 `extract` 提交 `config`，例如 `{"outline_reviews":{"P1-R1":[{"seqnos":[81,109],"reason":"原图斜线填充的屋面开口"}]}}`。按实际区域号列出确认的非组件，每个轮廓照录 `source_ref.seqnos` 全部图元号，全部保留时提交该区域的空列表。程序复用本任务该区域的实测参数，只更新 `module.exclude_outlines`。无需抄写参数，不要按设计总量删减轮廓。

`parameters.label.style` 为 `dash` 或 `fragmented_three_dashes` 时，按 `runs/<task_id>/regions/<region_id>/prepared.json` 的 `glyph_review_sheets` 顺序查看全部图集。每行六格，末行按实际格数，对照 `glyphs` 和原图逐行核读，同形横线也要逐格保留。将各区域已确认的字形 ID 到单字符的映射合并为一份 `config.glyph_map`，在同一任务重新调用 `extract`。没有认出的字符保留待核。简报用 `topology.strings[].label_text` 核对拼写，用 `manifest.access_rows` 核对表内串号及端子。临时路径编号不能代替串标，图面串标不能消除表内重号或缺号。

CAD 自动试算完整多段线和分段线。可显式选择 `cad_polyline` 或 `cad_segmented`。前者可设置 `terminal_blocks`，后者包含 `module_size`、`size_tolerance`、`wire_color`、`label_pattern`、`join_tolerance`、`min_intersection`、`max_center_offset`、`match_distance`、`match_margin` 等参数。两者都在区域合并后统一匹配接入表。

```json
{"mode":"cad_polyline","parameters":{"roof":{"module_layer":"组件","wire_layer":"直流线","label_layer":["串标"]}}}
```

已有原图清单可用 `mode=manual_pdf` 和 `manifest` 提交。清单含 `source`、`inventory`、`labels`、`routes`、`unresolved`。`inventory.type=explicit` 时用 `modules`，每块组件有 `module_id` 和 `bbox` 或 `polygon`。`grid` 使用 `row_bounds`、`column_bounds` 和 `occupied_runs`，路径可用 `row_runs`。只知道组串时保留 `labels`，缺失路径会生成问题。

### 根据问题修正

从 `issues.issues` 读取原图位置和目标 ID。`view_unit` 使用其中的 `source_ref.unit_id` 与 `bbox`。回到同一任务，只提交发生变化的 `config.corrections`。

先处理只接一台逆变器的屋面。同批取完整图注和系统图设备框，核读逐串接入段直至末行，逐端反查串号和末块。每核完一台就提交，`inverter_id` 引用屋面说明，`mppt` 引用系统图。重号用路径区分，`candidate_group_ids` 与串标前缀相悖时记录两种依据，缺少直接接入证据就留空。`checked_refs` 复用实际查看的原图 `source_ref`，同一证据可供多个问题引用。缺表附目录及系统页，重号或数量冲突附完整线路、设备名称和表内行列。截断的行、单个串标框不足以支持这些判断。

```json
{
  "corrections": [
    {"type":"label","region_id":"roof-A","route_id":"R-07","string_id":"Q1-03","count":2,"bbox":[95,90,145,105]},
    {"type":"electrical","region_id":"roof-A","route_id":"R-07","inverter_id":"Q1",
     "status":"inferred","basis":"串标前缀与相邻逆变器框编号一致","source_ref":{"unit_id":"P1","bbox":[70,60,145,105]}},
    {"type":"electrical","region_id":"roof-A","route_id":"R-07","mppt":"MPPT2","terminal":"PV3",
     "status":"confirmed","basis":"接入表第三列与线路标注一致","source_ref":{"unit_id":"P2","bbox":[712,20,740,105]}}
  ]
}
```

| `type` | 定位与提交内容 |
|---|---|
| `label` | `region_id`、`route_id`、`string_id`、`bbox`，可带 `count`、`group_id`、`label_text` |
| `route` | `region_id`、`route_id`、`basis`，提供区域原始 `ordered_module_ids` 或无序 `member_ids` 之一 |
| `access_row` | `region_id`、`row_id`、`basis` 及改正的 `string_id`、`count`、`inverter_id`、`mppt`、`terminal` 字段 |
| `continuation` | 两条路径的 `from_route_id`、`to_route_id`，前段末组件 `from_module_id`、后段首组件 `to_module_id`、原图续接标记 `marker` 和依据 `basis` |
| `electrical` | `region_id`、`route_id`、`basis` 及 `inverter_id`、`mppt`、`terminal` 至少一项。附原图 `source_ref`，推断值单独提交并标注 `status=inferred` |
| `unresolved` | `issue_id`、`reason`、非空 `checked_refs`，例如 `[{"unit_id":"P2","bbox":[60,30,160,110]}]`。仅适用于 `can_defer=true` 的问题 |

同类型、同目标的新修正更新旧决定。使用原定位键和 `remove=true` 可撤销。路径变化后找不到原对象会产生 `stale_correction`，需要重新定位。重算期间保留其他区域的有效几何。同一任务按顺序调用，原图替换后重新 `discover`。

### 交付

| `status` | 含义 |
|---|---|
| `needs_classification` | 补齐 `pending_units` |
| `needs_correction` | 还有问题需要回查，按 `issues` 定位 |
| `completed` | 已处理当前整册范围，程序检查通过 |
| `completed_with_unresolved` | 证据查完，仍有推断或未知项，随结果一同交付 |
| `failed` | 图纸变更或区域计算失败，查看 `region_results` 和错误位置，其他区域结果保留 |

任务位于 `runs/<task_id>/`。`units.json` 保存范围，`settings.json` 保存任务参数，`corrections.json` 保存修正。`regions/<region_id>/` 下保存 `extraction.json` 和接线区域的 `calibration.json`。`result/` 下的 `manifest.json` 保存原始候选与来源，`topology.json` 保存组件、组串和电气连接，`issues.json` 和 `label_candidates.json` 提供回查位置。`result.json` 汇总覆盖、缓存复用、问题数量和逐字段证据状态。

`canonical` 仅表示几何顺序。`membership_only` 保留成员且无串联边。`electrical_topology.string_connections` 分别记录逆变器、MPPT 和端子的 `confirmed`、`inferred`、`unresolved` 及依据。通过内部检查不等于真实图册的独立准确率。

## 开发验证

```bash
python3 -m pytest -q
ruff check scripts
```
