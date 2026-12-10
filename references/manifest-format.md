# 提取清单契约

## 提取清单 JSON

分别填写 `source`、`inventory`、`labels`、`routes` 和 `unresolved`。以下示例含两块组件和一串。

```json
{
  "schema_version": "1.0",
  "source": {
    "sha256": "原图的 SHA-256",
    "name": "drawing.png",
    "coordinate_frame": "image_px",
    "image_size_px": [200, 100],
    "geometry_completeness": "complete",
    "label_completeness": "complete",
    "geometry_evidence": "第1页区域内有两个闭合组件轮廓",
    "label_evidence": "第1页区域内有一个完整串标"
  },
  "inventory": {
    "type": "grid",
    "row_bounds": [[10, 90]],
    "column_bounds": [[10, 90], [100, 180]],
    "occupied_runs": [[1, 1, 2]]
  },
  "labels": [
    {"string_id": "A-01", "group_id": "A", "declared_module_count": 2, "label_text": "A-01(2)", "evidence": "第1页第一行上方串标"}
  ],
  "routes": [
    {"string_id": "A-01", "status": "traced", "row_runs": [[1, 1, 2]], "direction_basis": "canonical", "trace_evidence": ["第1页第一行两个端点和连续线段"]}
  ],
  "unresolved": []
}
```

### source

- `name`: 源文件或源页标识；`coordinate_frame`: `image_px`（x右、y下），或 `drawing_xy`（绘图x右、y上，单位另记）。`image_size_px` 可选，若提供则检查像素边界。CAD坐标可添加 `units` 等描述，不自动变换。
- `geometry_completeness`, `label_completeness`: `complete` / `partial` / `unknown`，指源图范围而非全站。`geometry_evidence`, `label_evidence`: 独立的观察依据。
- 记录原图 `sha256`、页号或布局、提取区域和坐标变换。CAD 转换件另记工具、版本、告警及转换件标识。图纸版本和裁切范围应能回到这份原图。
- `diagnostics` 保存工具对原件的诊断，例如 DXF 审计信息 `[{"kind":"dxf_audit","message":"..."}]`。诊断进入报告的 `validation.source_diagnostics` 和 `coverage.source_diagnostic_count`。确认影响提取时，另写 `unresolved`。
- `inverter_groups` 保存实名逆变器与分组的对应，格式为 `[{"group_id":"01","inverter_id":"1#","source_refs":[{"layout":"Model","layer":"逆变器标注","entity_handles":["A1"]}]}]`。PDF 引用使用页号、`pdf_display_pt` 和 `bbox`。CAD 接入表的组号不会自动当作设备号：在 `extraction.access.inverter_groups` 或 `review.inverter_groups` 中显式映射，未映射时保留接入候选而不确认逆变器。同一组存在互斥设备证据时分别保留，编译器保留候选。
- `mppt_inventory` 保存原图实际标出的 MPPT，格式为 `[{"inverter_id":"1#","mppt":"MPPT1","source_ref":{"layout":"Model","entity_handles":["A1","B2"]}}]`。设备规格中的 MPPT 总路数不能替代有标识的端口和逐串关系。

### inventory

两种互斥形式：

- `type: grid` 用于单个规则网格。`row_bounds`、`column_bounds` 按编号沿轴单调排列，每个区间为 `[min,max]`，允许间隙。`occupied_runs` 每项为 `[row,column_start,column_end]`，从 1 编号，占用区间升序，省略空缺。组件 ID 为可选 `id_prefix` 加 `RxxCxx`。
- `type: explicit`: `modules` 为列表，例如 `[{"module_id":"A1-P0001","polygon":[[10,10],[40,10],[40,70],[10,70]],"row":1,"column":1}]`。也可以提供 `bbox: [xmin,ymin,xmax,ymax]` 代替 polygon。可选 `center: [x,y]`；否则按多边形面积质心计算。可选 row/column 必须同时提供，若提供应在整个清单中唯一；多块独立网格局部行列可保留在外部属性，或仅使用全局组件ID。ID不得重复；多边形不需要重复闭合顶点，禁止零面积和明显无效几何。脚本做基础几何检查，不做任意多边形叠置或图像识别。

### labels

每项 `string_id` 全局唯一。`group_id` 为图纸明确的分组，未知时填 `null`。`declared_module_count` 为可以作为该串结构验收条件的图纸声明块数，或 `null`。`label_text` 保留原文。`evidence` 用文本记录图纸位置。组级小计和串长分布保留在 `source` 的出处信息中，逐串块数按逐串原文填写。

可在标签中添加以下字段。编译器将它们保留在输出的 `labels` 中。字段内容和图纸的一致性由源图复核检查。

