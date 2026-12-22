---
name: pv-string-topology
description: 用 pv_topology MCP 调查 PDF、DXF 或 DWG，提取逆变器、MPPT、组串和组件关系，按原图证据自主核查、修正并交付整册拓扑。
---

# 光伏电气拓扑提取

一册图纸用一个任务，程序先按图纸信号分类，智能体调查剩余疑点并核对电气关系，`pv_topology` MCP 负责测量、试提取、合并、检查和保存。交付一份整站拓扑，覆盖每页、每布局和相关图框，逐串给出组件成员和设备接入关系。只以本册原图、指定参考图和本任务结果为依据，已确认、推断、未决分开记录，计算失败单独报告。

## 专业模式的自主调用

收到待查清单时只检查其中的单元，清单为空且没有提取结果时调用 `extract`。已有结果时按 `review.focus` 核实疑点，修订后再复算。让独立核查者只看本次原图和中立图元，主智能体核对证据并负责正式提交。图面线缆与文字数量冲突时保留可见连接，把数量矛盾记为问题。

- `query_primitives(task_id, unit_id, kind, bounds, layers)` 按 `text` 或 `geometry` 读原图。`calibrate_region(task_id, unit_id, bounds, mode)` 从原图测量候选参数。两者均可在分类前调用。整页实看记录由 `view_unit` 产生。
- `plan_regions(task_id, config)` 预览分类、重复项和区域。用相同配置调用 `trial_regions(task_id, region_ids, config)`，按任意顺序试提取接线图和接入表。保留每次的 `trial_id`。用 `read_trial(task_id, trial_id, region_id, section)` 看 `calibration`、`routes`、`modules`、`labels`、`rows` 或 `unresolved`。描边字形可用 `trial_glyphs(task_id, trial_id, region_id, page)` 核读图集，再带 `config.glyph_map` 重试接线区域。
- `merge_regions(task_id, selections, config)` 中的 `selections` 为每个区域选择一个试验，例如 `{"P1-R1":"<接线试验 ID>","P2-R1":"<表格试验 ID>"}`。用返回的 `candidate_id` 调用 `match_access`、`compile_topology`、`validate_topology`。即使只提取接线，仍由 `match_access` 应用电气修正。
- 随时用 `read_candidate` 检查当前阶段已有的路线、表行、逐串拓扑和问题。列表跟随 `next_offset`，超大记录在同一偏移跟随 `next_fragment` 并拼接 `json_fragment`。逐串清单和单串详情用 `page`。证据变化时重新选择或合并试验，完成整册覆盖和候选校验后由主智能体调用 `commit_candidate`。核对返回的实际状态，逐项处理开放问题。
- `extract` 返回 `review` 和 `automatic_repairs`。先看 `review.groups_ready`，用 `review_evidence(task_id, groups, mode="original", page=1)` 批量查看关联原图、候选关系和证据位置；`comparison` 模式只用于解释提取结果，不能作为未决依据。低分辨率瓦片标记为概览，不能用于正式复核。原始图集返回的 `review_ref` 可用于 `unresolved_group`，也可以省略 `review_ref`，由程序自动累计本任务当前问题版本下已查看的原始图集；未覆盖的位置会被拒绝。完整复核组可用 `read_artifact(task_id, role="review_groups", page=N)` 分页读取。程序自动采用唯一且无退化的确定性修复；不认可时在后续 `extract` 提交 `config.auto_repair={"reject":[{"repair_id":"...","reason":"..."}]}` 否决，或用 `{"disable":true}` 关闭本次自动修复。

## 五个整册工具

- `discover(source, reference_sources, label_pattern)` 绑定原图，返回 `task_id`、精简 `inventory` 和 `units[]`（`unit_id` 与精简 `signals`，CAD 另有 `source_ref`、`suggested`）用于安排查看；完整单元或原始页/布局用 `read_artifact(role="units"|"discovery", unit_id=...)` 或 `page=N` 读取。
- `view_unit(task_id, unit_id, bbox, scale, overlay)` 返回原图 PNG 和 `source_ref`。整页或布局用不带 `bbox` 的视图，局部裁剪用清单或问题给出的范围；`unit_id` 可传最多 8 个整页 ID，批量返回各幅独立原图，逐张判定，只有成功返回图片的页记为已看。
- `classify_units(task_id, units)` 保存每页、布局和区域的用途与范围，返回 `classified` 和按原因分组的 `pending_review`。
- `extract(task_id, config)` 测量并试提取，融合全部区域后检查整站，返回按根因分组的 `issue_groups`；分类未完成时也返回 `pending_review`。
- `read_artifact(task_id, role, region_id, string_id, page, group, unit_id)` 读取已保存产物、单个问题组或分段清单，role 取 `task`、`discovery`、`units`、`corrections`、`manifest`、`labels`、`issues`、`topology`、`result`、`glyphs`、`skill`、`first_trial`、`station`、`review_groups`。大 `manifest` 不带 `string_id` 时返回摘要，单串详情必须再用 `string_id` 读取。超限单串详情按返回的 `pages`/`next_page` 用同一 `string_id` 加 `page=N` 继续翻页。超限 `discovery` 记录按返回的 `pages`/`next_page` 用 `unit_id=<单元>` 加 `page=N` 翻页，合并各页 `record`（`record_slices` 的 `field/start/end/total` 标明切片列表，按页拼接即可还原；单独 `page=N` 仍指定第 N 个单元）。盲代理用 `read_artifact(role="skill")` 取本 Skill 正文。

