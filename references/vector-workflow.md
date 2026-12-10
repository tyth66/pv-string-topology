# 从矢量 PDF 和 CAD 提取光伏拓扑

先用 `discover` 盘点整册，再通过 `view_evidence` 按页、图框或布局取证。DWG 使用本次盘点绑定的转换件。

## 位图与截图

截图按原分辨率裁区阅读并录入清单。统一任务入口负责绑定图像、编译和发布。

1. 用 `view_evidence` 的 `bitmap` 按原像素框读取组件轮廓、串标和线迹，记录图像 `sha256`、`image_size_px` 和每个裁区。文字由 Agent 读图，模糊时保留原图裁区和候选。
2. 在清单对象中，`source.coordinate_frame` 用 `image_px`，`source_ref` 的 `bbox` 使用同一像素坐标（x 右、y 下）；`inventory.type` 用 `explicit`，组件用 `polygon` 或 `bbox`；`labels`、`routes` 和 `unresolved` 按 [清单契约](manifest-format.md) 填写。`geometry_completeness` 与 `label_completeness` 只描述本次裁区，不能覆盖的证据写 `partial` 或 `unknown`。
3. 人工判读的串标和接入直接写进清单的 `labels`、`routes` 和 `electrical_assignment`。
4. 在任务中填写 `extraction.mode: "manual_image"` 和 `extraction.manifest`。运行 `extract` 与 `finalize`，从结果索引查看拓扑和报告。原图核对依靠像素裁区坐标。

## 当前图纸校准与交接

按[整册任务契约](task-contract.md)登记页或布局、裁框和画法参数组。PDF 省略裁框时使用整页。裁框外记录参考或排除依据。整页不提取的标题或几何强候选页须附原图出处。CAD 覆盖所有布局，核对串标锚点并纳入外侧组件和端子。特殊串号画法向 `discover` 提交 `label_pattern`。DWG 使用本次转换件。

两种 CAD 画法共用 `extraction.access`。多布局时用 `access.layout` 指定表格布局，外部表用 `access.source_id`。用表格读取结果的 `count_candidates` 核对独立块数图层。多区域的同名物理串用 `原名@区域ID` 区分，接入表匹配留存原串号。参考区域的表行须与本次接线范围核对，记录已证实的匹配及出处。

