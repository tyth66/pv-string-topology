# 工程事实契约、独立验证与原图取证

**自主事实已接入正式验收与关联。** Pi 主 Agent 可通过 `drawing_facts` 选择 `inventory` 读取本次调查的原件、页和布局清单，选择 `schema` 获取当前支持的 JSON Schema，选择 `validate` 检查工作区的 `facts.json`。可选 `scope` 接受图纸组串 ID 或该串的关系 ID。诊断不修改工作稿、发布状态或设备权限。

在仓库根目录运行以下命令。第一条返回原件摘要 `inventory_id` 和页面清单，后两条分别验算示例中的 R1 所属组串和整份 PDF。阻断问题返回退出码 1。检查报告列出实际检查和未检查的范围。

```bash
.venv/bin/python -m pv_topology.interfaces.facts drawing.pdf
.venv/bin/python -m pv_topology.interfaces.facts drawing.pdf facts.json --scope R1
.venv/bin/python -m pv_topology.interfaces.facts drawing.pdf facts.json
```

CLI 诊断单份 PDF。Pi 支持主图与参考图组合、PDF 页面、DXF 布局及已有 DWG 转换产物。完整检查要求整站 `access_diagram` 调查结论，可补充分逆变器结论。关系判断支持 confirmed 与 unresolved，缺口记录目标 ID、字段、原图引用、尝试、候选及停止原因。CLI 和 `validate` 只诊断，声明计算且没有可信记录时会报告 `REPLAY_REQUIRED`。Pi 用 `submit` 提交整份候选。服务端冻结原图判断，编译快照并校验五件包，关联任务从已发布的快照开始。

**电站工作区。** 单册和多册共用一个 [Pi 主 Agent](pv_agent/runtime.py)。它可以直接读原图、编程、委派子任务或调用现有引擎。唯一必须对齐的数据是提交时的整站图纸事实。服务端依据原图和可信记录验算，决定是否冻结、是否开放设备、哪些关系能发布。启动时只登记原件、转换 DWG 并列出文件、页和布局。Pi 可直接用 `drawing_facts` 全程调查，也可用 `run_engine` 生成工作稿。

**设备差异修订。** 关联任务冻结设备快照，独立回查原图并定位单条组串的差异。修订任务只读挂载同站已发布的 `/inputs/parent.json`，由 Pi 在新工作区核验原图、复跑采纳的计算并提交完整事实。`parent` 填父版本，`review` 的 `difference_basis` 说明改判依据。[修订校验](pv_topology/contracts/fact_revision.py)核对原串身份、组件成员、目标字段和原图证据。公开包的 `evidence.source_reviews[].revision` 记录父版本与本次差异，旧包保留。修订统一由事实基线产生；父版中的引擎证明绑定原任务，修订稿须移除旧 `computations` 或由当前任务重新导出。

清单中的 `main` 和 `ref1` 等别名按上传顺序分配。主 Agent、子任务和干净复跑都能读取 `/inputs/inventory.json`。PDF 页面使用 `U1`、`ref1-U1`，CAD 布局使用 `L1`、`ref1-L1`。专业工具接受这些编号。网关兼容引擎内部的 `P1` 别名，保持旧收据中的编号和摘要不变。区域 ID、实体句柄和图元序号不做替换。

### 从原图构造草稿

[工作区](pv_topology/engineering/workspace.py)的 `page.investigate(bounds, scale=2)` 返回指定范围的原图对照和竞争线索。PDF 先分析整页再筛选，保留路径、轮廓角色、排除理由和端子格。CAD 返回可定位图元及块路径。叠加图仅用于排查。正式原图观察通过 `drawing_facts view` 登记。`view_unit` 返回的清晰 PDF、完整长页分片和 CAD 原图可凭 `view_id` 复用。仅有叠加图、缺片或低清预览时不产生覆盖进度。

可以直接写 JSON，也可以用 [facts.new](pv_topology/engineering/facts.py) 的 `batch()` 批量添加证据、调查决定、对象、关系和缺口。一次批量修改失败会撤销该批。编辑后用 `last_impact` 查看受影响的对象和失效证明。通过 `adopt_program` 指明采纳程序和字段。无法从原图判定极性时保留集合，给顺序记录缺口。

`facts.gap_requirements(doc)` 只读核对缺口目标，可接受字典、稿件或路径。返回应记录的字段数 `required_count`、缺失项 `missing` 和多余或重复项 `extra`。缺失项含目标、字段、路径、原图引用和候选类型。未决串成员指向 `series` 关系 ID，未归属组件指向组件 ID，未决端子指向 `string_connections` 关系 ID。查询不会填写尝试或结论，候选合法性和证据充分性由 Worker 检查。

对已经调查且能逐串一一对应的原生 PDF，可在工作区的 `analysis.py` 调用[批量构造](pv_topology/engineering/compose.py)。下例的两个单元和调查依据仅适用于合成双页样例。

```python
from pv_topology.engineering import compose

draft = compose.from_pages(
    wiring_pages={"U1": "两条连续折线路径，端点均有正负号"},
    access_pages={"U2": "逆变器接入表逐列列出组串、MPPT 和端子"},
    program="analysis.py",
)
draft.save("facts.json")
```

程序同时写出 `computed.json`。重复标签、方向不明、接入表不完整时，该适配器拒绝猜测。仍可选用底层观测或自编算法。物理排名跨页时需唯一可接续的原生表格、连续端子和相关页证据。总图与局部重绘须有同一变换下的路径、成员及邻串支持。跨页接线须有唯一成对的原生端点标记。

### 局部验算、合并和批量修订

可将任意阶段的调查写入工作区 JSON，例如 `drafts/roof.json`。调用 `drawing_facts` 时传入 `{"action":"validate","file":"drafts/roof.json"}`，可再用 `scope` 选择一个组串或关系。返回的 `fragment` 列出未调查单元和仍需建立的关系。局部检查可揭示跨串占用、原件竞争和接线冲突，不计入整站验收进度。省略 `file` 与显式指定 `file="facts.json"` 都检查整站稿，`scope` 仍可限定检查范围。只有整站稿可进入 `review`、`replay` 和 `submit`。

[合并与修订库](pv_topology/engineering/fact_merge.py)可选。以下示例先比较两份文件，在采纳时重新读取并核对两份摘要。预览有冲突时，可按报告中的对象、证据和候选继续调查。全册覆盖由 Worker 按任务原件核实。

