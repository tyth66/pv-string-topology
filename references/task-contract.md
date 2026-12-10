# 整册任务契约

## 输入

`discover` 接收当前项目中的原图路径，返回 `task_id`。用同一个 ID 调用 `extract` 和 `finalize`，通过 `config` 提交下列范围、参数、留样和复核字段。服务端按原件保存同一份任务配置和独占的输出目录。

| 字段 | 用法 |
|---|---|
| `source`、`reference_sources` | 主图固定 ID 为 `main`。调用 `discover` 时传 `reference_sources: {"access_table":"access.pdf"}`。服务端记录原件摘要。主 DWG 转换件 ID 为 `drawing`，参考 DWG 转换件 ID 为来源 ID 加 `.dxf`。 |
| `scope.regions` | 覆盖每页或布局，逐区登记 `decision` 和 `reason`。提取区必须提供原图 `source_refs`。`evidence` 可记录 `labels`、`series_wiring` 和 `string_access`，取值为 `present`、`absent` 或 `unchecked`。提交 `present` 或 `absent` 时提供原图定位。`extract` 隐含 `series_wiring: present`。PDF 用 `pages` 和可选 `bounds_pt`，CAD 用 `layout` 和提取区 `bounds`。用 `remainder: true` 记录框外用途。用 `parameters` 指定提取区的参数组。 |
| `extraction.mode`、`extraction.parameters` | PDF 默认使用 `pdf`。CAD 选择 `cad_segmented` 或 `cad_polyline`。按名称登记参数组，同画法的接线区可复用同一组。页、布局和裁框由范围决定展开。 |
| `extraction.calibration`、`extraction.access` | PDF 使用描边字形串标时提供 `calibration.glyph_distance`。可配置 `calibration.access_tables`。CAD 的接入表使用 `access`。独立表用 `source_id`。可在 `extraction.expected_counts` 写经原图独立核对的总量。CAD 可向 `discover` 传 `label_pattern`。 |
| `holdouts` | `calibration_string_ids` 记录参与定参的串号，`samples` 记录事前独立预期，`access_blocks` 可显式登记有逐串声明的表块。样串用 `label_ref`、`route_ref`、`ordered_module_refs` 和适用的 `access_ref`。PDF 也可填写组件的 `ordered_module_points`，入口解析成原图定位。 |
| `review` | 补读串标用 `labels`，接入用 `access`，实名设备映射用 `inverter_groups`，缺证或原图冲突用 `source_issues`，可附 `candidate_string_ids`。源图声明块数用 `declared_module_count`。描边字形用 `glyph_map` 直接提交本次映射对象。CAD 唯一提案用 `cable_acceptance` 提交 `proposal_sha256` 和 `handles`。 |
| `extraction.manifest` | `manual_image` 和 `manual_pdf` 直接提交按[清单契约](manifest-format.md)录入的清单对象，直接在清单修订证据。位图按原像素 `image_px`，PDF 整册几何使用 `drawing_xy` 并保留每条证据的实际页码和显示坐标。手工 PDF 仍逐页登记全册范围。 |

例如，两个同画法的 PDF 接线页可登记为一条范围决定。下列片段展示绑定方式，量测参数按实际原图填写。

```json
{
  "scope": {"regions": [{
    "pages": [2, 3],
    "decision": "extract",
    "reason": "两页各有独立串联线迹",
    "evidence": {"labels": "present"},
    "source_refs": [{"page": 2, "bbox": [20, 30, 80, 50]}, {"page": 3, "bbox": [20, 30, 80, 50]}],
    "parameters": "wiring"
  }]},
  "extraction": {
    "parameters": {"wiring": {
      "module": {"size_pt": [20, 10], "stroke": [0, 0, 1], "size_tolerance_pt": 0.05},
      "cable": {"encoding": "stroked-polylines", "stroke": [[0, 0.5, 0]], "width_range": [0.49, 0.51],
                "min_span": 10, "join_tolerance": 0.05},
      "label": {"style": "native_text", "id_pattern": "([A-Z][0-9]+-[0-9]+)",
                "match_distance_pt": 25, "match_margin_pt": 1}
    }}
  }
}
```

PDF 证据用从 1 起算的原页、显示坐标框和适用的 `seqnos` 或 `path_items`。CAD 用布局和 `entity_handles`，可附图层。位图用原像素框。独立文件的证据用已登记的 `source_id`。省略时指本次提取图，DWG 为登记的转换件。

## 状态与交付

工具返回结构化结果和 `result_path`。服务端保存 `result.json`。按 `status` 和 `next_action` 推进。

| `status` | 后续操作 |
|---|---|
| `needs_input` | 按 `diagnostics` 和 `next_action.fields` 补齐。通常重复 `extract`。 |
| `needs_review` | 全册草稿可读。按 `review_queue` 集中取证并提交 `finalize`。 |
| `completed` | 审计一致，交付门禁通过。 |
| `completed_with_unresolved` | 审计一致，交付已证实的关系以及未决项或未通过的门禁。 |
| `failed` | 输入、执行或审计失败，诊断指出阻碍。 |

完成时 `next_action` 为 `null`。从 `result.json` 的 `publication_id` 和 `artifacts` 读取同次发布的两份文件。

- `topology.json` 保存整册四级关系、原图证据、候选和未决。物理组串键为 `string_id`，印刷重号用 `original_string_id` 回查。声明数为 `declared_module_count`，提取数为 `module_count`。未知单值为 `null`。顺序未知时 `ordered_module_ids` 为 `null`，已证实的成员在 `member_ids`。
- `report.json` 保存 `coverage`、`validation` 和 `audit`。门禁区分 `pass`、`fail`、`not_checked` 和 `not_applicable`，保留整册范围、普通留样、独立留样、直流、电气和原图计数。手工清单的范围或独立留样可以记录 `not_checked`，并按带未决交付。查看 `audit.paths.unavailable` 可定位缺少路径几何复算的组串。
- 草稿和准备报告可用 `read_artifact` 读取。原图裁图和叠加由 `view_evidence` 按需返回。发布目录的 `provenance/` 保存可复算快照。

历史复查用 `read_artifact` 的 `audit` 用途，传入任务 ID 和发布 ID。复算使用发布快照及登记的原件，当前任务结果继续保留。参见 [JSON Schema](io-schema.json)。
