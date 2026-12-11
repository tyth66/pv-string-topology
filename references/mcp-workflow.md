# 光伏拓扑 MCP 调用

工具边界是强类型的（错误码表见 [任务契约](task-contract.md#错误码)）：协议错误（`isError=true`）与业务拒绝共用同一个信封，按 `error.code` 与 `error.field` 处理即可。`discover`/`extract`/`finalize`/`advance` 返回 `TaskResult`（含 `Diagnostic`、`NextAction`、`ArtifactIndex`、`ReviewWork`、`RequestError`），`read_artifact` 返回 `ArtifactResult`，`view_evidence`/`view_evidence_batch` 返回 `EvidenceResult`。输入的 `config` 按 `TaskConfig`（`ReviewConfig`、`WholeBookConfig`、`PageCheck`、`StringCheck`、`Holdouts`）校验，未知字段一律拒绝并回报字段路径，不会被静默忽略；`view_evidence` 的 `request` 同理。

常规路径只有四个工具：`discover` → `advance` → 需要图纸判断时用 `view_evidence_batch` 取证 → 交付时用 `read_artifact` 取正式产物。`extract` 与 `finalize` 保留为兼容与调试入口，调用方不必自己编排它们的顺序。每次返回都带 `stage`（当前流水线阶段）与 `task_revision`；`review_work` 的每一项都回答：为什么（`reason_code`、`why`）、判断什么（`kind`、`items`）、证据在哪（`requests`）、怎么提交（`submission.config_field`）、何时算完成（`completion`）、失败怎么恢复（`recovery`），并用 `work_id`/`revision` 标识该工作项：`work_id` 是逻辑工作对象（类型 + 目标），`revision` 绑定该决策的全部输入——`items[].revision`、`requests`、`evidence_pending`、`remaining`、原件摘要、草稿指纹与 `task_revision`。客户端按 `work_id` 缓存、按 `revision` 失效，输入一变 `revision` 必变。

同一子代理用 `discover` 绑定本次图册，再用 `advance` 推进范围审核、提取、复核和发布。`extract` 与 `finalize` 可分别提交配置，但**只有整册复核通过才能发布**：任务缺 `whole_book` 时 `finalize` 返回 `whole_book_required`。MCP 自动保存配置，子代理提交图纸判断和证据引用。

| 工具 | 参数 |
|---|---|
| `discover` | `source` 为项目内原图路径，`reference_sources` 用来源 ID 对应独立原图路径。特殊 CAD 串号可在此设置 `label_pattern`。返回 `task_id` 和盘点索引。 |
| `extract` | 用同一个 `task_id` 和 `config` 提交范围、参数和独立样串。配置在写入前校验：不合法时返回 `request_status=rejected` 与 `error.field`，任务保持不变。有缺项时按 `next_action.fields` 补齐再调用。 |
| `finalize` | 同一 `task_id` 的整册草稿就绪后，批量提交修订并审计发布。草稿可直接完成时省略 `config`。任务缺 `whole_book` 时以 `whole_book_required` 拦回，改用 `advance` 或先提交整册复核。 |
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

事前留样通过 `holdouts.calibration_string_ids` 和 `holdouts.samples` 提交。没有使用任何组串定参时，显式提交 `calibration_string_ids: []`。从未参与定参的原图组串中选择独立样串。每条样串都要显式填写 `inverter_id` 和 `mppt`，未知填 `null`。组件顺序使用 `ordered_module_refs`，PDF 也可提交按原图顺序读到的 `ordered_module_points`，两种形式选一。描边折线的 `route_ref` 保留完整 `path_items`。

用 `read_artifact(role="preflight_report")` 查看区域摘要和明细入口。通过 `section` 读取 `scope_assessment`、`calibration_candidates`、`regions` 或 `access_blocks`。区域的 `holdout_status` 表示待补样串、已提供区域样串或已有冻结计划。接入区块的状态表示待补证据、已有样串或已记录未决原因。独立抽查结果以发布报告的验收项为准。

PDF 串标用原生文字绘制但编码读错时，在 `extraction.parameters.<画法名>.label` 使用 `style: "outlined_text"` 和 `outline_bounds_pt: [x0, y0, x1, y1]`。框选原页上串标所在区域，坐标用 PDF 显示坐标，裁框须在对应提取区内。按 [矢量画法说明](vector-workflow.md) 配置字高、间距和串号格式，在 `extraction.calibration.glyph_distance` 设置字形模板距离。第一次 `extract` 生成 `glyph_atlas`，通过 `view_evidence` 核对模板后用 `review.glyph_map` 补交映射，再调用同一任务的 `extract`。串标定位使用原页和 `bbox`，组件和线迹沿用原图定位。若串标已经是填充轮廓，只设置 `style: "outlined_text"` 和字形参数。

扫描 PDF 的串标使用 `style: "outlined_text"` 和 `raster_outline_bounds_pt`。对左侧串标、水平走线和右侧 MPPT 括线的单线图，同一画法组可加 `raster_wiring` 提取可见组件符号和走线。串标与 MPPT 共用 `glyph_atlas` 和 `review.glyph_map`。在 `preflight_report.regions[].raster_wiring` 查每串的追踪状态、MPPT 读取结果和缺口原页定位。断线和多解进入复核。发布时将所得成员记为部分路径，保留画出的符号和证据。参数见 [扫描单线图画法](vector-workflow.md#扫描单线图的组件和接线)。

用 `preflight_report.glyph_index` 按图谱从左到右、从上到下的顺序读取字形 ID 和原图定位。提交字形映射后，`preflight_report.regions[].label_readings` 显示解码结果。冻结前，将与原图核对一致的 `label_readings[].source_ref` 和 `route_candidates[].source_ref` 用作串标和线迹定位。组件顺序仍沿原图独立读取。看到草稿后，把拓扑修订提交到 `review`。确实需要订正样串预期时保留出处，报告将该串列入事后抽查。

`preflight_report.shared_labels_across_pages` 给出不同提取页的同名串标数量和原图定位。用它核对总图、放大详图和实际续页。确认两处画的是同一批物理串后，保留一处作为 `extract`，另一处记为 `reference` 并提交原图依据。

默认原图先读模式会在留样冻结前调度三种补查。优先完成 `review_work` 给出的工作项，再冻结样串或提交逐串观察。

| 工作项 | 取证与提交 |
| --- | --- |
| `review_duplicate_views` | 对照所列页或区域的串标、端点、比例和覆盖范围。确认重复时，通过 `scope.regions` 保留信息更完整的一份提取范围，重复区域记为参考，并同步更新 `review.whole_book.pages`。只在详图出现的线路仍要提取。确认各区域实际独立时，提交 `review.whole_book.view_checks: [{source_refs, reason}]`，`source_refs` 保留工作项中所有对照框。 |
| `calibrate_width` | 查看 `items[].trials` 内的实测宽度区间、未归属数、重复归属数与样例位置。核对原图确是串联线迹后，按 `parameter_path` 更新对应的 `cable.width_range`。用 `read_artifact(role="task_config")` 取当前 `extraction`，保留其他配置后通过 `advance` 重跑。 |
| `resolve_component_ownership` | 同批查看组件轮廓和竞争线迹，辨认实际串联路径、邻串跨越及标注线。修改对应参数组的线迹筛选或组件相交判定。原图缺少区分依据时登记带定位的整册 blocker。 |

宽度试算只比较候选几何归属。正式结果还需由原图独立样串、逐串观察、整册对账和审计支持。

读取文档不需要任务 ID。可用 `role` 为 `skill`（导航）、`workflow`（本文件）、`fields`（任务契约）、`review_rules`（复核规则）、`calibration`（画法与校准）、`manifest_rules`（清单语义）或 `io_schema`。诊断里的 `guide` 字段直接给出该读哪个；文档每行带行号，`limit` 最高 300，超出返回预算时按 `total`/`next_offset` 分页。

### PDF 校准

1. **组件轮廓。** 读取 `calibration_candidates.regions` 对应裁框的 `outline_counts`，比较单个闭合路径和多段重建候选的数量。打开有代表性的原图裁框，用带序号的样例确认哪些确为组件。单个闭合图元省略 `module.style`，分段外框使用 `segmented_rectangles`。用 `segmented_outline_sizes` 核对同尺寸的多种颜色，再按原图中确认的尺寸波动填写 `size_bands_pt`，按确认的颜色填写 `strokes`。候选数量包含同形图元，示例参数只覆盖示例的尺寸和颜色。复查同一裁框内规则阵列的漏检与误检。
2. **串标读取。** 三短横分片串标用 `view_evidence(kind="pdf_geometry")` 框住一条完整原图串标。按同一缩放下的多个样本读取 `fragmented_dash_candidates` 的节距、宽高和相邻短横中心纵差，再量其字高和横纵波动。`calibration_stages.labels` 分别给出检测串标数、完整解码数、未映射数和成功绑定数。通过 `label_readings[].calibration_match` 查缺字、显式格式不符、无相近线迹或绑定待核，按定位查看原图。解码完整仍需核对串号原文和实际走线。
3. **线迹与绑定。** 对一段已确认直线、一个短折返或接头及相邻注释各取原图局部量测。对填充线迹，从 `strip_candidates` 比较长短样例的原图序号、轴线、长度和宽度，再确定 `width_range` 与 `min_span`。逐点核对真实连接处的端点间隙，再调整 `join_tolerance`。从 `calibration_stages.linework` 检查有组件内区穿越、无穿越、待核查线迹和被多条线索争用的组件。对照样例回查组件框和真实接头，再检查串标匹配距离。

`advance` 或 `extract` 拒绝 PDF 画法时，`calibration_feedback` 可给出画法字段、对应量测入口和受支持的样式。重复拒绝时直接打开对应局部原图，按量测重新提交。合法试调可在区域摘要的 `calibration_comparison` 查看相对同一裁框前一次有效预检的改动字段和计数差。重复读取或无改动提交时保留上次差值。保留最近一次已核实的参数，每一轮只改一个来源明确的变量。计数和候选绑定用于定位问题，实际连接仍依原图核对。

## 原图取证

| `request.kind` | 参数和返回值 |
|---|---|
| `image` | `roles` 为 `result` 索引中的缩略图或字形图谱用途名。一次最多四张。 |
| `pdf_crops` | `crops` 每项含原页 `page`、可选显示坐标 `bbox` 和 `scale`。省略 `bbox` 看整页。省略 `crops` 按 `review_queue` 生成共同证据裁图，可用 `offset` 翻页。 |
| `pdf_geometry` | `boxes` 每项含 `page` 和 `bbox`。返回原图轮廓、线宽及画法量测。 |
| `pdf_objects` | 指定 `page`，用 `objects: words` 查原字词框，或用 `objects: paths` 查原路径。支持 `bbox`、路径的 `seqnos` 和分页。要看路径项时传 `include_items: true`。 |
| `pdf_table_grid` | `blocks` 每项含 `id`、`page`、`bbox` 和 `columns`。返回定位后的行列、叠加图和 `grid_id`。 |
| `pdf_table_rows` | `rows` 是原图转录数组。可按 `grid_id` 加块 ID 和行号定位，也可直接提交字段框。返回可直接提交到 `review.access` 的 `access` 数组。 |
| `pdf_native_access` | 读取已在本任务 `extraction.calibration.access_tables` 配置的原生接入表。省略 `table_id` 时先返回表的摘要与 `table_ids`，再用 `table_id` 取该表的行（`offset`/`limit`/`select_fields` 分页）；每页都带 `next_request` 供直接续读。 |
| `bitmap` | `bbox` 是原图像素框，省略时查看整图。返回图像以及原图和展示的像素尺寸。 |
| `cad_view` | `layout` 必填，可加 WCS `bbox`、`layers`、`handles`。返回布局图片和所列实体。DWG 默认使用本次绑定的 DXF 转换件。 |
| `cad_entities` | 指定 `layout` 和 `types`，可用 `layers`、`text_pattern` 和分页筛查原图实体及句柄。 |
| `cad_access` | 指定 `layout` 和 `table_layer`，可加 `text_layer` 及 `line_tolerance`。省略 `table_id` 时先返回表的摘要（`table_id`、表头定位、行数），再用 `table_id` 取逐串行（`offset`/`limit`/`select_fields`）；每页都带 `next_request`，单行超预算时给出可选 `select_fields` 与 `keys`。 |
| `cad_proposal` | 从 `read_artifact(role="cable_proposals", section=["proposals"])` 选择候选句柄，再用 `handle` 读取原图线迹、组件轮廓和接入表文字。默认级别返回候选串号和原图证据，各组件轮廓统一绘制。确认后用响应的 `proposal_sha256` 和句柄填写 `review.cable_acceptance`。 |
| `draft_overlay` | 草稿阶段查看组件轮廓与提取线迹。PDF 指定 `page`，同页有多图框时可用 `offset`。CAD 返回草稿绘图范围。 |
| `path` | 用 `string_id` 及可选 `module_ids` 查看草稿中源线迹的组件内穿和中心距离。按组件分页（`offset`/`limit`/`select_fields`），返回 `next_request`。 |

PDF 和位图取证默认使用 `main`。外部参考件通过可选的 `source_id` 指定。坐标、表格定位和原图判定规则见 `fields` 与 `review_rules`。

## 发布结果

`needs_input` 时补字段，`needs_review` 时集中回查草稿的 `review_queue`。终态 `completed` 或 `completed_with_unresolved` 对应一份已审计发布。用返回的 `result_path` 交付 `result.json`，其文件目录下的产物索引指向 `topology.json` 和 `report.json`。缺逐串 MPPT 证据时保留已证实成员及候选。

项目内原图由本地 MCP 读取，任务数据写入 `runs/mcp/<task_id>/`。

## 自主复核批次

`discover` 已把质量级别写进任务，默认是正式级别 **source-first**（`whole_book = {guided: true, source_first: true, observation_first: true, policy_version: 2, pages: [], page_checks: [], string_checks: []}`）：逐页二读，逐串先记录原图观察，再用 `ordered_module_refs`/`ordered_module_points` 或 `member_refs` 表达独立读取的顺序。没有 `policy_version` 的旧任务按版本 1 执行，不会静默切换。需要较轻的级别时，在任务开始前（`result/work/` 下还没有 `profile.json`/`prepared`/`draft.json`/`coverage.json`）于第一次带 config 的调用里显式声明 `source_first: false`（整册复核沿用草稿成员，`guided` 级别）或同时提交 `guided: false` 和 `source_first: false`（页登记 + census/access_checks/verified，`whole_book` 级别）；开始后级别只能加强。发布前必须补齐 `pages`、`census` 与 `access_checks`。启用后，在 `advance.review_work` 或 `read_artifact(role="review_work")` 看最先需要处理的工作：`kind` 指明要提交什么——`pages`/`page_checks`/`string_checks` 对应同名字段，`census`/`access_checks` 清整册缺口，`resolve_route`/`resolve_inverter`/`resolve_mppt` 表示该串前置证据不足（成员未知、缺逆变器、MPPT 未处理），其 `items[].needs` 说明要补什么、`items[].fields` 给出具体提交路径（`extraction.manifest`、`review.inverter_groups`、`review.whole_book.inferences` 等），此时提交 `string_checks` 不会生效；`resolve_difference` 表示复核结论与草稿不一致需重读；`blocked` 表示已记录 `whole_book.blocker`，或该串引用区域已全部取过、连续调用仍无新证据，此时以 `reason_code=no_new_evidence` 要求提交有定位的未决记录。`blocked` 回复的 `next_action` 为 `null`、`stage=blocked`；无进展的配置阶段也会以 `no_progress` 诊断和 `next_action=null` 停下，按诊断的 `fields` 补齐或登记 blocker，不要重复同一调用。可复核的串优先于前置缺口：已被整册决定记录的串（含草稿 `mppt_status` 为 `unresolved`）先走复核，只有没有任何可复核串时才要求补前置证据。引用其中的 `section` 在 `whole_book_review` 中分页读取明细。同一个任务保存所有已提交的批次。

| 字段 | 每条记录 |
|---|---|
| `page_checks` | `target` 和 `revision` 使用 `guided_pages` 返回值。用 MCP 的原页或全布局证据提交 `source_ref` 和 `reason`。PDF 和位图使用完整原图框，CAD 使用来源 ID 和布局。显式提交从第二轮读图得到的 `wiring`、`access`、`continuations`，无则传空数组。可复用已核对的区域定位。 |
| `string_checks` | 轮次计划给出 `requests`（要取的证据）、`assignment`（每个请求覆盖哪些 `string_ids`）、`images`（本轮图片数）与 `note`。四张图是单次调用上限而非单串上限：本轮取不完证据的串以 `status=evidence_pending` 和 `remaining_evidence` 列出（`evidence_pending` 汇总其 `string_id`），取完再调 `advance` 取下一批，集齐后提交该串结论。`string_id` 和 `revision` 来自 `guided_strings`。新任务先提交原图独立观察，再查看差异和前置缺口。原图先行模式下 `guided_strings` 每条带 `label_ref`、`route_ref`、`evidence_refs`（该串要读的接入行等原始定位）、`inverter_refs`、`mppt_refs` 与 `missing_prerequisites`（只列缺失的证据类型 `route`/`inverter`/`mppt`）；这些是原图定位，不是结论值。`resolve_*` 的分流依据就是后者，所以隐藏结论不会把缺 MPPT 的串误判成缺路径。新任务每条提交 `observed_string_id`（从原图读到的串标），并填写 `label_ref`、`route_ref`、`inverter_id`、`inverter_refs`、`mppt`、`mppt_status`、`mppt_refs`、`reason`。原图先行模式以 `ordered_module_refs` 或矢量 PDF 的 `ordered_module_points` 表达独立读取的组件顺序，坐标沿用原页显示坐标。扫描部分路径填可见成员顺序。路径或顺序经补查仍无证据时，可提交 `member_refs` 和 `path_unresolved: {field, reason, source_refs}`。前提是独立核对的成员与草稿已证实的无序成员一致。原有 guided 调用仍可提交 `module_ids`。 |
| `blocker` | 证据用尽且阻止发布时提交 `reason`、非空 `source_refs` 及适用的 `string_ids`。记录会保存在 `whole_book_review.guided_blocker` 和结果诊断中。用 `blocker: null` 恢复处理。 |

`page_checks` 按来源和页或布局合并，`string_checks` 按物理串 ID 合并，只提交本批更新。原有 `pages`、`census`、`access_checks`、`inferences` 和 `mppt_unresolved` 仍按原契约提交。启用后逐串确认使用 `string_checks`。测试全量重核时可提交 `reset_string_checks: true` 清空既有逐串确认。

当 `guided_pages` 显示 `different` 时，核对 `differences` 并修正区域登记。续页目标也要落在已登记的实际接线区。收到预检缺项时按 `next_action.fields` 补齐，可与同一批原图判断一起提交。

原图先行模式返回串标、线迹的原图定位以及核对差异，草稿的成员顺序由服务端比对。复核可读取 `preflight_report.regions[].route_candidates[].points_pt` 和 `component_candidates[].outline_pt`，它们分别返回候选线迹顶点和独立组件轮廓。沿原图确认线迹、折返和相邻候选，再独立确定成员。端口可分别填 `confirmed`、`inferred` 或 `unresolved`。缺证时先提交 `mppt_unresolved`，`mppt` 填 `null`。有效的新结论写回原有复核字段后，按新修订号确认。只有未受影响的确认可跨草稿版本沿用，发布仍检查整册清点、接入区和逐串门禁。

原生 PDF 表格的区块头作为区块标识。预检 `access_blocks[].source_ref` 可直接用于 `holdouts.access_blocks`，结合该块 `candidate_rows[].source_ref` 登记同串同 MPPT 的 `access_ref`。原图先行模式冻结预期后，`holdouts.samples` 和 `access_blocks` 保持原样。补查用 `holdouts.followups`，其字段同样串并附原图订正理由 `reason`。被订正的样串参加普通抽查，冻结记录仍用于区分事前独立留样。

大列表使用 `select_fields` 限定返回字段，并按 `next_offset` 翻页。例如对 `["regions",0,"label_readings"]` 读取 `["label_text","source_ref","candidate_string_id","candidate_route_ref"]`，确认串标后可省略字形数组。读取原图轮廓可只选 `bbox` 和 `outline_pt`。发布后一次调用 `read_artifact(role="audit", publication_id=..., brief=true)` 取得复算状态与门禁摘要。用已发布的 `report` 查看详细审计和逐项差异。