```python
from pv_topology.engineering import fact_merge, facts

base, addition = "facts.json", "drafts/roof.json"
preview = fact_merge.preview_merge(facts.load(base), facts.load(addition))
if preview["applicable"]:
    merged, result = fact_merge.apply_merge(
        facts.load(base), facts.load(addition),
        expected_base_digest=preview["base_digest"],
        expected_incoming_digest=preview["incoming_digest"],
    )
    merged.save("merged.json")
```

批量修改可先用 `preview_revision(draft, operations)` 查看 `field_changes`、`conflicts_added`、`conflicts_removed` 和 `proofs`，再用 `apply_revision(draft, operations, expected_digest=preview["base_digest"])` 取得修订副本。保存时原子替换目标文件。结构无效时，Pi 收到按关系、字段和原因分组的样本，完整报告含原始指针。程序证明失效后重新复跑，旧引擎证明不能改绑到另一个主体。

要比较两份普通稿件，可用 `drawing_facts` 传入 `{"action":"validate","file":"drafts/trial.json","previous":"drafts/base.json"}`。Worker 在同一套原件和规则下各自验算。`delta.support` 区分新增、丢失和转未决，删除字段不会产生支持。主体或跨页依赖不明确时，`station_fallback` 说明扩展检查范围的原因。`affected_tasks` 列出受影响的计算，试改不会改写基稿或继承验收收据。

[问题分组](pv_topology/engineering/fact_problems.py)依据同一原图位置、证明对象或竞争关系聚合。工具摘要只展示代表项，完整诊断保留原问题和证据定位。相同检查范围内的重复失败会进入调查进度。分组数下降不代表已有更多字段通过核验。

[线路几何](pv_topology/engineering/wiring_geometry.py)区分穿过轮廓、擦边和折返。当多种解释给出不同成员集合时，`diagnostics.series_geometry` 保留分歧，整串成员不能挂接。方向单独核验。无表归属通过[原图设备符号及连续串标](pv_topology/workflow/fact_ownership.py)核对，只支持所属逆变器。显式逐级接线标注可以支持设备、MPPT、端子，不能单独证明接线次序。

整站稿和局部稿读取上限为 16 MiB，普通交互读取仍为 4 MiB。工具回合保存时，最近一次通过整站结构检查的稿件可在 `pv-recovery/validated-facts.json` 找回，最近一次取得整站复核收据的稿件可在 `pv-recovery/reviewed-facts.json` 找回。两份文件都能编辑。恢复副本不会覆盖 `facts.json`，也不授予验收权限。

### CAD 原件核对

`cad.load_scene` 读取 DXF 或 DWG 对应的 DXF 转换件。三维块在当前视图中投影退化时，位置和块路径保留在 `scene.degenerate_projections` 与诊断 `degenerate_cad_projections`，不向接线和接入表核验器提供该实例。`cad_access.observe_access(scene)` 解析带原生文字和格线的接入表，`cad_wiring.observe_wiring(scene)` 返回可定位接线和未决路径。旋转组件按原生多边形判定穿越和重叠，`route.evidence["panel_outlines"]` 按成员顺序保留轮廓，`route.panels` 提供定位框。同号候选仍有竞争解释时保留未决。表格序号不能单独证明物理端子，缺少成对极性时保留无向成员。重复视口、同号异物、跨图冲突应结合图面位置和实际接线核对。

`entity_handles` 可引用本布局顶层实体的句柄。嵌套块或视口内的图元用 `scene.primitives` 中的 `occurrence_id` 指定实例，并沿用清单中的 `source_id` 和布局名。Worker 从原件重建定位，核对该实例在当前坐标系中的范围。相同块定义的子句柄不能区分多个插入位置。

### 在沙箱比较两份草稿

以下代码只需输入清单和两份工作区 JSON 文件。它把原图、叠加差异和受影响对象留在工作区，不需要启动引擎。

```python
from pv_topology.engineering import facts, workspace

page = workspace.page("U1")
before = facts.load("previous.json")
after = facts.load("facts.json")
page.compare(draft=after.to_dict(), reference=before.to_dict()).save("compare.png")
print(facts.affected(before, after))
print(facts.local_validate(after, previous=before))
```

用 `page.primitives()` 查图元，用 `page.render(bounds, scale=2)` 获取裁图。返回值的 `transform.to_pixel(point)` 和 `transform.to_source(point)` 在原件坐标与裁图像素之间转换。叠加图和本地渲染只供调查。验收引用来自 `drawing_facts view` 的原图记录。

对 PyMuPDF 页面，`wiring.observe(page)` 返回可辨识路径，`access.observe(page)` 返回表格行。可用 `after.series(key).replace_membership(...)` 或 `replace_order(...)` 编辑关系。修改使原证明失效时，编辑器移除相应计算路径。用 `facts.diff(before, after)` 检查差异，再用 `after.save("facts.json")` 保存。局部检查不会签发收据。大型诊断通过工作区文件返回，`issue_counts` 按问题代码汇总。

## 1. 输入和交付分开

