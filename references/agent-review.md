# 子代理执行与原图复核

委派方提供本次原图。同一子代理用一个 MCP 任务完成范围判定、独立留样、证据复核和审计。

按[技能主流程](../SKILL.md)执行。缺项时按 `next_action.fields` 补充同一份任务。草稿阶段从 `review_queue` 读取失败门禁、共享证据冲突和区域缺证组，从 `draft_topology` 查完整候选。只有新证据能改变判断时才修订。

同一种画法先批量提交代表性裁区，核对图例、连接语义、典型串和易混位置。确认一条线是标注引线、普通轮廓或重复视图后，按其可定位的画法和覆盖范围处理同类候选。确认为同一范围缺少逐串线迹或接入证据时，用一条 `review.source_issues` 记录影响范围及出处，保留已确认层级，完成待复核发布。范围跨多个独立区域时核对每个区域。仅当有另一种可用画法、可定位接入表或其他能区分候选的证据时，再展开下一轮校准或逐串裁图。

## 冲突处理

1. 先读 `review_queue.shared_evidence_groups`，对引用同一原图表块、线迹或证据框的多项冲突集中取证。调用 `view_evidence` 的 `pdf_crops` 并省略 `crops`，从草稿队列批量查看共同证据裁图。沿 `topology_issue_indices` 回查每项候选，再核查没有共同出处的独立冲突。同一页上的不同定位分别核查。
2. 脚本先按排他归属及明确接入证据处理。若多条 PDF 接入表记录仅对应同一物理串，保留一致的 MPPT 和端子；块数或端子冲突只影响该字段。一个表行仍可能对应多个物理串时，保留候选。
3. 子代理查到能排除其它候选的原图证据后，批量写回同一任务的 `review.labels`、`review.access` 或 `review.inverter_groups`。按物理组串 ID 提交 `review.access` 时，从草稿复制原串标的定位到 `plan_ref`，用 `source_ref` 引用实际声明设备或端口的原图位置。字形映射与 CAD 提案由同一子代理通过原图判读，可在这次修订中一起提交。
4. 确认本次资料无法区分候选时，保留原文、候选、出处和已确认的层级。把同一缺证范围和候选在 `review.source_issues` 登记一次，或保留已有未决记录。确认结束复核后执行 `finalize`，在同一次调用中审计并发布。

## 留样和边界证据

先读 `preflight_report.calibration_candidates` 中的量测和同画法候选。按原图确认后写入参数。报告的 `regions[].boundary_gaps` 标出疑似裁掉的线迹和框外串标。用 `regions[].holdout_status` 核对留样范围。打开分页图谱，用 `label_readings` 将原生文字或字形 ID 定位到原串标。遇到重号时，用 `label_readings[].candidate_string_id` 填写样串和定参串的组串键，在原图核实对应的标签和 `candidate_route_ref` 后，再用这些定位填入样串。组件顺序沿原图独立读取。结合 `route_candidates`、`component_candidates` 和原图裁区比对样串。

沿原图接线的实际转折独立记录组件顺序，可填写 `ordered_module_refs` 或 `ordered_module_points`。用 `route_ref` 引用具体原图线迹；预检有 `candidate_route_ref` 时核对后沿用其图元定位。自动线迹与组件求交得到的顺序用于正式提取和事后比对。冻结前使用索引中的报告、图谱和原图。PDF 的 `access_blocks` 按原表头位置列出候选行。为 `holdout_status` 等于 `required` 的区块补充独立样串。若原表与线路无法形成唯一声明，用 `review.source_issues` 记录表块原图定位及原因。当前候选无法定位时，用 `pdf_objects`、`pdf_geometry` 或 `pdf_crops` 查询局部。

预检的 `crosshatched_component_candidates` 定位带密集交叉斜线的组件大小轮廓。用原图裁区核对图例和现场对象。确认是障碍或空位时，按 `source_ref.seqnos` 在对应区域的 `module.exclude_outlines` 排除轮廓。重号阵列可用系统图明确标出的逐串组件数对照平面图，只有整组证据能够区分物理阵列时才提交设备归属。
在冻结前引用工具返回的准确定位值。PDF 框若从读图记录抄成两位小数，验收可比对同一原图定位的两位小数值，页号、图元序号和原件身份仍逐项核对。

## 查看原件和候选

通过 `view_evidence` 查看原件和候选。PDF 用 `pdf_crops` 返回原图裁区及 `source_ref`，用 `pdf_objects` 查词框和绘制序号。裁区坐标使用原页显示坐标。栅格文字从原图裁区直接读图并记录出处。CAD 用 `cad_entities` 查指定布局的文字和句柄，用 `cad_view` 查看原图对应位置。