只批量查看要求整幅核验的待查单元。每批看图后即可提交该批，或把已看多批一次提交 `classify_units`；每页只记一处已见事实。`read_artifact(role="units")` 的 `views` 只反映成功返回图片的实看记录，批量中未返回的页要单张补看，最终用 `classified`、`units` 和 `pending_review` 核对覆盖。无新证据不重复相同调用。放大 PDF 局部时按整页预览的 `bbox`、`scale` 用 `x = bbox[0] + px / scale`、`y = bbox[1] + py / scale` 换算，证据位置复用返回的 `source_ref`。

## 智能体工作流工具

- `list_candidates`、`diff_candidates` 列出并比较有效候选；`select_candidate` 用已查看的非叠加原图 `source_ref` 记录择优依据，`commit_candidate` 提交经原图确认的候选版本。
- `task(subagent_type, unit_ids, prompt)` 委派只读调查或专项分析子智能体；必须提供 `subagent_type` 和本次授权的 `unit_ids`。同角色同范围的后续委派复用子图与调查记录，不继承主稿、候选、其他范围或失效状态。
- `run_python(code, data, artifacts)` 在隔离沙箱中做临时分析；结果只作分析，不替代正式拓扑或原图证据。
- `independent_review(unit_ids)` 启动全新上下文的独立复核者，只传结构化单元标识，不传候选、预测或已有结论；复核结果可返回 `independent_observation`（`observation_id`、`count`、`basis`）。
- `record_string_count(count, unit_id, source_ref, basis, difference_basis=None, independent_review_id=None)` 由主智能体记录或修订整册预期组串数。`source_ref` 必须来自已查看的非叠加整页/布局原图；改变外部或既有预期时必须提供 `difference_basis` 和数量一致、覆盖相应范围的 `independent_review_id`。修订后必须重新 `extract` 或 `commit_candidate` 再申请交付。
- `confirm_booklet(unit_ids, region_ids, source_refs, observation, decisions)` 在申请交付前逐批确认全册覆盖和关系。`source_refs` 来自实际查看的非叠加原图；`decisions` 逐项覆盖每条组串的 `membership`、`order`，连接字段 `inverter`、`mppt`、`terminal`，以及设备关系 `terminal_mppts`、`mppt_inverters` 的 `target`；区分 `direct`、`inferred`、`unresolved` 证据类别。
- `request_delivery(decision)` 申请当前工作版本的确定性交付校验；只有返回 `accepted` 才表示版本通过，返回问题或 `invalidations` 时按位置修正、复核或重新选择候选后再次申请。

## 覆盖与分类

每页、每布局和相关图框都要有决定。程序已分类的单元无需重复提交。`decision` 取 `extract`、`reference`、`ignore`，`roles` 取 `wiring`、`access`、`system`、`drawing`、`notes`。整页单一用途时自动采用整幅边界，混合页用 `regions` 划分，每个区域给出单数 `role`、`region_id` 和 `bounds=[xmin,ymin,xmax,ymax]`（顺序同 `view_unit` 的 `bbox`，缺省整幅，`bbox` 不是区域字段），接入区域把表格规格放在嵌套 `access`。`reason` 每种用途只写一个可见事实，串标、圆形端点或线槽不能证明接入设备，建筑名、图号、设备编号要另附同页放大原图。

程序分类不产生实看记录。清单中已定位接线的编号区若为图例，非叠加原图完整覆盖指定 `bbox` 且 `scale >= 1` 即可保留整页接线。其他手动分类和改判须实看整幅。`pending_review` 按原因列出应做动作——`unclassified` 尚未分类、`unviewed` 未看整页、`stale_view` 需对这些 ID 重发 `classify_units`、`missing_reason` 缺 `reason`、`scan_without_outlines` 需给接线区域 `raster_wiring` 或收窄 `bounds`。默认整页预览过大被拒时调低 `scale`。

