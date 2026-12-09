# 光伏拓扑 MCP 调用

同一子代理用 `discover` 绑定本次图册，再用 `advance` 推进范围审核、提取、复核和发布。原有 `extract` 与 `finalize` 仍可分别调用。MCP 自动保存配置，子代理提交图纸判断和证据引用。

| 工具 | 参数 |
|---|---|
| `discover` | `source` 为项目内原图路径，`reference_sources` 用来源 ID 对应独立原图路径。特殊 CAD 串号可在此设置 `label_pattern`。返回 `task_id` 和盘点索引。 |
| `extract` | 用同一个 `task_id` 和 `config` 提交范围、参数和独立样串。有缺项时按 `next_action.fields` 补齐再调用。 |
| `finalize` | 同一 `task_id` 的整册草稿就绪后，批量提交修订并审计发布。草稿可直接完成时省略 `config`。 |
| `read_artifact` | 通过 `task_id` 和结果索引中的 `role` 读取 JSON。`section` 指定字段路径，`where` 按字段筛选列表，`offset` 和 `limit` 分页。用 `role: audit` 和 `publication_id` 复算该次发布。 |
| `view_evidence` | 用 `task_id` 和带 `kind` 的 `request` 调用下表，返回图片或可引用的原图证据。 |
| `advance` | 用 `task_id` 和可选 `config` 启用整册门禁。执行本次可确定的检查、重跑和发布，直到需要图纸判断或完成。 |
| `view_evidence_batch` | 用同一个 `task_id` 提交 1 至 4 个原图证据请求，单批最多返回四张图。每项的 `image_offset` 和 `image_count` 指明图片位置。 |

### 整册复核配置

整册复核字段放在 `config.review.whole_book`。单次提交可只更新下表中一部分字段，已存字段继续有效。每个列表如果更新就发送完整列表。使用 `read_artifact(role="whole_book_review")` 读取 `targets`、`missing_pages`、`draft_sha256`、`census_gaps`、`access_gaps` 和 `unverified_strings`。使用 `read_artifact(role="whole_book_strings")` 分页读取逐串草稿。

| 字段 | 内容 |
|---|---|
| `pages` | 每个原页或布局一项，含 `source_ref` 和原图复核 `reason`。可选 `wiring`、`access`、`continuations` 为原图定位数组，续接线目标同样须在提取范围内。PDF 分页用整页 `bbox`。CAD 布局概况可用 `{source_id, layout}`，接线区和 `scope.regions[].source_refs` 要用原图实体句柄，可从 `cad_entities` 或 `cad_view` 的实体项取得；WCS 裁框另填 `scope.regions[].bounds`。用于整区普查的实体范围应覆盖该区线路。 |
| `census` | 每个 `wiring` 定位一条 `{source_ref, string_ids}`。用相同的范围定位，按原图清点物理串并对应草稿的全局组串 ID。发现漏串先修复范围、画法或草稿，再提交实际清单。 |
| `access_checks` | 每个 `access` 定位一条 `{source_ref, reason}`，记录第二轮表格判断及其涉及的设备、阵列或冲突。 |
| `verified` | `{draft_sha256, string_ids}`。子代理仅登记已经沿原图核对组件归属、顺序和逆变器的组串。拓扑或范围变化后，用新摘要登记重核结论。 |
| `inferences` | 每条 `{string_id, candidates, constraints}`。例如 `candidates: {"MPPT1": 原图定位, "MPPT2": 原图定位}`。每条约束为 `{allowed: ["MPPT2"], source_refs: [原图定位], reason: "表中明确标注第一路保留"}`。MCP 求交并记录剩余及排除依据，唯一时标记 `inferred`，有多解时保留未决。 |
| `mppt_unresolved` | 每组 `{string_ids, source_refs, reason}`，记录回查后仍无逐串端口声明或存在多解的原因及位置。 |

原生接入证据修订仍提交到 `config.review.access`。先调用 `advance` 得到修订后的草稿，再按最新摘要完成核对。已有独立样串用于查证，逐串复核仍需覆盖整册。使用 `read_artifact(role="audit", task_id=..., publication_id=...)` 复核发布快照。