旧确认与交付工具已从运行时和模型工具面删除。引擎工作稿通过 `drawing_facts` 的 `from_engine` 导出为事实草稿，和自主调查一样经 `validate / view / review / submit` 交付，正式快照统一由 [fact_snapshot.compile_facts](pv_topology/contracts/fact_snapshot.py) 编译。原引擎的 [Pi 候选入口](pv_agent/pi_booklet.py#L65) 仍生成可导出的工作稿，模型只能通过统一事实路径申请交付。

| 备选边界 | 收益 | 代价与决定 |
| --- | --- | --- |
| Agent 填写受限的 [StationSnapshot](pv_topology/contracts/snapshot.py) | 下游字段熟悉，可复用对象与关系名 | 调查中必须维护发布 UID、关系分段与汇总的一致性，空值难区分尚未调查和已查未决。只采用其领域词汇及服务端分配来源标识的做法 |
| Agent 提交一份有类型的事实文档，服务端编译快照 | 可以先确认成员、再调查串联和接入，同一关系可携带逐项证据 | 需明确到 2.0 的映射和不能表达时的处理。选用此方案 |

```mermaid
flowchart LR
    P[Pi 自主程序或原图判读] --> F[整站事实文档]
    P -->|按需调用| E[工程引擎]
    E -->|工作稿与疑点| P
    E -->|from_engine| F
    I[只读原图清单与可信记录] --> V[独立验证]
    F --> V
    V -->|问题及定位| P
    V -->|基线合格| B[冻结独立图纸版本]
    B -->|全站终验合格| S[StationSnapshot]
    S --> D[2.0 五件包]
    D --> A[设备关联与组件反查]
```

三类数据各有一个权威来源。

- **服务端输入清单**固定电站任务、原文件摘要、册、页或布局、坐标系、边界及转换来源。首次调查仅提供客观清单和原图。相同页码、相同文件名、重复图纸也有不同的来源位置。服务端签发的单元标识在恢复时保持不变。
- **Agent 候选**是对这份清单的完整事实声明。每次提交一份完整版本，可在本地任意组织程序、草稿和中间结果。首次版本无父版本，修订指向已冻结父版本并说明变更依据。子 Agent 只交成果给主 Agent。
- **验证与交付记录**由服务端生成。证据回查、独立复核、复跑、冲突、版本和验收结果都绑定到对应输入。Agent 无权写入可信记录。图纸事实、设备快照及映射继续[分别保存](ARCHITECTURE.md#2-电气映射与电站组件身份)。

## 2. P0-1　整站事实文档

解析器接受 `drawing-facts/1` 和 `drawing-facts/2`，两者共用同一套验收。用 [upgrade_facts](pv_topology/contracts/facts.py) 升级旧稿的协议标识。转换不会补写证据、顺序或缺口。版本号独立于公开下载包的 `2.0`。同一任务允许多份候选，每份使用文档内唯一的局部 ID。图上印刷编号可以重复。对象身份不取决于编号、数组位置或工作区路径。服务端负责局部 ID 到图纸 UID 的映射，跨版本的电站 `component_id` 仍由组件身份服务维护。

| 字段 | 内容与约束 |
| --- | --- |
| `schema`、`inventory_id`、`parent` | 协议、服务端冻结输入的标识、父事实版本或 null。任务与访问范围取自调用上下文 |
| `survey[]` | 每个单元仅一条。记录 `unit_id, roles, decision, basis, refs`。沿用[用途及处理值](pv_topology/contracts/units.py)，`extract` 表示提供电气事实，不要求执行名为 extract 的工具。重复页另指向主单元 |
| `evidence[]` | 局部证据 ID、单元、原图坐标框、可选 PDF 图元序号或 CAD 实体定位、观察内容。每条引用可追到唯一原图和坐标系。截图、叠加图和 OCR 文本只作辅助 |
| `objects[]` | `id, kind, refs`，类型为 module、string、inverter、mppt、terminal。有原始标注时记录 `original_code`，无标注时省略。组串可另记 `inferred_code`, `label_status`, `label_basis`；逆变器可记 `name`, `model`, `usage_status`；组件与设备均可带唯一来源单元和该坐标系下的 `polygon`。图面声明数量单独记录 |
| `relations[]` | 每条关系有 `id, kind, subject` 和下表规定的字段。每个判断绑定值、证据和依据，成员关系与相邻边可分别复核 |
| `claims[]` | `field=access_diagram`，`value` 为 `present`、`absent` 或 `pending`。整站摘要不填 `inverter_id`。分逆变器结论填写逆变器局部 ID，并引用调查证据 |
| `gaps[]` | 未决的对象或关系字段、具体缺口、候选及互斥条件、已查范围、尝试、证据与停止原因。未查项不能登记为已查未决 |
| `scripts[]` | 可选的工作区 Python 源码相对路径清单，覆盖所有采纳的入口和本地依赖。省略时归档工作区全部 `.py` 文件 |
| `computations[]` | 仅登记被采纳的计算。`source=program`（省略时的默认）记录程序归档引用、启动参数、依赖锁、输入输出和 `fact_paths`；`source=engine` 用 `proof_id` 引用服务端保存的引擎证明，同样声明所支持的 `fact_paths`。由系统保存不可变副本、环境摘要和收据 |

### 最小关系集合

| kind | subject | 允许的判断 |
| --- | --- | --- |
| `series` | 图纸组串 | `membership` 为成员集合，`order` 为完整串联序列或 null。每条已知相邻边在 `edges` 中单列端点和原图依据 |
| `string_connections` | 图纸组串 | 分别判断 `inverter`、`mppt`、`terminal`。有表或待查时还要提交 `connection_order`。确认排名需要方向和证据，未决时允许省略方向并登记缺口 |
| `mppt_inverters`、`terminal_mppts` | 图纸 MPPT 或端子 | `target` 只能指向正确类型的父对象。缺失层级保留未知 |

判断采用 `{value, status, method, refs, basis}`：`status` 为 `confirmed` 或 `unresolved`，`method` 为 `observed`、`computed` 或 `reasoned`。`unresolved` 的值为 null，候选进入对应缺口；`inferred` 编号由组串的 `inferred_code`, `label_status`, `label_basis` 保留，不把推断升级为直接观察。服务端检查证据后才能采纳。原始观察、推断编号和设备业务编号各自保留。两个相互排斥的假设可以分别试验，不能作为两个已确认目标同时提交。

每条串都必须有成员、顺序和接入判断。已知部分成员但完整集合未明时，在缺口中分别列已证实成员和待判候选。完整顺序不明时仅提交已查实的边。若 A–B 和 C–D 可见而 B–C 被遮挡，输出两段，禁止连接中间的空白。串内组件顺序、图纸组串号、逆变器接入顺序是三个独立字段。

### 单页两组件的局部验算示例

[合成 PDF 夹具](tests/test_minimal_pipeline.py#L15) 只有一页，宽 140、高 90 pt。下例是**局部验算输入**，省略接入判断时不得冻结。为便于阅读，示例清单将该页命名为 U1。它只演示原图判读，无采纳的程序产物。

```json
{
  "schema": "drawing-facts/1",
  "inventory_id": "fixture-one-page",
  "parent": null,
  "survey": [
    {"unit_id":"U1","roles":["wiring"],"decision":"extract","basis":"一条线横穿两块组件，旁注 Q1-01(2)","refs":["page"]}
  ],
  "evidence": [
    {"id":"page","unit_id":"U1","bbox":[0,0,140,90],"observation":"组件接线图"},
    {"id":"left","unit_id":"U1","bbox":[32,40,52,50],"seqnos":[0],"observation":"左侧矩形"},
    {"id":"right","unit_id":"U1","bbox":[60,40,80,50],"seqnos":[1],"observation":"右侧矩形"},
    {"id":"path","unit_id":"U1","bbox":[24,31,85,51],"seqnos":[2],"observation":"Q1-01(2)，水平线从左至右经过两个矩形"}
  ],
  "objects": [
    {"id":"M1","kind":"module","polygon":[[32,40],[52,40],[52,50],[32,50]],"refs":["left"]},
    {"id":"M2","kind":"module","polygon":[[60,40],[80,40],[80,50],[60,50]],"refs":["right"]},
    {"id":"S1","kind":"string","original_code":"Q1-01","declared_module_count":2,"refs":["path"]}
  ],
  "relations": [
    {"id":"R1","kind":"series","subject":"S1",
     "membership":{"value":["M1","M2"],"status":"confirmed","refs":["left","right","path"],"basis":"连续线路覆盖两个轮廓，与标注数量一致"},
     "order":{"value":["M1","M2"],"status":"confirmed","refs":["path"],"basis":"按线段绘制方向遍历，不推断极性"},
     "edges":[{"from":"M1","to":"M2","refs":["path"]}]}
  ],
  "claims": [],
  "gaps": [],
  "computations": []
}
```

同一份候选允许对 R1 做局部检查。全站检查必须报告 S1 缺失 `string_connections`，不能从 Q1-01 自动生成一台已确认逆变器。若清单只有 U1，主 Agent 已核查全页且没有接入图，可在 `claims` 记录该结论，给 S1 补交接入关系，将无法确认的逆变器、MPPT 和端子逐项标为 `unresolved`。对应缺口应说明已查 U1、沿线追到两端仍无接入标注、无法列出具体端子候选。此时系统可以验收独立版，仍不能据此挂接真实设备。

## 3. P0-2　一个验证器，三个检查范围

[validate](pv_topology/workflow/fact_validation.py) 接收事实文本、`context` 和可选的 `scope`。`diagnose` 可用 `previous` 比较两稿，经独立检查生成冲突差异和对象变更。Worker 从可信存储读取证据，调用 [freeze_baseline](pv_agent/fact_baseline.py) 冻结整站版本。

### 原图核验与字段统计

[原图核验器](pv_topology/workflow/fact_verification.py) 从原件读取矢量路径、极性、组件轮廓和接入表。它按印刷主体、位置和实际路径检查成员集合及相邻边。它还核对表中的逆变器、MPPT、物理端子及跳过空位后的接入顺序。相同编号的不同位置不能直接合并。组件多边形只引用所在坐标系的证据。

对光栅接入表，[独立读表](pv_topology/engineering/raster_access.py)保留各次识读、单元格范围、空闲端子及合并栏父级。整组串号前缀疑似复制时，原组和目标组必须逐行匹配 MPPT、端子和原印串号，且两组接线图都要有唯一完整的对应后缀。满足条件的接入关系标为推断，保留两处原印。

对带材料数量和填充走线的阵列，[成员核验](pv_topology/engineering/array_membership.py)要求整页轮廓数量、接入表逐串数量、走线穿过组件内部及唯一归属同时成立。走线整体偏移时，只有端点和折点存在唯一一致的[平移解](pv_topology/engineering/route_registration.py)并经原图核验才采用。数量本身不能补出缺少走线的组件。

只有两端正负号能唯一绑定时才用极性决定正向或反向。无极性且原图几何可独立追踪时，服务可在 `series.unresolved_edges` 中保留无向候选。每对都引用成员原图证据，端点按 UID 排序。出现不能区分的重复穿越时，成员可获支持，遍历仍留空。设备有效排名与串内方向分别判定。

验收摘要的 `reviewed_fields` 统计签收范围，`source_checked_fields` 扣除未核验和缺失项。已核验项还应区分确认与未决。`inferred_fields` 统计有支持的推断关系字段，`inferred_labels` 单列推断串号，`affected_strings` 统计自身关系存在未决或未核验项的组串。

每个组串检查成员、顺序、逆变器、MPPT 和端子。存在接入表或范围待查时增加接入顺序。MPPT 和端子各检查一项父级。整串遗漏也计入缺失项。标准双页样例共 16 项，省略两个接入顺序会报告 14 项支持、2 项缺失。

| 核验结果 | 交付处理 |
| --- | --- |
| `supported` | 计入 `requirements.confirmed` |
| `contradicted`、`insufficient`、`missing` | 阻止当前断言通过，返回冲突对象、原图位置和补查建议 |
| `unresolved` | 保留已调查的缺口和候选。方向未知时，已证实的成员集合仍可独立交付 |
| `not_checked` | 当前规则未能核验，单独统计。扫描图、CAD 和复杂接线不自动获得矢量路径证明 |

快照关系的 `source_checks` 由 Worker 生成。设备成员投影要求唯一关联、成员核验和反查均获支持。未核验的接入排名不参与物理排名计算。仅凭未核验的 MPPT、端子或其父级，不能推断该 MPPT 所有启用组串均已对应。旧快照不追补新的核验结论。

`context` 由服务端按任务绑定，包含输入清单、原图只读访问、证据与复跑记录、规则版本和当前权限阶段。独立阶段的预期数量和诊断信息也只能来自图纸侧，不能通过报错泄露设备统计。验证过程不调用模型，不执行 Agent 代码，不写入正式状态。需要模型判断或复跑时返回缺失项，外层收集证据后再验。开放设备、冻结、发布分别由服务层执行。

| 检查范围 | 必查条件 | 能产生的结果 |
| --- | --- | --- |
| 局部 `scope` | 指定对象或字段、依赖事实、证据、与之竞争的其他成员归属和端子占用。缺少全站索引时标出未检查项 | 仅诊断。不能产生收据或改变访问权限 |
| 整站独立基线 | 全部来源覆盖、非空且有原图支撑的拓扑、结构闭合、数量核对、已采纳计算可复跑、高风险结论有独立证据。每项未知有明确范围和依据 | 冻结不可变图纸事实。允许等待设备消歧的关系，不能将整页漏查、缺失关系行或自相矛盾的已确认项推迟处理 |
| 正式图纸交付 | 重做全站检查，核对最终选择、原图确认、未决资格、反查结果与发布投影。修订必须能说明相对父版的变化 | 签发图纸收据。无缺口为 `completed`，仅余合规未决为 `completed_with_unresolved`。关联任务仍需独立通过映射验收 |

任何阻断项都禁止该阶段提交。调查中允许多次失败，候选不合格不终止任务。主 Agent 申请结束且条件不足时返回 `incomplete`。依赖服务错误、存储失败、复跑环境不可用按执行故障处理，不生成伪造的电气缺口。

### 验证器如何查错

1. **解析和来源。** 拒绝重复键、未知类型、越权字段、非有限数、重复 ID 和悬空引用。按清单逐项比对页或布局，重复页必须指向有效原件且无环，忽略页也需理由和原图依据。空结果、全部忽略、接线页无任何调查结果都不能开放设备。程序未能解析的单元仍在清单内。
2. **证据。** 从冻结原件重查页、布局和坐标框，拒绝越界、错帧、错图元。PDF 使用显示坐标 pt，CAD 保留布局和图形单位，转换输入须可追至原文件。局部截图须能映回原图。原始像素存在、引用覆盖目标、语义足以支持结论分别检查。扫描件允许原图区域和观察记录，不能要求不存在的矢量编号。
3. **电气约束。** 反向索引全部组件和端子，已确认成员不得重复归属，未归属须有明确缺口。串联序列是完整成员集合的无重复排列，每一对相邻成员都需要本边的走线证据。核对组串、端子、MPPT、逆变器的父级一致性。接入序号限定在已知逆变器内，不能拿端子号、标号或数组位置替代。区分接入图不存在、存在和待查，待查不得启用按标号匹配。
4. **覆盖与独立核验。** 对照受信任的外部预期、设计说明、图面计数、路径与接入行，报告差异和未覆盖范围。系统按规则识别数量修订、强证据冲突后改判等高风险结论，必须绑定独立取证记录。沿用[数量修订约束](pv_agent/coverage.py)，核对原值、差异依据、独立观察值和本次原图范围。使用同一脚本重复运行、引用同一 OCR 输出或查看候选叠加图均不能证明独立。缺少独立证据时禁止采纳该改判。
5. **计算复现。** 服务端在干净沙箱内只带入登记的程序、锁定环境和获准输入，复跑后按声明路径比较规范化事实。比较成员时忽略集合排列，比较串联和接入序号时保留顺序。禁止把待验输出作为自己的输入。`source=engine` 的计算核对服务端引擎证明：任务、清单与原件摘要、引擎源码摘要、候选/产物/决定摘要、逐字段值、关系主体与证据引用绑定；提交时还会从原件、引擎源码和参数独立重算任务或候选并比对。采纳的 `computed` 判断必须有有效计算来源覆盖。复现相同错误依然可能通过此项，原图核查与电气验证必须另行通过。

   同一份事实可以混合原图观察、官方引擎与自编程序：例如组串成员由引擎证明支持，串联顺序由自编程序复跑支持，接入关系由原图观察或未决缺口保留。修改某字段或关系主体后，旧证明中对应值或身份绑定与新事实不符，校验返回 `ENGINE_PROOF_MISMATCH`、`ENGINE_PROOF_TARGET`、`REPLAY_MISMATCH` 或 `REPLAY_TARGET`；必须撤销或替换对应计算，或明确变更判断方法并提供原图依据，不能沿用旧记录证明修改后的值或归属。保留 `method=computed` 却未声明计算覆盖字段时返回 `COMPUTED_WITHOUT_PROOF`。
6. **最终确认。** 服务端从关系枚举必审字段，按当前值、依赖、证据和原图绑定确认记录。确认可来自主 Agent 的明确判断或独立复核，无需重复录入相同事实。采纳程序输出本身不能替代原图确认。复用[关系绑定](pv_topology/contracts/confirmations.py)和[完整性检查](pv_topology/contracts/integrity.py)，关系或来源改变后仅复用依赖未变的确认。旧版兼容读取不能降低新提交门槛。

确定性检查能核对图元、几何、引用和证据记录，无法仅凭一个有效坐标框判断图中符号的含义。普通语义判断由主 Agent 负责，可自行委派复核。高风险改判必须有独立来源，例如隔离会话在未看到候选和叠加图时，对同一原图单元作出的计数记录。服务端核验来源、观察范围和结论是否对应本次改判。

全册清单完整是可检查的条件，但不能证明没有漏看小区域。对图面计数、接入表、独立抽查揭示的遗漏产生具体问题。证明不足时保留未决或阻断，不生成“已验证”的空记录。

### 反馈格式与局部检查

`validate` 通过 [diagnose](pv_topology/workflow/fact_validation.py) 复用当前任务的原件观测。缓存按估算内存限制为 64 MiB，按最近使用顺序淘汰。原件、转换件、坐标、解析器或规则改变后重建。`diagnostics` 列出耗时、命中和退回全站的原因。可用 `use_cache=False` 对照。局部验算仍查跨串占用，无法确定作用域时回到全站。同一任务的复核与提交可复用原件观测，每次重新检查输入摘要、稿件、竞争关系和证明。更换计算进程后从原件重建。大型报告保留在工作区，`facts.diagnostics(report, doc=draft)` 可按根因定位对象和最小回看区域。


Pi 可用 `{"action":"validate","previous":"old.json"}` 重新验算工作区旧稿和当前 `facts.json`，可选 `scope` 同时作用于两份稿件。单份 PDF 的命令行入口为 `.venv/bin/python -m pv_topology.interfaces.facts drawing.pdf facts.json --previous old.json`。退出码由当前稿的阻断项决定。

每个问题有 `issue_id`。电气冲突按图纸清单、规则版本、问题码、目标和语义字段标识，局部与整站检查使用相同编号。数组下标只用于定位本版字段。以下是组串与 MPPT 所属逆变器不一致时的报告节选。

```json
{
  "code": "PARENT_MISMATCH",
  "severity": "blocking",
  "targets": ["S1", "MPPT1", "INV1"],
  "fields": ["/relations/1/inverter", "/relations/2/target"],
  "expected": "INV1",
  "observed": "INV2",
  "refs": ["A", "path"],
  "locations": [
    {"unit_id": "U2", "bbox": [0, 0, 200, 100]},
    {"unit_id": "U1", "bbox": [24, 31, 85, 51]}
  ]
}
```

有原图定位的阻断问题附带 `next_views`，可逐条传给 `drawing_facts` 回看，最多列出 32 个请求。证据框越界时按所在页或布局重新定位。建议本身不计入原图查看记录。大报告由 Pi 返回工作区文件路径及 `summary` 计数。

`delta` 按编号给出新增 `added`、持续 `persisting` 和本次未再出现的 `absent`。持续问题的冲突值发生变化时，`changed` 列出修改前后的期望值和观测值。改名或删除对象也可能让旧编号消失，验收仍须检查当前稿。两版未能在同一范围进入电气检查时返回 `delta.unavailable`，保留当前诊断。比较不读取历史报告，不签发收据。见 [Pi 回查冲突后交付测试](tests/test_pi_http.py) 的 `test_pi_rechecks_conflict_views_before_delivery`。

`blocking` 表示必须修复或补证，`unresolved` 表示系统认可的证据缺口，`warning` 仅供调查。Agent 可请求保留未决，但不能指定严重性。正式未决需符合对应领域规则、有实际尝试和定位、列明所有仍可行的候选或说明为何无法列出，且不影响其他已确认关系的唯一性。未知问题类型默认不能延期。

### 在独立沙箱中复跑被采纳的计算

探索时可调用 `drawing_facts` 的 `{"action":"compare","left":"trial.json","right":"computed.json"}`，直接比较工作区两份以事实路径为键的 JSON。返回相同项数 `unchanged`、仅左侧有的 `removed`、仅右侧有的 `added` 和带左右值的 `changed`。无需 `facts.json` 或引擎工作稿。比较只提供差异，不判断正确性、不签发验收记录。

假设上例 R1 的成员和顺序由程序算出，采纳后可在 `facts.json` 顶层登记以下字段，再调用 `{"action":"replay"}`。

```json
{
  "scripts": ["chosen/route.py", "chosen/panels.py"],
  "computations": [{
    "id": "calc", "archive": "scripts", "lock": "sandbox",
    "argv": ["python", "chosen/route.py"],
    "inputs": ["drawing.pdf"], "outputs": ["computed.json"],
    "fact_paths": ["/relations/R1/membership", "/relations/R1/order"]
  }]
}
```

每项计算独占一个新沙箱，恢复同一份源码并保留目录结构。声明 `scripts` 时只归档清单中的文件，清单须非空、无重复且包含每个入口。每份源码上限 4 MiB，源码合计和压缩归档各上限 64 MiB。漏列入口返回 `INVALID_SCRIPT_SELECTION`，列出的文件不可读时返回 `REPLAY_SCRIPT_UNAVAILABLE` 和路径，保留调查工作区。省略清单时沿用工作区全部 Python 源码，包含未采用的实验脚本。

每项计算只写一个根目录输出 JSON，文件名不能是 `facts.json`。`inputs` 按主图在前、参考图按源 ID 排序列出 `inventory.files` 的全部文件名。干净沙箱只注入本任务的原件和程序，单 PDF 路径为 `/inputs/drawing.pdf`。输出是以声明路径为键的 JSON 对象。上述程序可输出如下值。

```json
{"/relations/R1/membership": ["M2", "M1"], "/relations/R1/order": ["M1", "M2"]}
```

比较和复跑使用同一套字段规则。路径中间一段是对象、关系或证据的局部 ID，按 JSON Pointer 转义。判断字段比较其 `value`。成员集合及图元序号允许换序，串联顺序、接入位置、几何顶点必须一致。`edges` 比较有向端点对的集合。独立复跑时，输出字段缺失或多余返回 `REPLAY_FIELDS`，值不符返回 `REPLAY_MISMATCH` 并列出路径、期望和观察值。

对组串归属、边及接入判断，程序可以输出裸值或 `{"value": ..., "identity": ...}`。Worker 必须能从原图独立建立身份。路径身份包括 `unit_id`、`code`、`seqnos` 和按组件 ID 索引的 `outlines`。表格身份包括页、行框、组串、逆变器、MPPT 和端子。无法定位时返回 `REPLAY_LOCATION_REQUIRED`，身份不一致返回 `REPLAY_TARGET`。重新执行脚本不能为换绑的主体背书。

若普通观察器找不到程序发现的路径，输出项可以同时提供 `value`、`identity` 和非空的 `hints`。支持的定位类型为 `text`、`segment`、`curve`、`outline`、`junction`、`terminal` 和 `continuation`。字段格式见[程序输出校验](pv_topology/contracts/facts.py)和[分段路径样例](tests/test_p3_hints.py)。[核验器](pv_topology/workflow/fact_hints.py)重读原生 PDF，核对邻近分叉、原始序号、轮廓、主体和方向。仅提供截图、OCR 或 CAD 猜测不能据此获得确认。当前规则为 `drawing-facts/station-5`，旧发布快照仍可读取，旧收据不能作为本轮核验凭据。

全站 `review` 通过后，响应中的 `submission` 可直接作为下一次 `drawing_facts` 的参数。超长报告也保留这个对象。提交会重新核对收据和当前稿，不接受局部作用域或其他多余参数。

程序通过后，工作进程将归档与计算记录保存在可信目录 `fact-replays/<replay_id>/`；引擎导出证明保存在 `engine-proofs/<proof_id>.json`，绑定任务、清单、输入摘要、引擎源码摘要、候选依赖、关系身份与证据引用、派生字段及候选参数快照。本地冻结时核对任务、原件、事实、规则及归档摘要，从原件和引擎源码独立重算并比对证明字段，另存一份到基线目录。清理工作区后可用 [replay_archive](pv_agent/fact_replay.py) 重新执行，归档中的 `engine-<proof_id>.json` 会一并加载校验。环境比对涵盖镜像配置名、引擎源码摘要、Python 版本、机器架构和包版本，不会自动安装缺失依赖。复跑只能证明计算可重现，原图判断仍由独立的检查负责。

### P0-3 原图取证与独立计数

| `drawing_facts` 操作 | 输入与返回 |
| --- | --- |
| `view` | 提供 `unit_id`、可选的 `bbox` 和 `scale`。工作进程直接从原件渲染 PNG，返回图片、`view_id`、实际比例、尺寸、图像摘要与 `can_cite`。PDF 使用旋转后左上角为原点的 pt 坐标。CAD 按布局坐标框裁图，使用原始绘图单位，放大时缩小 `bbox` |
| `coverage` | 无需 `facts.json`。查询本任务已返回的可引用原图，`next_views` 最多列出 32 个补查请求，可直接逐条传给 `drawing_facts`。补查后可重新查询。只有全册覆盖时才返回 `coverage_id` |
| `survey` | 只传 `action`。按当前缺口分批查看 PDF 原图，每次最多 32 幅，每批最多 8 幅。收齐对应观察才登记整批，后续从缺口继续。CAD 布局用 `view`。此操作不签发审阅收据或独立计数证明 |
| `review` | 用 `coverage_id` 选择当前全部可引用视图，或用 `view_ids` 显式选取。补看原图后使用最后返回的覆盖编号，缺少时调用 `coverage`。提供验算返回的 `facts_digest` 和本次原图判断 `basis`。有采纳的程序计算时必须带本次 `replay_id`。通过后生成 `review_id`。数量改判另需 `difference_basis` 和 `independent_review_id` |
| `submit` | 提供 `review_id`，有采纳的程序计算时还须提供 `replay_id`。始终读取完整 `facts.json`，禁止指定 `scope`。通过时返回 `accepted` 版本，发布仍由 Worker 完成 |
| `from_engine` | 仅传可选的 `candidate_id`。导出独立 `drafts/engine-*.json`（`drawing-facts/1`），返回文件路径、数量摘要、转换问题、按主要证据页统计的对象、推断串号和推断关系样例。保留现有 `facts.json`。正式验收仍需核验与重算。Python 入口为 [export_engine_facts](pv_topology/workflow/engine_facts.py) |

整站 `validate` 的 `source_coverage` 提前列出未覆盖单元数与两条取景示例，不签发复核收据。用 `{"action":"view","unit_id":"U4","next_missing":true}` 可直接读取指定页的首个缺口，无需抄写小数坐标。CAD 布局的文字锚点全部挤在不足一个像素内时，`text_cluster_bbox` 标出仍需放大的范围。

每一页或布局均需原图覆盖。可以提交整页或用多张相邻裁图覆盖。PDF 在渲染前按像素边界控制在 400 万像素内。Pi 保留原图工具返回的 PNG，不再二次缩放。实际比例小于每 pt 1 像素的缩略图只用于定位，返回可补查的裁图参数。视图不足时按实际漏查区域和证据框返回 `INCOMPLETE_PAGE_VIEW`、`EVIDENCE_NOT_VIEWED`。工作进程在沙箱外保存视图及观察记录。复核与提交时，Worker 核对输入、裁图参数、图像摘要、任务、事实版本和计数记录。同一次调查中可以复用原件渲染元数据，换进程后从原件重建。记录可证明工具返回过哪些图像，图中符号的含义仍由 Agent 判读。

若组串总数偏离图纸侧的外部预期或已登记数量，使用现有 `independent_review` 返回的独立观察编号。该工具可直接使用清单编号，例如主 PDF 的 `U1`。系统按原文件、页码或布局核对来源。复核必须覆盖所有非重复接线页。沿用已改判的登记值时也要回查最近一次实际改判的独立证据。没有独立计数、计数不符或只查看无关页均不能支持改判。计算复跑和原图观察可分别完成，冻结时两者各自受检。

## 4. 冻结、修订和正式投影

**已实现的权限边界。** 原图查看、复跑记录和引擎证明由 Worker 保存在任务目录的 `facts/` 下。提交时重新读取所有注册原件，核对文件摘要、DWG 转换件、取证范围、复跑结果和引擎证明。服务把首版事实与收据保存到 `facts/baseline.json`，再按现有任务所有权和恢复点事务登记发布版本。内存结果丢失时从原件和凭据重建，核对 `accepted.json`。多册共用一个整站收据，未覆盖的页和布局会阻断提交。

工作区清理后，`published/<version>/private/<review_id>/` 保留基线、引擎证明及有计算时的程序和复跑记录。公开 `evidence.source_reviews` 只含复核摘要、依据及归档清单。读取快照会核对归档，缺件会阻断关联。设备数据只对已核对图纸发布版本的关联任务开放。仅有 `review_id` 或本地冻结文件没有访问权限。

**后续修订设计。** 新任务的主 Agent、子 Agent 和复跑沙箱都不能接触设备文件、设备派生统计或历史站点答案。服务可提前获取快照并隔离保存。只有服务端全站验算通过并持久化基线收据，关联任务才开放设备快照。仅图纸任务直接进入图纸终验。设备开放后，同一会话的后续提交只能是修订，不能通过删除工作文件或重启 Worker 再声称独立。

基线收据绑定任务、输入摘要、规范化事实摘要、关联的证据与计算摘要、规则版本和父版本。相同提交重试返回同一收据。提交时重新核对当前任务所有权、父版本和输入，拒绝过期写入。服务保留可重建事实和证据的不可变副本，沙箱清理后仍可审计。图纸修订另存新版本，逐项标出依据及是否使用设备线索，设备更新可只重新计算映射。

事实摘要在严格解析后计算。按稳定标识排列对象、关系和证据，成员集合及引用集合排序，保留串联顺序、方向、几何顶点和接入序号。规范化规则由当前协议实现定义，摘要绑定于计算时的内容。局部检查报告不能升级为收据，冻结和交付都要针对待提交的不可变内容执行相应的整站验证。

**正式投影只有一个出口。** 由服务将验收通过的图纸事实编译至 `StationSnapshot`，沿用 [五件包](pv_topology/contracts/bundle.py) 的 manifest、topology、evidence、issues、report。`compile_facts` 在投影前核对收据的 `inventory_id`、规则版本和 `facts_digest`；完整验收收据仍由 Worker 的独立重验签发。内部基线不挂到公开结果，也不新增第六份下载文件。

| 输入 | 输出规则 |
| --- | --- |
| 单元、证据、对象 | 服务端生成站内 UID、唯一展示码和原图引用，保留原始标注和局部坐标。跨册实体合并需可追溯依据，禁止只按同名合并 |
| 成员、串联、相邻边 | 输出 `module_uids`、`ordered_module_uids` 或 `confirmed_segments`，反查覆盖及边证据从核验结果派生。未确认归属不得投影为真实设备组件 |
| 接入与父级 | 沿用四类电气关系和[接入顺序约束](pv_topology/contracts/access_order.py)。关系目标的 2.0 状态只接受 confirmed 或 unresolved。推断若缺少足以唯一确认的依据，保留候选和未决，推断依据留在确认与事实记录。禁止通用地把 inferred 提升成 confirmed |
| 判断与缺口 | 按真实的原图复核生成确认记录，未决绑定到具体对象、字段和证据。服务端重算数量、覆盖、反查、质量与版本，保留原图事实与判断之间的差异 |
| 设备差异 | 快照中保留图纸观察。设备优先级、有效排名、空闲排除、等价组和数量差异交给[关联契约](pv_topology/contracts/association.py)校验。只有原图重新调查能改变图纸值 |

发布前重新读取生成的包，核对来源、关系、统计、未决和关联输入。恢复时只从冻结事实及可信记录重建并核对版本；旧模型确认批次与旧引擎验收状态机不再参与交付。

## 5. 实现边界和第一批验收

领域层提供契约和验证两个入口。现有 Worker、存储、沙箱和发布事务继续服务正式交付。

| 位置 | 职责 |
| --- | --- |
| [事实契约](pv_topology/contracts/facts.py) | 类型、严格解析和摘要规范化。声明不依赖 Pi、任务目录或提取计划 |
| [独立验算](pv_topology/workflow/fact_validation.py) | [图纸清单](pv_topology/workflow/fact_inventory.py)、原图定位、约束检查和结构化问题。由 Pi 和 [CLI](pv_topology/interfaces/facts.py) 共用 |
| [复跑执行](pv_agent/fact_replay.py)、[事实比对](pv_topology/workflow/fact_replay.py)、[归档](pv_topology/workspace/fact_replay.py) | 沙箱执行与领域校验分离。见[复跑回归](tests/test_fact_replay.py)及 [Pi HTTP 实验选择和清理后复跑](tests/test_pi_http.py) 的 `test_pi_selects_experiment_and_replays_after_cleanup`。配置 `PV_TEST_PI_SANDBOX_DOMAIN`、`PV_SANDBOX_KEY` 和 `PV_SANDBOX_IMAGE` 后可运行真实隔离测试 |
| [原图核对](pv_topology/workflow/fact_sources.py)、[观察记录](pv_topology/workspace/fact_sources.py)、[独立计数](pv_agent/coverage.py) | 按实际返图校验覆盖和计数改判，见[取证回归](tests/test_fact_sources.py) |
| [冻结与恢复](pv_agent/fact_baseline.py) | 从原始候选重做完整图纸检查，核对观察记录和任务绑定，独占写入可信目录。见[无引擎回归](tests/test_drawing_facts.py) |
| [station.py](pv_topology/contracts/station.py) 与 [snapshot.py](pv_topology/contracts/snapshot.py) | 复用领域结构，提取共用快照构造和校验。现有 `compile_station` 依赖引擎 manifest 和工作稿，不能直接当自主事实入口 |
| [Pi 工具](pv_agent/pi_booklet.py)、[验收](pv_agent/delivery.py)与 [Worker](pv_service/worker.py) | 读候选文件、解析可信来源、协调复跑、签发收据、保存版本和管理设备可见性。工具只返回摘要和完整报告位置 |
| [工程库](pv_topology/engineering/)与[原图核验器](pv_topology/workflow/fact_verification.py) | 共享几何与表格读取。验收从原件建立判断，程序复跑与引擎证明分别校验来源 |

### 已覆盖的交付路径

- [无引擎验算](tests/test_drawing_facts.py)覆盖一页一串、缺口、越界证据、重复成员和接入冲突。
- [交付回归](tests/test_fact_delivery.py)覆盖双页接入表、PDF 和 DXF 联查、跨册同号、证据篡改与空闲端口排除。接入次序必须引用接入图。CAD 实体定位用 `entity_handles`，逐个核对布局和包围框。
- [Pi HTTP 回归](tests/test_pi_http.py)使用模拟模型与设备响应。单册和跨册样例禁用候选检测和后台试算。[反向排列回归](tests/test_station_agent.py)将接入表放在第一册，漏看第二册时不能取得复核凭据。丢弃内存结果后检查收据恢复、五件包下载、设备关联和组件反查。删除测试基线后再次读取快照必须失败。

**多册边界。** 所有图册共用一个事实草稿和一次整站验收。跨页合并需要能对齐的原图证据。仅有同号、相似布局或一致数量时，保留候选。

### 建设与验收顺序

| 顺序 | 工程目标 | 验收证据 |
| --- | --- | --- |
| 1 | 已实现[客观清单与按需引擎](pv_agent/gateway.py)。分类、规划和提取由 Pi 按需调用 | 合成双页图纸从 HTTP 上传到发布，未请求引擎时调用次数为零。主动调用时能复用引擎结果，两条路径遵守相同的事实约束 |
| 2 | [整站入口](pv_agent/runtime.py)已向一个主 Pi 提供所有图册，由它决定跨册联查和委派范围 | 将接线图和接入表分放两册。主 Pi 能跨册提交，漏查任一页时拒绝冻结。子任务只能提交调查成果 |
| 3 | [Worker](pv_service/worker.py) 在 Pi 完成工具回合后提交预算和恢复点，再上报进度 | 两个 Worker 并行处理不同电站。调查中断后换 Worker 恢复程序、证据和预算，原 Worker 的迟到提交被拒绝，同一版本只发布一次 |
| 4 | [关联复核与修订](tests/test_pi_http.py)使用冻结拓扑，按设备差异回查原图并提交新版本 | 模拟设备差异，核对冻结前不可读、修订保留父版本和独立依据。仅设备变化时能复用原拓扑重新匹配 |
| 5 | 最后执行[真实电站冷启动验收](ARCHITECTURE.md#整站冷启动评估标注) | 使用陌生图册和真实模型，独立标注留在工作区外。核对全册覆盖、组件几何、逐串成员、接入、设备挂接和未决，单列耗时与用量 |

### 事实契约回归场景

| 输入变化或故障 | 必须观察到的结果 |
| --- | --- |
| 漏一页、重复页互指、全站无有效拓扑 | 对应的覆盖问题，设备仍不可读 |
| 原图换版、证据框落在图外、图元属于另一页 | 证据无效，即使重新计算文件摘要也不能通过 |
| 两串争用同一组件或端子、串内有重复成员、端子父级矛盾 | 局部与全站检查指向同一冲突双方 |
| A–B、C–D 有证据，B–C 无证据 | 完整顺序被拒绝，正确声明缺口后保留两段 |
| 接线图第 13 条标为 S14，设备 4 号串停用 | 保留原标号和接入位置，按全机启用排名核验。设备 4 号无挂接 |
| 用同一程序复跑替代数量修订独立证据 | 复跑可通过，改判仍阻断 |
| 颠倒对象数组、成员集合或串联序列 | 前两者不改变语义，改变串联序列使旧顺序确认失效 |
| 仅修改设备快照，或让过期 Worker 再次提交 | 前者复用冻结图纸，后者不能覆盖收据或发布版本 |

**验收依据与限制。** 在本次设计核对中，利用 [单串测试夹具](tests/test_agent_delivery.py#L56)生成有确认记录的快照。清空已确认顺序后重新生成五件包，现有读取器拒绝。单独将第一条证据的坐标框改到页外并重新生成包，或单独去掉 `evidence.model_confirmation` 后重建，读取器均可读回。这说明包读取只能承担其已有的完整性职责，不能代替原图复核与提交权限检查。表中列出持续回归目标，真实图纸质量另行评估。
