---
name: pv-string-topology
description: 用 pv_topology MCP 逐页或逐布局查看 PDF、DXF 或 DWG，提取逆变器、MPPT、组串和组件关系，按原图证据自主核查、修正并交付整册拓扑。
---

# 光伏电气拓扑提取

一册图纸用一个任务，由同一智能体独立完成看图、判断、提取和自检。只使用本次原图、指定参考图和本任务提取的证据。先保证不漏页、不漏区域，再核对逐串成员和顺序。操作字段和示例见 [README](README.md)。

1. `discover(source, reference_sources)` 盘点全部单元。核对目录、图号、版本和图框，记录实际适用范围。候选信号只用于安排查看顺序。
2. `view_unit(task_id, unit_id)` 查看每个页面和布局，包括无文字页、参考图和未命中候选的单元。拼图用于初筛。放大 PDF 局部时，在当前单页预览选框，用该页返回的 `bbox` 和 `scale` 换算显示坐标，换页重新选框。结合标题、阵列、串标和穿越组件的线路判断用途。对照相邻图框、轴网及阵列缺口辨别重复视图与局部放大图。
3. 看完原图后调用 `classify_units(task_id, units)`。整页组串接线用 `decision=extract` 和 `roles=["wiring"]`，混合用途按 `regions` 划分。为 `access` 区域给出本图表格规格。对照目录区分复用组件底图的支架、接地及线路走向图。核查所有图框均有归属，补看并重新提交任何待分类页。显式范围也要先核对原图。
   - `reason` 每种用途只写一个可见事实。整页提取 `wiring` 只记页码或局部位置与串线穿行、折返或端点特征。`access` 写表头或分组。航拍底图要看叠加的阵列、线条和说明。建筑名称和设备去向留到区分实体或核对接入时另附完整原图，不能从相邻页、串标、端点圆圈或线槽推断。目录和图内名称不一致时保留各自出处。
   - 非重复整页 `reference/notes` 只记录页码和可见用途，如 `P2 图纸目录`。确需按图号区分实体时另行放大同页原图核读。
   - 先看分类返回的 `wiring_units`、`access_units` 和 `duplicate_of`，核实整册接线覆盖和接入页。总图与分图有重叠时，先确认覆盖再提交分类调整，确认重复的分图设为 `reference` 并用 `duplicate_of` 指向保留页。核对清单后单独调用 `extract`。
   - `label_count=0` 仍可能有描边串标。拟提取接线的 PDF 整页或混合页若 `word_count` 和 `label_count` 均为零，分类前逐页用 `view_unit` 局部放大原图，核读阵列、折返线路和串标。分类只记录线路特征，精确拼写留到字形图集核读。将盘点建议接线的页判为无串标前也要放大核读。
   - 出现 `overlap_review` 时，逐张查看提示中的页面，包括参考页。放大 `overview` 上各分图对应的区域，分别对照阵列缺口、线路端点和串标。`outline_counts` 仅提示可能重复；`label_counts` 只统计同用三横线的页面，表示完整串标候选数。覆盖等价且某页串标更完整时，从该页提取并保留其余页为参考，不能据数量删页、补写缺失字形或把总图文字写成分图原文。整页覆盖重复时更新分类，局部重叠按区域保留独有部分，确认独立则保留各页。图名、比例和图层不同不能证明物理位置不同。
   - 核对 `scan_review`。省略中间组件、只示意串到 MPPT 的系统图用 `reference/system`。纯系统页 `reason` 只记同页已核读的局部视图名或取景框及图形特征，如简化组件串接至输入端、开关柜一次接线。串号、设备号和端口编号留到放大完整设备框后逐串反查。整页扫描接线图确有实体阵列时配置 `raster_wiring`。
   - 若返回 `access_review`，按区域检查原图行距和列间隔，用 `classify_units` 补交完整的 `access` 对象，包含 `row_tolerance_pt` 和 `column_tolerance_pt`。确认缺项清零再提取。
   - 整页接线去重时放大两侧对应区域，确认覆盖完整再选一套接线图。`reason` 记录两侧页码、局部原图位置和对应的阵列缺口、折返或端点。分类不抄串标、块数或端口，也不按设备编号范围划分覆盖。精确读数留到字形、线路和接入核对。接入表 `access.title` 只填表内实际重复的标题，使用默认表头时省略。有“逆变器编号”列时省略 `inverter_id_pattern`，由工具按分区读取原文。空表和编号歧义必须回查。
