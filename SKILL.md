---
name: pv-string-topology
description: 从本次提供的 PDF 图册、DXF、DWG 或位图提取整册光伏电气拓扑，交付逆变器、MPPT、组串、组件关系和原图证据。保留逐串未决及审计结果。
---

# 光伏电气拓扑提取

委派项目的 `pv_topology` 子代理，仅使用同名 MCP 独立处理本次原图。服务端为每册保存一份任务配置和独占输出目录。委派方接收终态和正式产物。MCP 不可用时报告连接问题。

先调用 `discover`，再使用 `advance` 推进同一任务。首个 `advance` 在 `config.review.whole_book` 提交 `guided: true, source_first: true`，可同时提交首批页或布局决定。根据 `review_work`、`next_action` 和诊断继续。用 `read_artifact` 查报告，用 `view_evidence_batch` 或 `view_evidence` 看原图。字段见 [MCP 工作流](references/mcp-workflow.md)。

## 1. 盘点整册

调用 `discover(source, reference_sources)`，保留返回的 `task_id`。

打开 `discovery`、缩略图和 `scope_template`，通览每页或布局。结合目录、图签、续页及实际线迹确认所有接线区。扫描页和无文字页看原图。真实逐串线迹区记为 `extract`，接入表、系统图或只有串标和组件布置的区域记为 `reference`，重复视图及其他区域记录排除依据。核对接入资料的项目、版本和阵列。PDF 裁框外也要有决定。

在 `review.whole_book.pages` 登记主图及参考件每个原页或布局的原图定位与理由。分别列出实际接线区 `wiring`、接入表 `access` 和续页目标 `continuations`。接线区引用须能覆盖该区组串的实际线迹，且落在 `scope.regions` 的提取范围内。对照 `whole_book_review.missing_pages` 和诊断清完范围缺口。

提交首次范围后，按 `whole_book_review.guided_pages` 再打开全页或全布局，检查框外、排除区和续页。先读原图再对照第一次清单。零候选的页照样核对。逐项提交 `page_checks`，三类区域都显式列出。两轮存在差异时定位原图，修订范围及第一次登记，再按新修订号回查。用同一批取证覆盖相互关联的页和表。

## 2. 提取整册草稿

调用 `advance(task_id, config)`，在 `config` 提交范围、画法参数和独立样串。通过 `read_artifact(role="mcp_workflow")` 查看整册复核的字段示例。

在 `scope.regions` 登记页、布局、裁框和原图证据，为每个提取区指定画法参数组。同种画法共用一组。矢量 PDF 默认使用 `pdf`，CAD 需选择画法。调整裁框时同步登记框外决定。入口核对整册范围并复用未改区域的量测。

从原图独立读取每个提取区和适用接入区块的样串。每条登记 `string_id`、`label_ref`、`route_ref`、有序组件定位、`inverter_id` 和 `mppt`。接入未知的字段填 `null`。参与定参的串单独登记。未用组串定参时提交 `calibration_string_ids: []`。工具在打开正式路径前校验并冻结独立样串。

派生字段沿用 MCP 返回的精确引用。原生接入表在 `preflight_report.access_blocks` 中以 `source_ref` 标识表块，用它填 `holdouts.access_blocks`。从其 `candidate_rows[].source_ref` 引用已核对的原表串号行，用它填样串的 `access_ref`。写回人工接入声明时，`plan_ref` 用主图串标的原定位，`source_ref` 用接入表原行的定位。冻结后保持 `holdouts.samples` 和 `access_blocks`，异议先回查原图，确需订正时把单条新预期及理由提交为 `holdouts.followups`。

返回 `needs_input` 时，按 `next_action.fields` 和诊断补齐。通过 `preflight_report` 查看范围、量测候选、原图定位和留样缺口。需要判读描边串标时，根据本次图谱提交 `review.glyph_map`。补齐后再次调用 `extract`。全册草稿就绪时返回 `needs_review`。

校准先看组件轮廓，再看串标是否读全，最后沿原图核对线迹和串标绑定。用 `calibration_feedback` 定位拒绝的字段，用 `preflight_report` 的阶段摘要和同裁框对比检查试调结果。重复拒绝或计数没有解释力时，先量取新的原图局部证据。每次保留已核实的参数，仅改当前证据支持的字段。详见 [MCP 工作流的 PDF 校准](references/mcp-workflow.md#pdf-校准)。

通过 `read_artifact` 按需读取 `task_contract`、`vector_workflow`、`agent_review` 和 `manifest_format`。

## 3. 批量修订并发布

调用 `advance(task_id, config)`，按需在 `config.review` 内提交批量修订。

变更范围或画法参数后，返回 `extract` 重新生成整册草稿。手工提取可在发布时补订 `extraction.manifest`。样串预期订正按事后抽查记录。

用 `whole_book_strings` 读取逐串草稿。对每个接线区重新从原图清点物理串，提交 `census`，回查原图独有或草稿独有的串。对每个接入表提交 `access_checks`。用 `review_queue` 集中处理冲突，用 `coverage` 检查留样。

按 `guided_strings` 的区域批次读原图。沿串标和实际线路记录有序原图组件定位、逆变器、MPPT 和出处，提交 `string_checks` 让 MCP 对照草稿。PDF 可用按线路独立读取的组件内部点。候选线迹顶点和独立轮廓可以分开读取，局部交叉和归属差异回查原图。共享表格一次取证，按实际关联逐串写入。重跑后重核 `stale` 和有差异的串，已核对且证据未变的串自动沿用。

MPPT 已直接确认时沿用原图声明。能由本册原图唯一确定时，提交全部候选、每条约束允许的候选及可回查证据。复核原图条件和拟排除候选，MCP 对约束求交并记录排除链。尚有多解或缺证时提交 `mppt_unresolved`，保留原文、候选、证据和原因。范围、组串归属、顺序或逆变器未核实则继续回查，耗尽本册证据后保留实际阻塞。

扫描单线图只画出部分组件时，逐串核对可见成员、原图线迹和设备归属。保留省略组件及完整串联顺序的未决，按 `completed_with_unresolved` 交付。

`advance` 会自动执行确定性检查、重跑和发布审计。以 `result.json` 索引交付 `topology.json` 和 `report.json`。终态为 `completed` 或 `completed_with_unresolved`。随后用该次 `publication_id` 调一次 `read_artifact(role="audit", brief=true)` 复算。详情用 `read_artifact(role="report", section=...)` 分页查看。

本册证据用尽且发布门禁仍阻塞时，在 `review.whole_book.blocker` 记录已查的原图出处、仍缺的证据和受影响组串。保存返回的结果索引，交付阻塞原因。原图回查和发布由本任务的同一个子代理完成。
