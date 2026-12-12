---
name: pv-string-topology
description: 从 PDF 图册、DXF 或 DWG 一次性提取光伏电气拓扑（逆变器、MPPT、组串、组件），只保留 discover → extract → read_artifact 的基础流程。
---

# 光伏电气拓扑提取（精简版）

同一个 MCP 任务完成绑定、提取和读取，没有阶段推进、门禁、复核或审计。

1. `discover(source)`：绑定原图，拿到 `task_id`、页/布局盘点与 `units`（每页/每布局一个单元）。
2. `view_unit(task_id, unit_id)`：直接看图；`classify_units(task_id, units)` 记录需要/补充/重复/无用与角色。
3. `extract(task_id, config)`：省略 `scope.regions` 时按 `units.json` 只提 `decision=extract` 且含 `wiring` 的单元；`by_role.wiring` 给参数组；显式 `scope.regions` 仍完全优先。服务端提取、编译并写入 `result/topology.json`。

`access` 单元可在 `classify_units` 里带 `access` 表规格（PDF 的表头坐标/标题，CAD 的表图层/文字层/逆变器映射），提取时自动并入。

不同页画法不同时，在 `classify_units` 里给每个 wiring 单元 `parameters` 指定自己的参数组；无原生串标的单元可带 `labels: [{id,bbox,count}]`。`extract` 逐单元执行，失败单元只记入 `unit_results`/`unresolved`，不中断其他单元。

`extract` 会把无标签路由写进 `result/label_candidates.json`；`read_artifact(task,"labels")` 读取后用 `view_unit(task, unit, bbox)` 看裁片，再在 `classify_units` 里补 `labels`，重跑 `extract`。

manual 标签默认从 `id` 前缀推导 `group_id`/`inverter_id`（`12NB1-01` → `12NB1`），可在标签里显式覆盖；MPPT 仍由接入表决定，没有接入表就留空。

多个 wiring 单元的同一串标：相同顺序去重；模块集合不相交或有交集但不相同会重命名为 `ID@n`，并在 `result.json` 的 `merge` 与 `unresolved` 中标记，不自动拼接续接顺序。
4. `read_artifact(task_id, role)`：读取 `topology`、`manifest`、`discovery`、`units`、`result` 或 `task`。

判断依据仍然只有原图：参数按实际线色、线宽、图层和串标格式填写；无法确定的成员或接入写成 `null` 或放进清单的 `unresolved`。详细的配置字段见 README。