重发相同分类不清空结果；分类、覆盖或证据变化时旧结果失效（`result_invalidated`），先 `extract` 重算再按新 `issue_groups` 修正。

单张独立接线图优先整页处理，不手裁区域；一页多图才用 `regions`。出现串被区域边界截断时先复核 `bounds`，再考虑重划分。对比总图、分图和参考图时放大两侧对应区域，用阵列缺口、折返、端点和串标判断覆盖。确认整页重复时把被覆盖页设为 `reference` 并用 `duplicate_of` 指向保留页，只局部重叠时按区域保留独有部分；串号相同或图名、比例、图层不同都不能单独证明物理位置。

`overlap_review`、`scan_review`、`access_review` 逐项处理后重分类、重提取；`signals.word_count`、`label_count` 均为零的拟提取 `wiring` 页要放大核读。CAD 多图框按 `discover.units[].signals.frame_candidates` 的 `bbox` 逐框判断，结合 `discover.units[].signals.insert_blocks` 的全布局块名与计数、图框图名、各层线路与端点、接入表核实用途，区分实际串接线与同底图其他专业图，只给具备独立逐串接线的图框设 `wiring` 和 `bounds`，已证实的非接线底图框设 `drawing`，不凭轮廓数判重。若 `signals.access_headings` 或 `signals.mppt_tokens` 非零，用 `signals.access_table_candidates[].bbox` 定位每张表；`access.access_table_layer` 从 `signals.access_layer_candidates.access_table_layer_candidates` 选网格层，`access.access_text_layer` 从同组 `access_text_layer_candidates` 中选原图核实过且 `evidence.count_layers` 含计数字段的文字层。表题或表头有明确机号时，在对应接入区域用 CAD `access.inverter_group` 显式映射，左侧原样使用表头 `group_id`（原表分组），如 `["G1=INV-7"]` 或 `{"G1":"INV-7"}`；表头分组与机号相同也须显式映射，不按 `label_prefix` 确认或猜测。每个表块核对完整网格，access 单元不局限于主图框。

```json
{"P2": {"decision": "extract", "reason": "左侧串线穿越阵列折返，右侧为直流配置表", "regions": [
  {"region_id": "roof-A", "role": "wiring", "bounds": [10, 10, 610, 510]},
  {"region_id": "table-A", "role": "access", "bounds": [630, 10, 810, 510],
   "access": {"row_tolerance_pt": 1, "column_tolerance_pt": 3}}]},
 "P3": {"decision": "reference", "roles": ["wiring"], "duplicate_of": "P2", "reason": "P3 折返位置对应 P2 总图"}}
```

## 提取与逐串还原

扫描接线页有单组横向符号、左侧串号和右侧 MPPT 括号时，优先使用程序测量的参数。用 `calibrate_region` 缩小至单组即可尝试局部测量。扫描示意图只记录可见符号，禁止将省略画法当作完整组件清单。

`extract(task_id)` 按区域轮廓、线色、宽度、图层和文字自动选参数并试算，检查 `coverage`、`region_results`、`relations`、`merge`、`module_check`，继续处理 `pending_units` 并保留已成功区域。候选不唯一时按原图给出具名参数组，`config.parameters` 是组名到参数对象的映射（PDF、CAD、扫描件各有专用键），组名必须已定义，只有一组时自动选用，`{"parameters": {}}` 恢复自动测量。显式参数组整组替换：补 `terminal_blocks` 等字段时一并保留已用的 `label_layer`、`wire_layer`、`label`。配置改变几何或串标身份后，先重读 `topology` 并按旧键清理或重提修正，再确认关联，避免合并单元误判。

按复核组查阅已保存的 `topology`。以 `membership_reverse_status` 核对原图是否支持完整成员集合，以 `reverse_status` 查看走线证据。成员反核通过且仅缺串联顺序或极性时无需查图，也不补造相邻边。跨串、漏件或原图明确矛盾仍需核查。只在有疑点时按 `string_id` 查单串和原图位置。串两端极性与逆变器直流输入端 `terminal` 分开记录。

有整站材料表或设计汇总时首次提取前放大核实。`config.declared_totals.source_ref` 必须是包含可读总量文字的原图非叠加视图，`module_count` 取该视图的实际文字值；不能用轮廓数、目录、自报汇总或另一张表替代。无可信原文时留空。`module_check` 对照 `design`、`inventory`、`assigned`、`string_total`。若总量冲突，回查原始文字和接入表计数层，不能把声明值反写成接入表合计。数量一致仍须逐串核对。`outline_review` 出现时逐处放大原图，用 `config.outline_reviews` 按区域提交确认排除的 `seqnos` 和 `reason`，全部保留给空列表，不按设计总量删减。