跨格式或扫描接入表按[取证指南](agent-review.md#扫描接入表逐行录入)写入 `review.access`。用 `plan_ref` 指向实体串标，`source_ref` 指向表行，并保留字段定位。接入重号时先核对原串号，再用设备、端口原文和物理路径区分候选。

## PDF

用 `read_artifact` 打开整册盘点，用 `pdf_crops` 看原页，用 `pdf_objects` 查指定原页的文字或矢量。

1. 用图签、页缩略图和矢量统计定位主图。零文字或存在图像资源的页面仍可能含可读矢量。导出入选页后确认标注、端点和组串线的画法。同一屋面的布置页可按轮廓坐标配准核对。
2. 按颜色、笔宽、填充、尺寸、形状和画法区分组件轮廓、接线、端点、文字和其他工程标注。先在一个完整局部量出组件轮廓和线宽。组件轮廓被拆成多条路径时，用四边闭合重建。保留形成轮廓的 `seqno`。对同尺寸仍有漏检的区域回看黑白、异色、叠压和断开的边界。
3. 从原生描边提取线迹。线迹由三角形填充时，按下文对应画法还原候选中心线。其他画法先在局部确认相接规则，再扩大范围。几何交叉处沿各自线迹继续，原图明确标有接点时才按电气连接处理。
4. 接线末段有时继续穿过同列组件。先识别承担串联含义的线段，再与组件内部相交并沿路径排序。排查未覆盖组件时检查这类折返腿，也检查仅掠过组件的桥接段。按组件尺度设容差，并用原图核查极端值。串长用于检验，不能替代线迹。
5. 先取原生文字。文字已转为轮廓时，按基线、颜色和绘制顺序隔离字形。扫描 PDF 上相互分开的深色串标可在局部裁区追踪轮廓。字迹不清时，用原图裁区、接入表、引线和同分组的候选交叉核对。多个编号都成立时保留原图裁区和候选。同名但分别有线迹的串使用不同物理 ID，并保留两个原文。证据冲突的逆变器归属留空。
6. 有可读取的接入表时，按表头、单元格边界和列对齐读取逆变器、MPPT、端子、组串编号和块数。对合并的 MPPT 表头，先确定它覆盖哪些端子列。保留重复编号和表格空位。将接入表的每条声明与平面图对照。同一组的合计可能掩盖逐串差异。

输出中的 `pdf_display_pt` 是旋转到页面显示方向后的点坐标，x 向右、y 向下。字词和矢量走线处于同一坐标框。原始页坐标转换见 `unrotated_to_display`。页面以 1 编号。

- `words` 中每个词包含其文本与边界。
- `paths` 中每条路径保留页面绘制序号 `seqno`、描边和填充、线型、边界和路径项。`l` 是直线，`c` 是三次曲线，`qu` 是按边界顺序排列的四角，`re` 保留矩形和方向值。
- 编译清单使用 `image_px` 时，以与路径同向的页面渲染为基准，先乘渲染比例再减去裁图实际像素原点。PyMuPDF 渲染结果提供 `pixmap.x`、`pixmap.y`。使用 `drawing_xy` 时统一翻转 y 并声明单位是 PDF 点。记录变换和裁剪范围，回到同一份渲染检查叠加。

### PDF 线迹编码

先用 `pdf_geometry` 对样区量测范围、RGB、实际线宽和接缝宽度。范围留出完整端点和转接。

| 原图画法 | `cable.encoding` | `cable.min_span` 的含义 |
| --- | --- | --- |
| 每个三角形是独立的 `f` 图元，相邻绘制序号组成一段 | `filled-triangles` | 每段细长带的最小长度 |
| 同一条线迹由零笔宽 `fs` 图元里的多对三角形组成 | `filled-stroked-ribbons` | 整个图元外框的最小长边 |
| 以实线 `s` 图元中的连续直线项描边 | `stroked-polylines` | 每个连续子路径在显示坐标中的最小外框长边 |

把本次样串量测的值填入参数组的 `cable`，长度使用 PDF 点。彩色填充线迹在 `fill` 中列出实际颜色。对 `filled-triangles` 同时量测直段和转角斜段的宽度。通过 `preflight_report` 的 `route_candidates` 查看线迹候选及出处。候选数与串标数不一致时，用原图序号查看候选是否在转角断开，并核对宽度、端点和裁框。

同一条带状走线被 PDF 分成多个绘制图元时，先核对原图转接与相邻串端点。接缝明显小于异串间距时，在该区域的 `cable.ribbon_join_tolerance` 填写按原图量取的图元间容差。脚本只连接同色的唯一近端点并保留全部 `seqnos`，分支或环进入待复核。相同颜色且中心线按千分之一 PDF 点舍入后完全一致的叠画走线合并，保留所有原图序号。`join_tolerance` 仍控制单个图元内的条带接缝。

裁框外或跨出裁框的线迹写入 `unresolved`（`reason: clipped_by_bounds`），不再静默丢弃；按原图扩展 `scope.regions` 中的 `bounds_pt`，或说明框外范围。

### 描边折线与描边串标

对接线区和清楚的局部调用 `view_evidence` 的 `pdf_geometry`。用 `stroke_candidates` 的颜色、笔宽、跨度和源图示例区分长线迹与短字形。下面的配置仅示例字段和格式，数值按本次原图量测。

```json
{
  "cable": {
    "encoding": "stroked-polylines", "stroke": [[0, 0.5, 0]],
    "width_range": [0.2, 0.3], "min_span": 12, "join_tolerance": 0.05
  },
  "label": {
    "style": "stroked_glyphs", "strokes": [[0, 0, 0]], "stroke_width_range": [0.2, 0.3],
    "glyph_height_pt": [3, 5], "dash_width_pt": [1, 2], "dash_max_height_pt": 0.15,
    "prefix_glyphs": 3, "serial_glyphs": [1, 2], "suffix_glyphs": 4,
    "reach_pt": 25, "baseline_tolerance_pt": 1, "match_distance_pt": 8, "match_margin_pt": 1
  }
}
```

- `stroked-polylines` 以实际 PDF 笔宽筛选实线。一个绘制序号里的离散子路径分别识别，只连接同笔色同笔宽的唯一近端点。线迹中间的交叉沿各自线迹继续。端点有多解或闭环时保留为未决。校准叠加须回查线段是否真正表示串联，特别是标注下划线、接入引线与组件行重合的区域。用 `pdf_objects` 的 `paths` 查询样区线迹原始图元。
- `stroked_glyphs` 识别单线或细框绘制的短横，聚合相邻的描边及填充加描边字形，生成可复核的图谱。字符间距按样串量测调整 `character_gap_pt`，同一字符几笔之间有极小空隙时可填写 `fragment_gap_pt`。`prefix_glyphs` 可填写固定字符数或 `[最少,最多]`，串号和后缀按原文填写。括号与块数单位也计入后缀，`glyph_height_pt` 要覆盖参与识别的标点与单位。单个可见字符可写入映射，包括 `#`、括号与汉字。按实际标注核准串号，提交 `review.glyph_map` 后重跑 `extract`。确认同一处叠印后可填写原图实测的 `overprint_tolerance_pt`，仅合并同一候选线迹上读法相同、框位置相符的串标。
- 在提取前从 `preflight_report` 取样串候选线迹位置，与原图核对后填写 `route_ref`。描边线迹的 `path_items` 每项含 `seqno`、从零开始的 `start` 和不含结束项的 `stop`。同一绘制序号可包含多串，登记样串时复制所选完整线迹的 `seqnos` 和 `path_items`，组件次序仍按原图登记。布局串标中的编号和块数支持路径与核数，逐串 MPPT 按对应接入证据确认。
- PDF 串标与多条近距线迹都可能匹配时，若各候选的组件成员互斥、路径内穿无歧义，并且只有一条符合印刷块数，入口可自动采用该路径，记录 `inferred` 和全部比较依据。已有直接匹配的线迹优先保留。块数相同、多串争用或线迹含义不清时按原图复核。

### 四角组件、填充线迹及独立矢量字形串标

当组件为单个描边 `qu` 或 `re` 矩形，串标每个字形都是独立的填充图元，使用单个短横分隔设备组和数字串号时，按同一份配置批量处理选中的页。字形图谱依赖 Pillow。如果线迹的源项为 `fs` 且笔宽是 0，检查项数是否为 6 的倍数并核对样段是否由相邻两片三角形组成。此画法用 `filled-stroked-ribbons`，即使渲染后看起来是普通折线。

在样区量出组件外框、线型和串标短横宽度，填写下列配置。示例数值仅说明字段和单位。在 `extraction.parameters` 的命名参数组中填写以下内容，并由入选区域引用。 `glyph_distance` 写在 `extraction.calibration`。

```json
{
  "module": {"size_pt": [34, 16], "stroke": [0.502, 0.502, 0.502], "size_tolerance_pt": 0.12},
  "cable": {"encoding": "filled-stroked-ribbons", "fill": [[1, 0, 0]], "width_range": [0.8, 1.1],
            "min_span": 22, "join_tolerance": 1.1},
  "label": {"prefix_glyphs": 3, "serial_glyphs": [1, 2], "dash_width_pt": [2.9, 3.2],
            "dash_max_height_pt": 0.5, "glyph_height_pt": [1.5, 8],
            "reach_pt": 15, "baseline_tolerance_pt": 4, "match_distance_pt": 14, "match_margin_pt": 2}
}
```

每张图按实际串标确认短横前字符数 `prefix_glyphs` 和串号位数范围 `serial_glyphs`。`module.expected_count` 可填写图签或独立布置图的组件数；不填写不影响 `geometry_completeness`，需要独立核数时填写，填写后与提取组件数不一致会进入待复核。`reach_pt` 是字形到短横的最大水平距离，`baseline_tolerance_pt` 限制字形与短横的纵向差。`match_distance_pt` 限制串标到线迹的距离，`match_margin_pt` 要求第一与第二邻近线迹有足够间隔。长度用页面显示坐标中的 PDF 点。`cable.width_range` 以垂直于条带中心线的实际厚度为准。转角斜接边可能明显长于实际厚度。`discover` 的 `strip_width_median_pt` 是重建后的厚度中位数，`bbox_short_side_range_pt` 是候选路径外框的短边范围。按样串量测直段和转角的实际厚度。`join_tolerance` 用于端点间隙远小于邻串间距的场景。间隙与邻串间距接近时，保留候选并按原图回查。

同一提取区有多个组件描边颜色时，用 `module.strokes` 代替 `module.stroke`，填写本次原图实际出现的颜色列表；`qu` 组件按实际长短边匹配 `size_pt`，同一区域可含斜放、横放和竖放的组件。 同一区域里，四角按千分之一 PDF 点舍入后完全一致的描边轮廓合为一个组件，保留全部源图元序号。 原图明确画出障碍物或空位，但下面的组件网格未删时，可在该区域的 `module.exclude_outlines` 逐个录入候选轮廓的完整 `seqnos` 列表和 `reason`。每项必须命中一个轮廓。先核对原图的图例和遮挡位置，保留理由供验收。默认串号正则是字母数字开头、短横加数字（例如 `Q12-03`、`3QA01-1`）；特殊编号格式在 `label.id_pattern` 填写正则，第一捕获组作为物理串号。`fragmented_three_dashes` 的默认正则另外捕获 MPPT 和块数。

默认只扫描与线迹同色或黑色的串标。串标颜色不同时，在 `label.fills` 填写本次原图实际出现的 RGB 列表；串标位数、前缀和字高仍需按样串校准。

单短横填充字形支持上沿对齐和中心对齐。先按上沿匹配，找不到完整串标时按中心匹配。`baseline_tolerance_pt` 限制对应基准的差值，同一组串标使用同一基准。

默认 `label.suffix_glyphs=0`，字形 run 只取“前缀字形 + 短横 + 串号位”，不把串号后的括号块数并入 token；此时块数由接入表或独立声明补齐。需要把括号块数作为字形证据时，设 `suffix_glyphs`（例如 `(17)` 用 3），默认 `id_pattern` 的第二捕获组会匹配括号内块数，`associate_labels` 将其写为 `plan_count`，编译时与追踪块数比较；仍以接入表或独立声明作为最终验收出处。

整册作业由 `extract` 统一准备和提取。首次提取会准备候选、检查缺项并冻结从原图独立读到的样串。需要补充证据时，从结果索引查看计数、定位和字形图谱，再运行 `extract`。可用 `pdf-native-access` 单独读原生接入表。内部准备目录的序列用于提取阶段。

先读 `preflight_report` 的分区计数。组件、走线、标签或表行数有差异时，只复查对应的画法和范围。用 `glyph-atlas.png` 一次确认模板字形并写入 `glyph-map.json`，格式如 `{"G3a91c2b4":"N","G7d0e4f18":"0","G18c2b7a9":"1","Gf4b6c1d2":"-"}`；同一轮图谱把近似字形聚成模板，ID 来自被选中的代表字形。同轮各页可以复用模板。裁框、提取页或字形距离改变后，代表字形可能变化，按新图谱核对映射。有歧义的模板留空，沿图谱标注的原图来源回查。必要时收紧 `glyph_distance` 以拆分相似模板。`build` 用字形序列和线迹距离配对标签；组件内部相交在 `prepare` 完成，二者共同编译。匹配未决时检查报告中的实际候选距离和原图位置。重号保留各自原文和物理线迹，原文组号保存在 `label_text`。如果原文组号与同一区域连续线迹的分组冲突，保留候选，物理 `group_id` 留空。缺少唯一串标或有组件重复归属时记录待复核。

转曲后的水平串标如果每个字形是独立的填充路径，用 `label.style="outlined_text"`。它从直线和三次 Bézier 轮廓生成字形图谱，按填色、基线和字符间距把相邻字形从左到右组成串标。按原图量测 `glyph_height_pt`（最小和最大字高）、`baseline_tolerance_pt`（基线容差）和 `character_gap_pt`（最大字符间距），填色可用 `fills` 指定。保留 `glyph_distance`、`match_distance_pt` 和 `match_margin_pt`，并用 `id_pattern` 的第一捕获组指定串号格式，例如 `(K[0-9]{2})`。图谱核对后通过 `review.glyph_map` 提交映射，流程自动解码同类串标。同一串号在多个设备重复时，可用 `label.group_id` 或分区的 `group_id` 标明设备组。

原生文字的字形显示正常、文字编码有误时，在此画法加 `label.outline_bounds_pt`，填写该提取区内串标所在的原页显示坐标框。准备阶段从 PDF 文字生成临时矢量字形，并只在该框内识别串标。结果按原页和字形合并框定位，原图组件、线迹和接入表仍用各自的原始证据。

串标直接印在扫描图像上时，用 `label.raster_outline_bounds_pt` 指定原页显示坐标框。框内灰度像素按明暗分离，连通笔画追踪为填充轮廓并保留字内孔洞。裁框应留出边距，并避开与字形相接的引线。扫描字形按灰度处理，沿用字高、基线、间距和串号格式配置。

#### 扫描单线图的组件和接线

对于串标在左、接线从左向右、MPPT 用右侧括线分组的单线图，同一参数组使用 `label` 和 `raster_wiring`。配置的裁框和量测值均用从原页回查的 PDF 显示坐标和点单位。

| `raster_wiring` 字段 | 填写依据 |
|---|---|
| `component_bounds_pt`、`component_size_pt` | 组件符号区及符号内轮廓的 `[[最小宽, 最大宽], [最小高, 最大高]]` |
| `port_bounds_pt`、`port_text_offsets_pt` | 括线竖段搜索区及相对于竖段向右的文字区 `[左偏移, 右偏移]` |
| `port_min_height_pt`、`port_arm_min_pt`、`port_max_gap_pt` | 实测括线竖段最小高度、两端横臂最短长度、竖段的最大缺口 |
| `row_tolerance_pt`、`trace_deviation_pt`、`max_gap_pt` | 串标与行的纵向容差、跟踪允许的行内偏移、相邻可见符号之间允许的短缺口 |
| `ink_threshold`、`port_ink_threshold` | 实测笔画像素灰度上限，取 1 至 255 的整数，数值小于上限的像素计为墨迹 |

框选组件区时给两侧走线留出余量。线迹切开符号内部时，只有同一外轮廓内的两块残片能组成符合尺寸的符号，且原图墨迹沿残片之间的线迹连续穿过符号并越过至少一侧边框，才恢复该符号。

末个可见符号到 MPPT 括线需要连续墨迹。两条候选线、端口多解或长断点要从报告回看原图。组件间允许的短缺口保存 `source_ref` 和 `length_pt`，草稿叠加使用橙框标出。整册复核确认可见成员、组串路线和接入后，可按 `completed_with_unresolved` 发布扫描单线图。扫描样串核对原图可见符号，实际组件数量和省略部分的串联关系需要独立原图证据。设备实名通过 `review.inverter_groups` 的原图证据绑定。

默认填充字形支持直线段、`qu` 和 `re`。描边字形用 `stroked_glyphs`，也可读取三次曲线 `c`。原图无法形成唯一字形时按 `review.labels` 补录。原生文字串标（`page.get_text`/`words` 可读）用 `"label": {"style": "native_text", "id_pattern": "([A-Za-z0-9]+)\\(([0-9]+)\\)", "match_distance_pt": 30, "match_margin_pt": 2, "group_id": "INVxx"}`：入口直接读 words 的串号和块数，不需要 glyph-map，也不会再报“no label glyph runs”。脚本也会尝试拼接 PDF 在同一文本行拆出的相邻两词，并保留两词的原文和合并框。通常第一捕获组是物理串号，第二捕获组可选，用于块数。需要从串号内读取设备组时，用命名捕获组 `group` 和 `count`。同一页多个区域重复 `S01` 时用 `label.group_id` 或 region 的 `group_id` 指定本区设备，避免每个串号各自成为一组。说明、备注或图签若是轮廓字形，`native_text` 读不到；按原图读取并用 `review.access`/`review.labels` 记录证据，不能把它们当串标。用 `extraction.calibration.access_tables` 关联原生接入表。平面注释或单线图明确列出逐串端口时，用 `review.access` 记录串标和端口的原图出处。没有逐串声明时保留未知 MPPT。

#### 人工判读串标：`review.labels`

串标位于标定框外、字形无法自动拆出，或原生接入表把同一组串编号写重时，不要直接修改 `work/raw/extraction_manifest.json`，也不要把整个接入表手动抄成 `review.access`。把人工判读结果写入 `review.labels`，入口按 `route_string_id`/`route_ref` 找到线迹、替换合成串号并写入证据。全部缺失串标都已用 `review.labels` 补齐后，可设 `review.labels_complete: true`；它会清除提取器留下的 partial 标记和“no label glyph runs”旧诊断，仍会按标签、块数、接入和未决项做完整校验。

下例的串号、图元序号和坐标均为合成数据。

```json
{
  "review": {"labels": [{
    "string_id": "QA02-03", "group_id": "QA02", "label_text": "QA02-03-MPPT2-5",
    "declared_module_count": 5, "mppt": "MPPT2",
    "route_string_id": "P1-wire7",
    "route_ref": {"page": 1, "seqnos": [24, 25]},
    "source_ref": {"page": 1, "bbox": [20, 30, 56, 36], "seqnos": [10, 11]},
    "access_ref": {"page": 2, "bbox": [60, 50, 80, 57]},
    "access_block_ref": {"page": 2, "bbox": [20, 35, 120, 70]},
    "association_basis": "第 1 页串标与第 2 页同组第 03 串、MPPT2 和 5 块组件的声明一致"
  }]}
}
```

`route_string_id` 用于尚未匹配到字形标签的合成线迹串号；也可用 `route_ref` 指明线迹出处。`source_ref` 是串标原图位置，`access_ref` 是接入表单元格，`access_block_ref` 是该表区块边界（要把这条人工串当作本区块 holdout 时填写）；有 `access_ref` 时会同时清掉该行的“无主接入行”待复核。`extract` 或 `finalize` 每次都从原始清单重放该记录，不需要手工改 raw；文档里的 `label_text` 保留原文，`string_id` 用归一化串号。原图证据能将重号串明确分到不同设备或阵列时，用 `route_string_id` 与原串标出处绑定原路径，填写有来源的 `group_id` 和唯一物理串号，并保留原文。重放只覆盖本次给出的字段：未提供 `group_id` 或 `count` 时保留原值。原图重号导致物理设备分组无法确认时，显式填写 `group_id: null`，保留串标原文和已确认路径。未提供 `mppt` 时保留已有端口。给出的 MPPT 与已有确认不一致时保留双方并标为 `conflict`。

### 多色分段组件、分片字形和 PDF 接入表

走线与标注应分别查原生图元。独立的 `f` 三角形走线用 `filled-triangles`，分片串标按同一位置的图元和字符间距判断。

组件外框由多个同色描边段组成时，用 `module.style="segmented_rectangles"`，以 `size_bands_pt` 填写短边和长边各自的允许范围。这种画法按四边闭合重建，支持不同描边颜色以及组件横放或竖放。按样串确认成员判定时，可用 `member_inset_pt`、`member_min_intersection_pt` 和 `member_max_center_offset_pt` 控制组件内缩、最小相交长度及最远中心距离。

对 `AA00-00-MPPT0-00` 这种定长的三短横分片标签，用 `label.style="fragmented_three_dashes"`。以一条完整串标量出 `pitch_pt`（相邻字符间距）、`glyph_height_pt`（字高，单个数值）、`dash_width_pt`（短横宽度范围）、`dash_max_height_pt`、`dash_baseline_tolerance_pt`。保留前述两个线迹匹配参数。脚本沿三处短横找齐字符，再把形状相近的字形合并到图谱一次复核。字形距离以本次图谱中相似字符能区分为准。分片扫描按固定的 `4-2-5-2` 字段长度寻找槽位。字段位数变化或串标截断时，优先用原生文字，否则按 `review.labels` 补录。

有原生文字的 `逆变器接入表格` 含 MPPT 和组串行时，在 `extraction.calibration.access_tables` 中登记该表，填写 `page`、`data_x_bounds_pt`（包含数据格网边界的 x 区间，右界必须越过最右分隔线）、`row_tolerance_pt`、`column_tolerance_pt` 和本次表内设备编号对应的 `inverter_id_pattern`。表名不同时填写原生文字 `title`。端子和块数行可选。平面原文与表内唯一记录一致时确认接入，重复编号、声明差异或未匹配行保留候选。

该解析器针对转置表结构：每个块以一行 `MPPT编号` 开始，其下另有 `MPPT端子编号`、`组串编号`、`组串块数` 三个行标题，数值列由竖向分隔线定位；一个标题段落只对应一个逆变器号，同 y 并排的多个块会报缺行标题，改用 `review.access`。分隔线默认按黑色、填充宽度小于 1pt 的矩形识别；原图使用其他颜色或更宽的分隔线时，在对应表项填写 `divider_fill`（RGB）和 `divider_max_width_pt`。常规列式接入表（表头在同一行、数据逐行）不要套用该解析器，改用 `review.access`。

原生表出现同一组内串号重号或漏号时，若主图串标已给出 MPPT 和块数，脚本会在同组内按 MPPT（和可用块数）唯一匹配表行；仍不唯一时对该行使用 `review.access` 或补读串标的 `access_ref`，不要把所有行都改成人工记录。

表头、列分隔或合并格无法稳定解析时，不强行套用 PDF 接入表解析器；改用 `review.access` 逐行记录主图串标、接入表原位置和关联依据，保留原文与候选。

### PDF 原图覆盖复核

调用 `view_evidence` 的 `draft_overlay` 并传原页 `page`。蓝线是组件轮廓，红线是提取线迹。原图取证使用同页的 `pdf_crops` 和 `pdf_objects`。

## CAD

用 `cad_view` 查看原图布局并裁区，用 `cad_entities` 按布局、图层、类型和文字筛查。图层和布局取自盘点结果。候选组件和走线计数覆盖全布局，多个图框须按串标锚点和原图范围区分。DWG 转换告警见报告。转换失败时使用当前原图的可读版本重新盘点。

1. 在已选定的图框内确认组件、接线和标注所在图层，再导出实体。导出整层时，仍按选定图框的坐标范围取用。相同串号出现在多处时，先按原生串标的句柄和 WCS 锚点定位各视图，再在候选主视图回看一条可从端点到端点逐块追踪的实际串。用同编号实体的平移或旋转关系排除重复组件，其他视图只用于核对。
2. 组件轮廓可来自 `INSERT` 块或闭合多段线。用图例、组件尺寸、形状、占用和局部渲染区分组件、压块、设备及基础。使用 `INSERT` 时，将块定义及嵌套块变换至统一坐标，区分阵列插入实例。导出的 `matrix44` 是 ezdxf 的变换矩阵行，保留块名和插入实体句柄。`discover` 的 `insert_candidates` 带 `samples` 锚点；端子块位于独立详图时，先比较锚点与线迹两端坐标，不要仅因块名出现在电缆层就选作 `terminal_blocks`。
3. 读取所有标注图层的 TEXT、MTEXT 和必要的块属性。串标可以和线迹同层，也可以分散在多层。接线由多条 `LINE`、多段线或弧段组成时，在样区量出端点容差，再沿相接端点和端子符号重建路径，保留每段句柄。证据使用 CAD 世界坐标 `drawing_xy`。多段线凸度非零的段按弧处理。核对 `INSUNITS` 和图上尺寸说明。
4. 将路径与组件多边形相交并沿路排序。斜桥穿过邻串组件时，回看两条线各自的经过位置、前后转接和已确认归属。只有图面证据支持时才把该交段当作桥接，不计入成员。跨实际间隙的边记录线迹出处。
5. 先锁定证据清楚的标签和路径，再处理未匹配项。平面图没有串标时，可用接入表中唯一未匹配的组串和同分组的原图线迹、端子、串长及排他覆盖建立候选。仅在候选充分且唯一时标为 `inferred`，保留待复核。

### DXF 单多段线组串

组件为闭合多段线、每串为一条直线段多段线、串标为 `分组-编号(块数)` 时，正式配置选 `cad_polyline`。范围和图层取自已确认的接线视图。端点为带圆的正负块时，在参数组的 `terminal_blocks` 填写按极性排序的块名。正负端子画在独立详图且没有落在源线迹端点时，路径按源线迹端点标为 `canonical`，后续用接入表核对 MPPT。比较 `discover` 提供的 `insert_candidates[].samples` 锚点和线迹端点，确认本区使用的端子。

用 `cad_entities` 和 `cad_view` 回看样区对象。选框时核对外侧组件轮廓和端子。出现 `unresolved.reason=clipped_by_bounds` 时，按 `entity_bounds` 回看裁切边界。属于同一接线视图的外侧轮廓或电缆需要纳入，再回查相邻图框和独立组件总数。全角括号由脚本归一化。端子按块内圆的实际位置匹配。串标分散在多个图层时，将各层都写入参数组的 `label_layer`。

在 `extraction.parameters` 中填写 `module_layer`、`wire_layer`、`label_layer` 和适用的 `terminal_blocks`。通过 `extract` 对本册已选图框统一提取。

组件首末顶点重合时可形成轮廓。按块内变换后的圆识别端子，导线可接圆心或圆周。串标到线迹的默认阈值是组件短边中位数的 1.5 倍，次近边际为 0.25 倍；串标在行端或密集区时，用 `label_distance` 和 `label_margin` 按本次原图量值覆盖。歧义项会记录 `distance`、`second_distance`、`margin`、`maximum_distance` 和 `minimum_margin`，用这些实际值校准。用串标包围框中心匹配接线，并用逐串块数和排他覆盖交叉校验。线迹在端部穿过邻串已归属组件时，提取器按排他归属排除这些组件，写入 `bridge_exclusions`；排除后与串标块数一致才输出 `traced`，否则保留未决。`label_layer` 可填写多个图层，允许与接线层相同。优先复核 `unresolved` 指向的实体。端点不唯一时看 `terminal_candidates`，串标近似或数量冲突时看 `label_candidates` 和 `module_intersections`，重复认领时看 `shared_entities`。相交长度和中心偏移用来定位斜桥掠过邻串组件的局部。

### CAD 逆变器接入表

在整个布局检索与主图组名一致的 `逆变器接入组串参数` 标题。表头组号支持字母、数字、`#` 和中文；组号必须与主图串标的 `group` 一致，不一致时保留未决或改用 `review.access`。表格为水平竖直 `LINE` 网格、原生文字含串号和 `块/串` 时，确认一张表的表头、文字图层和一组合并 MPPT 单元格，再批量执行。

用 `cad_entities` 查询 `TEXT`、`MTEXT` 并按原图串号或表头筛查。确定网格层和文字层后调用 `cad_access`，检查表行的 `count_candidates`、MPPT 候选和句柄。把确认的布局、`table_layer`、`text_layer` 和适用的 `line_tolerance` 写入 `extraction.access`。

表格以单元格边界区分串号、块数和 MPPT。MPPT 标签在单独一列、按纵向合并格居中排列时，按相邻标签 y 的中点分组；横向合并格则按单元格边界分组。分隔线可能画在其他图层：脚本只把 `table_layer` 的 LINE 当网格，识别不到时按标签中点回退，并在 `source.access_tables[].mppt_grouping` 标记 `vertical_label_midpoint`。回退要求标签在合并格内居中且行高一致，否则按原图核对或改用 `review.access`。接入表模板中未填写的 MPPT 空行仍计入 `identified_mppt_count`，但不会产生已确认组串，因此 `confirmed_mppt_count` 可能小于 `identified_mppt_count`；这不是解析缺失，按原表核对空模板格即可。合并格内有多个 MPPT 声明时保留候选，按 `source.access_tables[].ambiguous_mppt_cells` 中的行范围和边界句柄一次复核整个格。小计检测和逐串索引仍可使用原始候选。有输入端子列则按原图另行核对。只出现在表里的串号先进入复核，定位到唯一原图线迹后再加入拓扑。

表头组号只是分组键，不等于实名逆变器。确认设备和组号的对应关系后，在 `extraction.access` 中写入映射；未映射时接入行仍可确认 MPPT，但四级拓扑中的逆变器保持待确认：

```json
{
  "extraction": {"access": {"table_layer": "01", "text_layer": ["接入表文字"],
             "inverter_groups": {"01": "1#", "02": "2#"}}}
}
```

PDF 原生接入表以 `inverter_id_pattern` 命中的表头作为设备号。表头和实名设备不同时，在 `review.inverter_groups` 中填写有原图证据的映射。

### CAD 原图覆盖复核

用 `draft_overlay` 查看组件轮廓和提取线迹。用 `cad_view` 按 WCS 裁框看对应原图，并用 `cad_entities` 核对实体。

### 只复核未匹配的 CAD 电缆

入口在草稿或缺项结果中索引单区域单多段线 CAD 的 `cable_proposals`。提案排除已被独立线迹确认的组件，再用源线迹、端点和接入行比对。按 [CAD 候选叠加](agent-review.md#查看原件和候选) 核查相邻组串、桥接、端点与表行，用 `review.cable_acceptance` 提交本次提案摘要及已复核的唯一候选句柄。采纳的路径保留 `inferred` 状态，证据不足的候选继续保留。

### CAD 分段直线组串

当线迹是 `LINE` 或开放的直段多段线，样图确认可通过图层和 CAD ACI 颜色辨认时，使用 `cad_segmented` 模式。这一画法允许组件与线迹在同层。组件轮廓可以是 `closed` 多段线，也可以是首末顶点重合但未置 closed 标志的多段线；扫描按首末距离识别闭合。校准模块边长、真实电缆颜色、端点容差以及标签对第一和第二邻近线迹的距离。端点容差只决定相邻端点能否拼接，短于该容差的线段仍保留在路径中。组件中心距离和相交长度用于区分串联穿过与近边掠过。

串标文本先做 NFKC 归一化再匹配，全角括号、全角数字可按 ASCII 写参数组的 `label_pattern`；匹配成功后 `string_id` 使用归一化文本，`label_text` 保留原文。串标层混有轴线、房间名或说明文字时，先由 `scope.regions` 的裁框过滤框外文字；框内仍混排且已核对样例后，在参数组的 `label_unmatched` 填 `ignore`关闭非串标文字的未决项，默认 `issue` 用于抓格式错误。组级串长分布只作为人工核对依据，不自动展开成逐串 `count_claims`。

图纸说明提到“见组串编号”时，从接线样区读出实际编号，用 `cad_entities` 查 `TEXT` 和 `MTEXT`。例如数字和 PV 组成的串号，可在 `text_pattern` 中填写 `^[0-9]{2}PV[0-9]+$`。

在命名参数组中用 `module_size`、`size_tolerance`、`wire_color` 和 `join_tolerance` 表示量测结果。用 `min_intersection`、`max_center_offset`、`match_distance` 和 `match_margin` 约束路径和串标匹配。组件由 `INSERT` 表示时，用 `module_block` 指定已核实块名，`module_layer` 填插入实体所在层。工具将块内轮廓转换到 WCS，保留原插入句柄。

### 布局行/块图的清单流程

当页面只有组件矩形、串标和组串/汇流线，逐串线迹在接点符号处断开且间隙与邻串间距同量级时，不要用 `join_tolerance` 过连。按清单契约处理：

1. 用 PDF/CAD 模块提取或原图量测得到组件矩形、串标和接入行；组件 ID 加区域前缀，保证跨页唯一。
2. 按 y 行或矩形块分组；逐串要求“环内组件数 = 串标块数 = 接入表块数”三方一致，并满足组件排他。沿原图显示的线迹给出有序成员。只确认成员时用 `membership_only`。
3. 缺少描边串标、但接入行与剩余块唯一对应时，可标 `inferred` 并保留未决；不要把它改成 traced。
4. 每个提取区和每个接入块各留 holdout；整册提取后，检查 E = N − S、冲突 0、未归属 0。

不同页的串标画法分别绑定参数组。固定三短横解析器无法读取变长槽位时，在同一份整册清单内登记从原图能核实的各区关系。多区域清单的组件、串标和路径要保留实际原页或布局出处。

已有组级串长声明时，可用 `min_members` 排除明确短于该范围的辅助线迹。只有组级串长分布且未找到逐串线迹时，把分布保留在组级出处；进入组串清单的每条记录须能定位实际串标、线迹或表格行。端点没有原图极性证据时，路径采用规范顺序；CAD 采纳的局部提案默认按 `canonical` 输出，只有按正负极端子重排并保留方向证据时才应标 `verified_polarity`。

如果独立组件数正确但局部漏配，先查组级长度分布和未分配组件的源句柄。复核实际相交长度、组件中心偏移、串标到自身线迹的距离及次近差值。端组件可能只被线迹从中心穿过半块，折返画法也可能有更多偏移。以原图证据校准这些边界情况后重新批量运行。