样串与当前原图结果的具体冲突会阻止发布。事前独立抽查覆盖度与全册逐串复核分别记录。如果所有原图区域、接入表和组串均已完成直接复核，事前样本覆盖不足仍写入报告。

CAD 预检的 `cad_components` 和 `cad_routes` 提供候选轮廓或线迹的原图句柄，按各自字段分页读取。子代理依原图连线登记样串。此处只返回分开的原图几何和定位。

`config` 接受任务契约中的 `scope`、`holdouts`、`extraction` 和 `review`。提交 `scope` 或画法配置时替换对应整节。`extraction` 仅含 `expected_counts` 或 `manifest` 时，更新这些字段并沿用已有模式和画法。`holdouts` 和 `review` 按字段更新，补样串时会保留原有定参串。`review` 中值为 `null` 表示撤回该字段。不提交的节沿用当前任务。用 `read_artifact(role="task_config", task_id=...)` 查看当前配置。将描边字形映射对象写入 `review.glyph_map`。将手工 PDF 或位图的清单对象写入 `extraction.manifest`。

`finalize` 核对本次范围和提取参数是否对应最近一次整册草稿。返回 `draft_inputs_changed` 时，对同一任务调用 `extract` 生成新草稿。服务端已保存提交的配置。发布时可以补订证据、手工清单、原图计数和样串预期。样串订正计入事后抽查。

事前留样通过 `holdouts.calibration_string_ids` 和 `holdouts.samples` 提交。独立样串从未参与定参的原图组串中选择，两处的串号须互斥。每条样串都要显式填写 `inverter_id` 和 `mppt`，未知填 `null`。组件顺序使用 `ordered_module_refs`，PDF 也可提交按原图顺序读到的 `ordered_module_points`，两种形式选一。描边折线的 `route_ref` 保留完整 `path_items`。

用 `read_artifact(role="preflight_report")` 查看区域摘要和明细入口。通过 `section` 读取 `scope_assessment`、`calibration_candidates`、`regions` 或 `access_blocks`。区域的 `holdout_status` 表示待补样串、已提供区域样串或已有冻结计划。接入区块的状态表示待补证据、已有样串或已记录未决原因。独立抽查结果以发布报告的验收项为准。

PDF 串标用原生文字绘制但编码读错时，在 `extraction.parameters.<画法名>.label` 使用 `style: "outlined_text"` 和 `outline_bounds_pt: [x0, y0, x1, y1]`。框选原页上串标所在区域，坐标用 PDF 显示坐标，裁框须在对应提取区内。按 [矢量画法说明](vector-workflow.md) 配置字高、间距和串号格式，在 `extraction.calibration.glyph_distance` 设置字形模板距离。第一次 `extract` 生成 `glyph_atlas`，通过 `view_evidence` 核对模板后用 `review.glyph_map` 补交映射，再调用同一任务的 `extract`。串标定位使用原页和 `bbox`，组件和线迹沿用原图定位。若串标已经是填充轮廓，只设置 `style: "outlined_text"` 和字形参数。