`label.style` 为 `dash` 或 `fragmented_three_dashes` 时，用 `read_artifact(role="glyphs", region_id=...)` 逐页 `page=N` 读取图集和 `glyphs`，每行六格、末行按实际格数逐格核读，同形横线分别保留，合并一份 `config.glyph_map` 后重提取，图集 ID 不能代替串标。

## 接入表：模型视觉核读

接入表由模型看原图核读，不依赖其他工具。PDF 视觉表清晰时，直接把实际表格按块以最短列和等长二维行随分类一次或分批保存，随后 `extract`，避免先自动解析再逐行回读；有原生文字需解析时，按表头、分组和行列读取，`data_x_bounds_pt` 覆盖完整 MPPT 单元格，有“逆变器编号”列时省略 `inverter_id_pattern`。

- PDF 最简优先 `columns=["group_id","mppt","terminal","string_id","count"]`；可选 `inverter_id`、`source_ref`、`seq`、`location`、`inverter_capacity_kw`。`group_id`、`mppt`、`terminal` 均须非空，`rows` 等长，字典行仍兼容。
- `access.source_ref` 复用覆盖完整表块的非叠加 `view_unit` 结果，原样传回；单行 `source_ref` 可更精确，`bbox` 须在区域 `bounds` 内。
- `count` 用 JSON 整数。无串号空位保留原行（`string_id=null`），`reserved=true` 仅表示原图明确备用，其余默认或显式 `blank=true`（用途未知），`count=0` 与 `null`/省略分别保留“印 0”和“留空”（例 `["A","M1","T1",null,0]`）。按原表序号/总行数核对全量，合并单元格逐列对齐，一路 MPPT 可含多串。
- 同一页各真实表块用独立 `region_id`，不同块共存，同 `region_id` 重提整块替换。视觉转录误读按原图用 `access_row` 改正并记为确认；原表错印保留原文，跨图可确定的关系显式 `status=inferred`（`access_row` 保留 `original` 并向下传递，或 `electrical` 只改关联），写明非空 `basis` 并可附实看 `source_ref`，不得记为确认。工具保留 `candidates`、`claims`、`candidate_group_ids`。
- CAD 表先视读完整网格；缺行核对选区，空白行保留原行、含义未知，不据此断言原图明确备用。表内无端口列时 `terminal` 留未知，仅对仍有复核项的组核实原图后用 `unresolved_group` 关闭，不补造端口。

```json
{"P2": {"decision": "extract", "reason": "右侧直流配置表", "roles": ["access"], "regions": [
  {"region_id": "table-A", "role": "access", "bounds": [10, 10, 600, 500],
   "access": {
     "source_ref": {"source_id": "main", "unit_id": "P2", "page": 2, "coordinate_frame": "pdf_display_pt", "bbox": [12, 12, 590, 480]},
     "columns": ["group_id", "mppt", "terminal", "string_id", "count"],
     "rows": [["A", "M1", "T1", null, 0], ["A", "M1", "T2", "A-03", 16]]}}]}}
```

## 问题分组、清单与修正

不同逆变器可以复用原串号，按 `string_uid` 区分路径，同机重号须核查。标记 `terminal_unmarked` 的端子保留未知，无需逐串补提未决。缺少 MPPT 依据时按设备复核组看图，不按编号顺序推断接入。

先看 `reverse_check` 和 `issue_groups`，按单元合并查看异常坐标。漏表先查表头和范围，跳接同时核对缺证边与未解释原图边。原图明确矛盾时修订并重算。保留未决时，非叠加原图须覆盖所涉区域和跨页两端，只把完整顺序或 `confirmed_segments` 内的相邻边计为已确认。

`extract` 返回的 `issue_groups` 按根因（`type`，可带 `reason`/`basis`/`source_section`）汇总 `count`、`open`、`unresolved`、`regions` 和 `example`。先用 `read_artifact(task_id, role="issues", group="<group>", page=N)` 定位，从 `page=1` 的 `pages` 确认总页数，仅在还原整组时取齐；`read_artifact(task_id, role="topology", page=N)` 分页列出 `string_id`、`region_id`、`route_id`、`label_text`、模块与边数、`direction_basis`、`status`、设备字段及 `*_status`、`open_issues`。优先按组定位并纠正关联，再按需用 `string_id` 读单串 `topology`/`manifest` 明细。定位后用 `source_ref` 调 `view_unit` 看原图、再 `overlay=true` 对照路径。

