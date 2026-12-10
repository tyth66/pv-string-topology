---
name: pv-string-topology
description: 从本次提供的 PDF 图册、DXF、DWG 或位图提取整册光伏电气拓扑，交付逆变器、MPPT、组串、组件关系和原图证据。保留逐串未决及审计结果。工作流由 MCP 服务的工具描述与 next_action / review_work 阶段响应自带，本文件只做参考导航。
---

# 光伏电气拓扑提取

委派项目的 `pv_topology` 子代理，仅使用同名 MCP 独立处理本次原图。服务端为每册保存一份任务配置和独占输出目录。委派方接收终态和正式产物。MCP 不可用时报告连接问题。

流程不写在这里：常规路径是 `discover` → `advance` → `view_evidence_batch` → `read_artifact`（`extract`/`finalize` 仅为兼容与调试入口），`advance` 的推进方式、`next_action.fields` 要补的字段、`review_work` 的批次顺序、发布门禁与拦截码都由 MCP 服务的 instructions、工具描述和阶段响应给出。诊断里出现 `guide` 字段时，用 `read_artifact(role=<guide>)` 读对应参考。

## 参考导航

| role | 内容 | 什么时候读 |
|---|---|---|
| `calibration` | PDF 三种线迹编码、字形与串标读法、CAD 两种画法、扫描件轮廓，以及当前图纸的校准与交接方法 | 选择 `extraction.parameters` 前；出现 `review_calibration` 或候选数量异常时 |
| `review_rules` | 冲突处理、留样与边界证据、扫描接入表逐行录入、独立样串验收交接 | 出现 `whole_book_scope` / `whole_book_recheck` / `review_holdouts` 时 |
| `manifest_rules` | 手工清单的语义约定（声明数与追踪数冲突怎么记、重号怎么消歧、未决怎么写） | 用 `manual_pdf` / `manual_image` 交付，或需要手工修订证据时 |
| `fields` | 任务字段与状态语义的完整定义 | 需要确认某个字段的完整含义时 |
| `workflow` | MCP 调用示例与整册复核字段示例 | 需要照抄提交形态时 |
| `io_schema` | 公开 task / result / topology / report / coverage 的 JSON Schema | 对接下游消费者时 |

原图判定优先于任何文档：字段与记录的取值都必须来自 `view_evidence` / `view_evidence_batch` 返回的原图定位。

逐页确认提取、参考、排除和续接关系。按区域选择矢量、扫描或 CAD 的原图证据，给接线与接入的判断各留定位。先提交从原图认出的串标、路径、成员顺序、逆变器和 MPPT，再查 MCP 给出的差异。路径或顺序欠缺时只记录已证实成员及已查位置。复核答复以 MCP 的正式发布索引为准。