4. `extract(task_id)` 自动测量和试提取。新任务只核对总量时仅传 `declared_totals`，不填 `by_role`。需要指定画法时提供本图参数、字形映射或扫描件参数。组名必须在 `config.parameters` 中定义，只有一组时自动选用。检查 `coverage`、`region_results`、`relations`、`merge`。继续处理 `pending_units`，计算失败要检查失败原因并保留已成功区域。
   - 有整站材料表或设计汇总时，首次提取前放大核实。表格取完整行，同一裁片内读清材料名、单位和数量。说明文字取包含组件总量的完整句子。截断时重新取景，向 `config.declared_totals` 提交一次 `module_count` 和完整视图的原始 `source_ref`。没有可信总量时留空。合并后看 `module_check`，按 `issues` 定位数量冲突并回查原图。总数相等仍须检查逐串成员及线路。
   - 设备关联先做单设备屋面。同批放大完整接入说明和系统图设备框，看到说明中逐串接入的末行、设备号与全部输入端。由串标、末块沿线读到输入端，再从该端反查全部接入串，保留跳号和同端多串。每核实一台立即提交，随后处理多设备分区。`electrical` 按 `region_id` 和 `route_id` 定位，分别引用图注和系统图的 `source_ref`，只提交有依据的字段。推断单列 `status=inferred`。重号时检查 `candidate_group_ids`，线色分组与串标前缀冲突且无独立接入证据时将两种读数写入未决，设备留空。
   - `region_results` 有 `outline_review` 时，逐处放大 `source_ref.bbox`，查看填充、串长和邻近轮廓。只用 `config.outline_reviews` 按区域提交确认排除的 `seqnos` 和 `reason`，全部保留时给空列表。程序复用实测参数，示例见 [README](README.md#参数与证据)。
   - 发现 `label.style` 为 `dash` 或 `fragmented_three_dashes` 时，按 `glyph_review_sheets` 顺序查看全部图集和原图，每行六格逐格核对，重复横线分别保留，末行按实际格数。按 [README](README.md#参数与证据) 一次回填 `config.glyph_map`。简报分别引用已解码的 `label_text` 和 `manifest.access_rows`。表内重号或缺号不能用另一张图的编号消除，未解码的串保留待核。
5. `read_artifact(task_id, "issues")` 读取问题，用 `source_ref` 调用 `view_unit`。先看原图，再用 `overlay=true` 对照路径。扩大裁片，查相邻串、端点、接入表和参考图。用 `manifest` 核对原始候选，用 `topology` 检查组件归属、顺序、端子及设备证据。不能用同一次提取的结果独立证明其正确性。
6. 修正区域范围或用途时更新 `classify_units`。改串标、成员、表格行、续接或设备关系时使用原 `region_id`、`route_id` 或 `row_id`，按 [修正格式](README.md#根据问题修正) 只提交差异到 `extract(task_id, {"corrections":[...]})`。每轮核对新增问题。只有明确跨页标记、对应端点和方向时才能续接。
7. 对 `needs_classification` 和 `needs_correction` 自主回查。无新证据时停止重复相同调用。设备关系变化后问题编号可能更新，先提交设备修正，再读取最新 `issues`。仍无法确认时保留推断依据或空值，提交 `type=unresolved`、`issue_id`、`checked_refs` 和 `reason`。复用实际核读的完整原图视图，缺表附目录及相关系统页，表格冲突附设备名、表头、完整行列和线路。串标框只能定位，截断时扩框。计算失败单独报告。

交付一份本册整站拓扑。说明覆盖和排除范围、逐串成员和顺序、已确认与推断的设备关系、未决位置及原因。几何顺序不代表电气极性，只有成员时不生成相邻边。状态为 `failed` 时指出失败区域和已有结果。提取中断时只报已返回的结果和待核位置，未返回表位时不报表内端口关系。