改范围或用途时更新 `classify_units`；改串标、成员、顺序、表格行、续接或设备关系时用原 `region_id`、`route_id` 或 `row_id` 只提交差异到 `extract(task_id, {"corrections":[...]})`。类型与最小字段：

- `label`：`region_id`、`route_id`、`string_id`、`bbox`，可带 `group_id`、`count`、`basis`、`status`；`status` 只允许省略或 `inferred`。推断补标须 `status="inferred"`、非空 `basis` 与实看区域 `bbox`。缺串标仅在表格行与唯一未配路径可对应时绑定；改名清旧电气/计数声明、保留路径几何，前缀仅记 `manual_label` 推断，不替代表来源。交付区分 `label_status`（标签本身）与设备 `*_status`（表内关联状态）。
- `route`：`region_id`、`route_id`、`basis`，给 `ordered_module_ids` 或 `member_ids` 之一；带 `ordered_module_ids` 时可给 `direction_basis`，取 `canonical`、`inferred_polarity`（需 `basis`）或 `verified_polarity`（需实际看过原图正负极证据的 `source_ref` 与 `basis`，无证据不可用）。直接改顺序时要一并保留原 `direction_basis` 与证据，否则会退回 `canonical`。
- `access_row`：`region_id`、`row_id`、非空 `basis` 及 `string_id`、`count`、`inverter_id`、`mppt`、`terminal` 至少一项；可附实看 `source_ref`；`status` 默认 `confirmed`，推断须显式 `inferred`；改值保留原文于 `original`，推断状态传至对应下游电气字段。
- `continuation`：`from_route_id`、`to_route_id`、`from_module_id`、`to_module_id`、`marker`、`basis`。
- `electrical`：`region_id`、`route_id`、非空 `basis` 及 `inverter_id`、`mppt`、`terminal` 至少一项；`confirmed`（默认）须有非叠加原图 `source_ref`，有据推断须显式 `status=inferred`，可附实看 `source_ref`。
- `unresolved`：`issue_id`、`reason`、非空 `checked_refs`，只关闭 `can_defer` 的既有问题。
- `unresolved_group`：`group`、`reason`、`checked_refs`，把组内每个问题各自展开成一条 `unresolved`，逐条用同一 `checked_refs` 校验。

`checked_refs` 必须复用实际看过的非叠加 `view_unit` 结果，与问题位置同页且取景相交，组内每个问题的位置都要被覆盖，任一条不过整批失败。漏提或结构性问题（无结果、未分类、失效引用、成员/顺序/边不一致等）不能用 `unresolved`/`unresolved_group` 关闭，要回原图修正或报告计算失败。同类型同目标新修正覆盖旧决定，原定位键加 `remove=true` 撤销，旧键失配产生 `stale_correction`。`electrical`、`label`、`route`、`access_row`、`continuation` 会改写 `issue_id`，不能和 `unresolved_group` 放进同一批 `corrections`；先提交这些关系修正，重读 `issue_groups` 后再单独提交 `unresolved_group`。

```json
{"corrections": [{"type": "electrical", "region_id": "roof-A", "route_id": "R-07", "mppt": "MPPT2",
  "terminal": "PV3", "status": "confirmed", "basis": "接入表第三列与线路标注一致",
  "source_ref": {"source_id": "main", "unit_id": "P2", "page": 2, "coordinate_frame": "pdf_display_pt", "bbox": [712, 20, 740, 105]}}]}
```

重读 `issue_groups` 后另起一批：

```json
{"corrections": [{"type": "unresolved_group", "group": "missing_label", "reason": "整页阵列无描边串标",
  "checked_refs": [{"source_id": "main", "unit_id": "P1", "page": 1, "coordinate_frame": "pdf_display_pt", "bbox": [40, 60, 760, 520]}]}]}
```

## 交付

状态取 `needs_classification`（仍有 `pending_units`）、`needs_correction`（`open_issues > 0`）、`completed`、`completed_with_unresolved` 或 `failed`（原图变更或区域计算失败，优先于其他状态，其他区域结果保留）。说明和简报只引用成功保存的 `topology` 与 `result` 摘要，中间态不得写成已生效关系。交付前必须完成全册覆盖的 `confirm_booklet` 批次，再调用 `request_delivery(decision=...)` 申请确定性验收；只有返回 `accepted` 才向用户报告已交付。交付一份本册整站拓扑，说明覆盖和排除范围、逐串成员、已确认与推断的设备关系、未决位置及原因；提取中断时只报已返回的结果和待核位置，未返回表位时不报表内端口关系。
