---
name: pv-string-topology
description: 用 pv_topology MCP 逐页或逐布局查看 PDF、DXF 或 DWG，提取逆变器、MPPT、组串和组件关系，核对串标并交付拓扑与未决项。
---

# 光伏电气拓扑提取

每册原图使用一个 `pv_topology` 任务。所有判断以当前图纸和本任务的提取结果为依据。

1. 调用 `discover(source)` 绑定原图，取得 `task_id` 和全部页面或布局单元 `units`。
2. 用 `view_unit(task_id, unit_id)` 查看各单元。结合图名、走线和串标区分组串接线、接入表、系统图、重复图及其他页面。
3. 用 `classify_units(task_id, units)` 记录每个单元的角色和决定。接线单元填写 `decision=extract` 和 `roles=["wiring"]`，重复单元注明 `duplicate_of`。检查回执中是否还有 `unclassified` 单元。
4. 用 `extract(task_id, config)` 按单元提取。用 `by_role.wiring` 指定参数组，画法不同的单元可单独指定 `parameters`。整册提取时省略 `scope.regions`，显式区域会覆盖单元选择。
5. 用 `read_artifact(task_id, role)` 读取 `topology`、`manifest`、`labels`、`discovery`、`units`、`result` 或 `task`。核对 `unit_results`、组件归属、串序、接入关系和 `unresolved`。`done` 仅说明所选范围执行成功。

## 补充接入表和串标

在 `classify_units` 中给 `access` 单元填写表规格。PDF 使用表头坐标和标题，`cad_polyline` 使用同布局的表图层、文字层和逆变器映射。`cad_segmented` 当前不应用接入表。

PDF 路径缺少串标时，用 `read_artifact(task_id, "labels")` 读取候选框，调用 `view_unit(task_id, unit_id, bbox)` 查看裁片。用 `classify_units` 重新提交该单元的完整决定和全部 `labels: [{id,bbox,count}]`，然后在同一任务重跑 `extract`。补录标签会替换该单元的原生标签。

补录标签默认从 `id` 前缀推断 `group_id` 和 `inverter_id`，例如 `12NB1-01` 推得 `12NB1`。可以显式覆盖。交付时区分前缀推断和接入表确认的关系，缺少 MPPT 证据时留空。

跨页同名组串的组件 ID 顺序不同时，检查 `result.merge` 和 `topology.unresolved`。结合原图判断重复、续接或冲突，保留无法确认的关系。

判断依据仍然只有原图：参数按实际线色、线宽、图层和串标格式填写；无法确定的成员或接入写成 `null` 或放进清单的 `unresolved`。详细的配置字段见 README。