- `count_claims` 保留各来源声明的数。例如 `[{"count":5,"label_text":"QA02-03-MPPT2-5","source_ref":{"page":1,"bbox":[20,30,50,35],"coordinate_frame":"pdf_display_pt"}}]`。
- `electrical_assignment` 记录图纸级接入关系，含 `status`（`confirmed`、`conflict` 或 `unknown`）、`mppt`、`terminal` 和 `claims`。有争议或缺失的字段写 `null`。每条 `claims` 保留原文和 `source_ref`，例如第 2 页中所属 MPPT 单元格与端子列。接入表重复编号保留各行原始记录，按物理组串全局 ID 建一条 `labels` 记录。
- `inverter_claims` 记录逐串的设备证据，形如 `[{"inverter_id":"1#","source_ref":{"page":2,"bbox":[20,30,50,35],"coordinate_frame":"pdf_display_pt"}}]`。人工复核的单串接入写入这里。逐串证据一致且设备属于组级候选时，只收窄该物理串的归属。不同组串可凭各自的原图声明接入不同候选设备。组级设备对应仍写在 `source.inverter_groups`。
- `source_ref` 指向能定位证据的文件和区域。PDF 使用 `page`、边界框、坐标框和可用的 `seqnos`。CAD 使用 `layout`、`layer` 和 `entity_handles`。接入证据来自独立文件时同时记录 `file` 与 `sha256`，页号和句柄都按该文件解释。
- `original_string_id` 在合并提取区域时保存原串号。物理串号重复时，唯一 `string_id` 带 `@区域ID`。接入表按 `original_string_id` 关联时，同一原串号对应多个物理串需要原图证据消歧。
- 人工判读的串标通过任务的 `review.labels` 写入，生成的标签带 `reviewed: true`，并保留 `source_ref`、`count_claims` 和 `electrical_assignment`。串标位于标定框外、字形无法自动解析或入表编号重号时使用；不要直接编辑 `work/raw`。

### routes

每个组串最多一个路径记录，`string_id` 必须存在于 labels。`status`：

PDF 描边路径用 `source_ref.path_items` 指明绘制图元中的连续直线项。每项为 `{"seqno":17,"start":2,"stop":5}`，项索引从零开始，取 2、3、4 三项。与 `page`、`seqnos` 一起保存和校验，以区分共享同一绘制序号的物理路径。

- `traced` 用于已按图纸线迹追踪的完整有序路径。`inferred` 用于有线迹支持、依赖约束才能唯一确定的路径，仍需复核。二者恰选 `row_runs` 或 `ordered_module_ids`。`row_runs` 仅用于网格，每项为 `[row,from_col,to_col]`，可降序并按走线排列。
- `membership_only`：完整成员已知但顺序未知；`partial`：仅部分成员已知。二者使用 `member_ids`，不得提供有序路径，输出不生成边。
- `direction_basis`: 有序路径需要 `canonical`（只表示规范/追踪方向）、`source_direction`（有原图方向标注）、`verified_polarity`（有明确极性证据）。后二者应提供 `direction_evidence`，缺失时编译器列为待复核；即使如此脚本的内部串联边仍按无向处理。
- `trace_evidence`: 非空字符串列表，保存路径证据描述、PDF 页及路径序号、CAD 布局及实体句柄，或图像像素范围。组件和路径可在清单中附完整源线迹、端点或结构化引用。源线迹和组件轮廓在源图叠加中使用。
- `bridge_exclusions` 可选：记录按排他归属从线迹成员中排除的邻串组件，每项含 `module_id`、`owner` 和可选 `owner_line_handle`。仅作复核证据，不改变组件归属；编译后带入 `topology.json` 的组串记录。
- `transitions` 记录有序路径中的相邻节点对。每项含 `from`、`to`、`kind` 和 `evidence`。跨行、斜接、跨块、跨空缺都记录实际线迹。编译器按已提供的行列索引检查跨行和跳列，实际间隙和无行列索引的特殊转接由源图复核检查。

### unresolved

列表，可为空。每项至少含 `description`，可附 `candidate_string_ids`、`candidate_module_ids`、`source_region`、`candidate_paths`、`reason`。未确定归属的模块保留 inventory 内，未归属不代表不存在。切勿为消除未决问题添加虚假候选路径。

图签、设计说明、系统图之间存在无法归到单条串标或接入行的矛盾时，矢量任务用 `review.source_issues` 登记。手工清单直接写入 `unresolved`。每项填写 `description` 和 `source_refs`，写清各原图声明与它影响的结论。PDF 引用用页号和 `bbox` 或 `seqnos`，CAD 引用用布局和实体句柄，DWG 使用本次转换件的引用。入口把记录写进清单及拓扑的 `unresolved`，保留分别有证据的拓扑关系。

DXF 候选可附 `label_candidates`（串标、声明块数、到电缆的距离和文字实体引用）及 `shared_entities`（重复使用的串标、端子或组件）。`candidate_paths` 内可附 `terminal_candidates`（两端各自命中的块）或 `module_intersections`（组件句柄、路径里程区间、相交长度和中心偏移）。距离与里程使用原图绘图单位，候选需按图纸复核后才进入 `routes`。

**源图声明与已追踪的线路冲突时**，先复核原文、图纸版本、端点和特殊转接。确认两边各有证据后，保留逐串原文和 `count_claims`。将有争议的验收值 `declared_module_count` 填为 `null`，同时在 `unresolved` 中记下 `string_id`、`declared_count`、`traced_count` 和两边的出处。顺序已确认时保留路径，让报告以 `review_required` 交付可复核的拓扑。顺序或成员仍有多解时保留候选，并使用适合的未决路径状态。仍在调查的结构错误按实际输入交给编译器报告。

## 编译与交付

在 `config.extraction` 中将 `mode` 设为 `manual_image` 或 `manual_pdf`，把清单对象放入 `manifest`。通过 `extract` 核对草稿，修订后用 `finalize` 发布。正式字段和文件见[任务契约](task-contract.md)。

拓扑的 `series_index` 从 1 编号，完整且排他覆盖的串有 `n−1` 条无向串联边。同串端子声明冲突或多串在同一逆变器和 MPPT 下争用同一端子时，保留候选、原文和已证实的上游，端子留空。相关未决代码分别为 `conflicting_string_terminals` 和 `duplicate_electrical_terminal`。