CAD 候选用 `cad_proposal` 按句柄查看。图片返回源电缆、候选串标、端点和组件的位置，结构化数据附表格文字、桥接交点和当前提案摘要。只有原图给出唯一归属时才把摘要和已确认句柄写入 `review.cable_acceptance`。提案变化时重新取证。

用 `path` 按 `string_id` 查询线迹穿越。可加 `module_ids` 限定组件，返回沿线路程、交段长度和到组件中心的距离。用 `draft_overlay` 回看已提取组件与原图线迹。画法超出矢量提取能力时，按清单契约录入已证实部分及候选。

相邻串标有歧义时，在同一局部原图上对照两条线迹和实际文字框。CAD 文字的插入点受对齐方式影响，先核对文字框与线迹的内穿或距离，再结合相邻串的走线和逐串声明确认归属。

发现图签、设计说明或系统图互相矛盾时，将两边原图出处和所影响的结论登记在 [清单契约的未决项](manifest-format.md#unresolved) 中，经入口重放到整册拓扑。

抽查发现事前样串的预期读错时，在同一任务和目录按原图订正样串并保留回读出处。再次运行 `extract` 时继续使用首次冻结计划。看过提取结果后选出的样串按事后复查记录，即使改用输出目录也一样。覆盖报告的 `revised_expectation_ids` 记录预期已订正的样串，当前预期参加 `holdout_pass`，只有事前登记且预期原样保留的样串参加 `independent_holdout_pass`。

多个实名逆变器仍能对应同一物理组串时，使用独立于设备名的物理分组 ID。在 `review.inverter_groups` 为该物理分组分别记录各候选设备及出处。串标复核保留物理分组，省略 `inverter_id`。MPPT 声明只属于某个候选设备时，将声明和接线候选写入未决项。设备编排顺序、相同串长和组件小计用于筛选候选，设备和端口的确认要有能区分这些候选的原图证据。

重号的印刷串标和分组线色指向不同设备时，保留原文、物理路径和候选归属。若有能唯一绑定该线迹与设备的原图证据，用 `review.labels` 的 `device_ref` 或逐串接入的 `access_ref` 定位，在 `association_basis` 写清线迹如何连到实名设备，或表内哪个字段能区分两条路径。入口核对原件、页或布局、图元和证据框，并检查它与印刷串标使用不同位置。线色、同一区域和缺号可说明候选理由。证据无效或不足时保留重复串的物理标识，记录拟归属及原因。

## 扫描接入表逐行录入

先裁表块和行，逐行回读原文。把每行的值、行框 `bbox`、表块边界 `block_bbox` 和逐字段框 `cells` 写成数组。所有框都在 `pdf_display_pt` 下。MPPT 或逆变器跨行合并格可复用跨格位置，框需要与该行相交。同一原图行有多个物理串候选时用一条 `status: "unresolved"` 记录原文、描述及候选串号。

规则表格可先用 `view_evidence` 的 `pdf_table_grid`。表块请求是数组，每项给出唯一 `id`、`page`、包含外框的 `bbox` 和字段到零起始列号的 `columns`。可用 `expected_rows` 核对可见行数。合并格遮断部分横线时，用 `row_scan_x_pt` 指定一段横线连续的列区间。表线断开或检测错位时，查看叠加图，再用 `x_edges` 或 `y_edges` 指定实际边界。预览行号包含空端子行和框内可见的表头行，逐行对照原件后转录。以 `block` 和预览 `row` 定位，空端子行可填 `status: "empty"`；跨行合并格可通过 `cells` 覆盖候选框。

把逐行转录结果和返回的 `grid_id` 传给 `pdf_table_rows`。已知字段框时可直接提交 `rows`。

例如已回读的一行可填 `{"block":"table-a","row":2,"label_text":"A-01","inverter_id":"A","mppt":"MPPT1","terminal":"PV02","count":4}`。省略物理串号时，提取入口仅尝试与原图中唯一的同名串匹配。表格串号明确编码设备时，填写 `review.access_string_pattern`，用命名组 `id` 和 `inverter` 分别捕获完整串号和设备，例如 `(?P<id>(?P<inverter>[A-Z]+)-[0-9]+)`。表内设备栏与该组冲突、或原文唯一指向另一物理串时，入口保留冲突行及候选，端口留在未决证据中。

同一表行的设备栏和完整串号指向不同设备时，先录为 `unresolved`。保留印刷串号、设备栏、MPPT、端子、块数和各字段出处。该行的端口只说明表内填写了什么。确认实际接入须有能区分候选的原图证据，如主图明确接到具体端口，或另一份逐串接入声明。相同串号后缀、串长与表格顺序用于筛选候选。主图已证实的物理路径与逆变器归属继续交付。

同一原图位置只能提交一种接入判定。冲突表行保留未决；若另有原图能确认接入，确认记录的 `source_ref` 指向那条独立接入声明。主图上的串标和所属逆变器只证明物理串与设备的对应，具体 MPPT 或端子仍需对应字段的来源。

```json
[
  {
    "page": 2,
    "bbox": [40, 100, 200, 112],
    "block_bbox": [35, 75, 210, 195],
    "string_id": "S-01",
    "label_text": "S-01",
    "inverter_id": "I-01",
    "mppt": "MPPT1",
    "plan_ref": {"page": 1, "bbox": [80, 60, 100, 72]},
    "association_basis": "接线原图与表内设备、串号一致",
    "cells": {"label_text": [75, 100, 110, 112], "inverter_id": [40, 87, 75, 135],
              "mppt": [110, 87, 140, 123]}
  }
]
```

把 `pdf_table_rows` 返回的 `access` 数组提交到 `config.review.access`。入口保留行、表块和逐字段来源。每个确认端子或块数也须录入对应格的实际值和框。端口顺序、组号和块数按逐行原图证据填写。

## 原图先行的证据入口

原图先行模式下 `guided_strings` 隐藏草稿结论（`expected`），但保留原图入口：每条还带 `missing_prerequisites`（只列缺失的证据类型：`route`/`inverter`/`mppt`），调度据此在 `resolve_route`/`resolve_inverter`/`resolve_mppt` 之间分流，隐藏结论不会导致缺 MPPT 的串被误判成缺路径。`zone_ref`（接线区）、`label_ref`、`route_ref`，以及 `evidence_refs`（该串涉及的接入行/端子等原始定位）。复核时先按这些定位读原图，独立记录顺序、设备与 MPPT，再提交 `string_checks`，由 MCP 与草稿比较。轮次计划里的 `assignment` 说明每张图服务哪些串；四张图是单次调用的上限而非单串的限，证据不足的串以 `status=evidence_pending` 与 `remaining_evidence` 继续排队，取完本轮证据后再调 `advance` 取下一批，集齐后一次性提交该串的复核结论——不要假定四张图足以核验同区全部组串，也不会因为某个串需要更多图而永远排不上。

## 独立样串与验收交接

用原图选定校准串和独立样串，沿原图读取样串标签、线迹、组件顺序和各层接入。首次 `extract` 会在正式提取前生成 `holdout_plan`。用 `ordered_module_refs` 写组件原图页框或图元、CAD 布局和句柄。样串预期包含 MPPT 时，用 `access_ref` 定位逐串声明，外部图纸用已登记的 `source_id`。缺少极性证据时，整条序列允许反向。接入未知时保留 `null`。在查看试提取路径后填写的顺序以补查提交。

登记时带上当前 `scope.regions`。预检核对原图定位、同串组分是否在同页或同布局、组件是否重复，以及已声明接线区是否有样本。若已从原图确定接入表区块，在 `holdouts.access_blocks` 列出包含逐串行的原图框或完整实体句柄。预检会逐块检查是否登记了有 MPPT 证据的样串。外部资料登记时须能定位到原件文件。首次登记通过后保留原样。正式验收仍按实际提取区和已确认的接入区块检查覆盖，并比较组串顺序。有明确方向声明的线迹按记录方向验收。

子代理在提交前核对整册页范围、成员唯一归属、组件顺序及各层接入。用 `gates.independent_holdout` 验收首次提取前的预期，用 `gates.holdout` 查看全部抽查。样串登记的先后以原运行记录为准。运行 `finalize` 后交付 `result.json` 索引及其中的拓扑和报告。状态为 `completed_with_unresolved` 时，随索引说明已证实的层级和缺少的范围、样串或电气证据。委派方直接接收终态和发布索引。

`finalize` 从当前配置对应的发布快照重算门禁并校验证据定位。独立复查历史发布时调用 `read_artifact`，传 `role: audit` 和 `publication_id`。若返回 `failed`，子代理根据诊断修正本次配置或产物后重新发布，或报告确实无法修复的阻碍。审计一致时 `next_action` 为 `null`，整册证据是否充分见 `report.json` 的覆盖和门禁。