扫描 PDF 的串标使用 `style: "outlined_text"` 和 `raster_outline_bounds_pt`。对左侧串标、水平走线和右侧 MPPT 括线的单线图，同一画法组可加 `raster_wiring` 提取可见组件符号和走线。串标与 MPPT 共用 `glyph_atlas` 和 `review.glyph_map`。在 `preflight_report.regions[].raster_wiring` 查每串的追踪状态、MPPT 读取结果和缺口原页定位。断线和多解进入复核。发布时将所得成员记为部分路径，保留画出的符号和证据。参数见 [扫描单线图画法](vector-workflow.md#扫描单线图的组件和接线)。

用 `preflight_report.glyph_index` 按图谱从左到右、从上到下的顺序读取字形 ID 和原图定位。提交字形映射后，`preflight_report.regions[].label_readings` 显示解码结果。冻结前，将与原图核对一致的 `label_readings[].source_ref` 和 `route_candidates[].source_ref` 用作串标和线迹定位。组件顺序仍沿原图独立读取。看到草稿后，把拓扑修订提交到 `review`。确实需要订正样串预期时保留出处，报告将该串列入事后抽查。

三短横分片串标可先用 `view_evidence(kind="pdf_geometry")` 框选一条完整原图串标，从 `fragmented_dash_candidates` 查看三处短横的源图元、宽度和字符节距。每种缩放比例分别取样，按原图量取字高，并根据多个样本的宽高波动设置短横容差。分段组件候选按尺寸和描边颜色列出，确认多个颜色均为组件边框时，在画法中用 `module.strokes` 一并纳入。

`preflight_report.shared_labels_across_pages` 给出不同提取页的同名串标数量和原图定位。用它核对总图、放大详图和实际续页。确认两处画的是同一批物理串后，保留一处作为 `extract`，另一处记为 `reference` 并提交原图依据。

读取文档不需要任务 ID。可用 `role` 为 `skill`、`mcp_workflow`、`task_contract`、`agent_review`、`vector_workflow`、`manifest_format` 或 `io_schema`。文档按行分页，完整技能正文可用 `limit=100`。

## 原图取证

| `request.kind` | 参数和返回值 |
|---|---|
| `image` | `roles` 为 `result` 索引中的缩略图或字形图谱用途名。一次最多四张。 |
| `pdf_crops` | `crops` 每项含原页 `page`、可选显示坐标 `bbox` 和 `scale`。省略 `bbox` 看整页。省略 `crops` 按 `review_queue` 生成共同证据裁图，可用 `offset` 翻页。 |
| `pdf_geometry` | `boxes` 每项含 `page` 和 `bbox`。返回原图轮廓、线宽及画法量测。 |
| `pdf_objects` | 指定 `page`，用 `objects: words` 查原字词框，或用 `objects: paths` 查原路径。支持 `bbox`、路径的 `seqnos` 和分页。要看路径项时传 `include_items: true`。 |
| `pdf_table_grid` | `blocks` 每项含 `id`、`page`、`bbox` 和 `columns`。返回定位后的行列、叠加图和 `grid_id`。 |
| `pdf_table_rows` | `rows` 是原图转录数组。可按 `grid_id` 加块 ID 和行号定位，也可直接提交字段框。返回可直接提交到 `review.access` 的 `access` 数组。 |
| `pdf_native_access` | 读取已在本任务 `extraction.calibration.access_tables` 配置的原生接入表。 |
| `bitmap` | `bbox` 是原图像素框，省略时查看整图。返回图像以及原图和展示的像素尺寸。 |
| `cad_view` | `layout` 必填，可加 WCS `bbox`、`layers`、`handles`。返回布局图片和所列实体。DWG 默认使用本次绑定的 DXF 转换件。 |
| `cad_entities` | 指定 `layout` 和 `types`，可用 `layers`、`text_pattern` 和分页筛查原图实体及句柄。 |
| `cad_access` | 指定 `layout` 和 `table_layer`，可加 `text_layer` 及 `line_tolerance`。返回表头与逐串候选，可用于正式提取前读表。 |
| `cad_proposal` | 用 `handle` 查看候选叠加和提案摘要。确认后用相同摘要及句柄填入 `review.cable_acceptance`。 |
| `draft_overlay` | 草稿阶段查看组件轮廓与提取线迹。PDF 指定 `page`，同页有多图框时可用 `offset`。CAD 返回草稿绘图范围。 |
| `path` | 用 `string_id` 及可选 `module_ids` 查看草稿中源线迹的组件内穿和中心距离。 |

PDF 和位图取证默认使用 `main`。外部参考件通过可选的 `source_id` 指定。坐标、表格定位和原图判定规则见 `task_contract` 与 `agent_review`。

## 发布结果

`needs_input` 时补字段，`needs_review` 时集中回查草稿的 `review_queue`。终态 `completed` 或 `completed_with_unresolved` 对应一份已审计发布。用返回的 `result_path` 交付 `result.json`，其文件目录下的产物索引指向 `topology.json` 和 `report.json`。缺逐串 MPPT 证据时保留已证实成员及候选。

项目内原图由本地 MCP 读取，任务数据写入 `runs/mcp/<task_id>/`。
