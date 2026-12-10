# 单子代理整册提取验收

## 接口基线

入口为项目的 `pv_topology` stdio MCP。`discover` 绑定主图与参考原图。`advance` 提交配置和判断，返回 `task_revision`、`stage`、`next_action` 和 `review_work`。`view_evidence_batch` 返回原图定位和本轮最多四张图。`read_artifact` 分页读取任务证据、工作项及指定发布的审计。兼容入口 `extract`、`finalize` 和单项取证 `view_evidence` 使用同一套任务和门禁。

新任务默认 `source_first`、`observation_first` 与 `policy_version: 2`；没有 `policy_version` 的旧任务按版本 1 执行。复核采用 `page_checks`、`string_checks`、`census`、`access_checks`、`inferences` 和 `mppt_unresolved`。`work_id` 标识工作对象，`work_revision` 标识工作输入，`task_revision` 标识提交版本。现有终态为 `completed`、`completed_with_unresolved` 和 `failed`。已登记的阻塞停在 `needs_input`，没有下一执行动作。

## 首版验收口径

- 同一个子代理依次处理每份图册。每册从本次原图和参考原图开始，运行期间只开放项目 MCP。单独保存会话工具记录和正式发布索引。
- 样例基线由 `blind/` 五本原图与 `expected/relations.json` 组成，`validate_samples.py` 在运行前核对原件摘要、跨页/多布局引用，以及每类至少一个已确认关系和一个应有定位的未决关系。
- 每个页、布局和续接区有可复查的范围判断。逐串记录先于差异揭示；取证回执、原图观察、对账结果分别核对。预期答案由验收方保管，在任务终态后用于逐关系评分。
- 以原图定位和物理组串匹配预期与结果。分别统计正确确认、错误确认、有定位的未决和漏检。已证实的逆变器绑定可以独立交付；缺乏证据的 MPPT、路径或组件顺序保留缺口。关键范围缺失、原图身份变化或复算失败须阻塞发布。
- 验收 DWG 时核对原件和转换件的摘要及发布复算。单独覆盖引用页失效、超过四张图的串、不同证据来源的补查，以及较新发布缺件时的旧发布复算。
- 断线测试分别模拟提交完成、响应丢失，以及审计后的发布目录已写入、请求尚未提交时的进程退出。前者重放原回执并保持版本，后者恢复上一有效状态，再允许同一请求正常重试。

## 回归样例基线

以下样例的原图和预期在测试中独立构造。它们用于固定接口语义。单子代理验收时，测试代码和预期保留在运行环境之外。

| 类型 | 基线原图和预期 |
| --- | --- |
| 矢量 PDF | `test_source_first_freezes_native_access_sample_and_keeps_followups_separate` 使用接线页与独立接入页，确认 Q1-01 的两块组件、Q1 和 MPPT1。`test_source_first_review_hides_draft_order_and_requires_original_module_refs` 验证错序拦截与原图未声明端口。 |
| 扫描 PDF | `test_scanned_wiring_publishes_visible_members_without_series_edges` 使用扫描接线页和参考页，确认可见成员及接入证据，省略的串内路径保留未决。 |
| CAD | `cad_proposal_fixture` 同时包含 Model 和空布局。A1-01 有原图确认线迹与 MPPT1。A1-02 有候选线迹，A1-03 留存串标和线迹对应的缺口。DXF 和 DWG 转换件分别通过 stdio 核对。 |
| 混合 PDF | `test_source_first_mixed_book_keeps_unordered_members_and_inverter` 使用矢量接线、扫描接入表和参考页，验证同一个来源 ID 的跨页取证、无序成员发布和审计。 |

现有 stdio 测试按预先写好的调用序列运行。首版报告须另列单子代理实际跑通的整册、正式发布 ID 和逐关系评分。实图任务采用本次原图核定的独立预期。

本次无人运行的原图位于上层工作目录的 `acceptance/single-agent/blind/`。同目录下的 `expected/` 保存冻结的独立预期、来源摘要和评分脚本。评分以正式发布为输入，匹配组串、成员、串联边和逐串接入。PDF 组件框允许 2 个显示点的坐标差，CAD 对应以转换前样例的实体句柄和布局为准。带定位的未决和缺少已证实关系分别计数。
