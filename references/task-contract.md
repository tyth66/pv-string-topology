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

## 工具边界

MCP 的输入输出都按固定模型校验，schema 由服务在 `list_tools()` 中公布：返回值是 `TaskResult`（`status`、`diagnostics`、`next_action`、`artifacts`、`review_work` 与请求级 `request_status`/`config_applied`/`task_revision`/`error`），`read_artifact` 是 `ArtifactResult`（`data` 加 `total`/`offset`/`next_offset` 分页信息），两个取证工具是 `EvidenceResult`（`images` 描述随附的图片块）。输入侧 `config` 按 `TaskConfig` 校验，`review` 下的 `whole_book`、`page_checks`、`string_checks`、`holdouts.samples` 都是键名封闭的模型：写错字段会以 `invalid_config` 与 `error.field`（例如 `review.whole_book.page_checks.0.wirings`）拒绝，不会被静默丢弃。

## 错误码

协议错误（`isError=true`）与业务拒绝/失败共用同一个信封：`request_status`、`error{code,message,field,retryable}`，以及 `status`/`diagnostics`。调用方按 `error.code` 分流、按 `error.field` 定位到具体嵌套字段，不必解析文本。

| code | 含义 | 典型 `field` |
|---|---|---|
| `invalid_config` | 参数或请求结构不合法（未知字段、类型错误、缺必填） | `bogus`、`review.whole_book.page_checks.0.target`、`request.image.roles` |
| `source_invalid` | 原件缺失、损坏或格式不符（`retryable=false`） | `source` |
| `source_changed` | 原件与任务登记的摘要不一致（`retryable=false`） | `source` |
| `artifact_not_found` | 该 role 的产物尚未生成 | `role` |
| `invalid_section` | `section` 路径在文档中不存在 | 失败的路径段 |
| `stale_revision` | 提交的复核基于过期修订号 | `review.whole_book` |
| `evidence_missing` | 组串仍缺复核所依赖的原图证据 | `review.whole_book` |
| `engine_timeout` | 底层处理超时 | — |
| `audit_failed` | 发布复算与交付件不一致 | — |
| `engine_error` / `invalid_input_or_io` | 执行失败，消息给出原因 | — |

## 版本、幂等与并发

- `task_revision` 统计**已提交的变更**（配置或持久结果发生变化）而非调用次数：什么都没变的一次 `advance` 不会抬高它。
- `expected_task_revision`（`extract`/`finalize`/`advance` 均可传）用于乐观锁：与当前值不符时以 `stale_revision`、`field=expected_task_revision` 拒绝，并返回当前 `task_revision` 供重试；不符时不会执行引擎。
- `request_id`（同上三个工具）用于去重：同一个 `request_id` 第二次调用直接返回第一次记录的答复并标 `deduplicated=true`（只记录未被拒绝的调用，保留最近 20 条）。
- `review_work.work_id` 是逻辑工作项标识，`review_work.work_revision` 绑定该决策的全部输入（条目标识与 `revision`、`requests`、待取证据、原件摘要、草稿指纹、`task_revision`）。按 `work_id` 缓存、按 `work_revision` 失效。
- `advance` 在**单个任务锁**内完成「判定 → 执行 → 读复核报告 → 必要时二次 `finalize`」，不会与其他写者交错（该锁对持有线程可重入）。
- 候选配置失败时，事务回滚覆盖 `result/` 下的**索引与索引引用的产物**：新建的文件被删除、被覆盖的字节被还原、`result.json` 回到上一次；引擎临时区 `result/work/engine/**`（按内容寻址的缓存）保留。`publications/` 只由成功的 `finalize` 写入且按发布 id 寻址，因此还原后的索引不可能指向被改写的发布。

## 状态与交付

工具返回结构化结果和 `result_path`。服务端保存 `result.json`。按 `status` 和 `next_action` 推进。

| `status` | 后续操作 |
|---|---|
| `needs_input` | 按 `diagnostics` 和 `next_action.fields` 补齐。通常重复 `extract`。 |
| `needs_review` | 全册草稿可读。按 `review_queue` 集中取证，完成整册复核后提交 `finalize`。 |
| `completed` | 审计一致，交付门禁通过。 |
| `completed_with_unresolved` | 审计一致，交付已证实的关系以及未决项或未通过的门禁。 |
| `failed` | 输入、执行或审计失败，诊断指出阻碍。 |

完成时 `next_action` 为 `null`。从 `result.json` 的 `publication_id` 和 `artifacts` 读取同次发布的两份文件。

每次调用都带请求级字段，和任务状态分开：`request_status` 为 `applied`（配置已写入）、`observed`（只读执行，未改配置）、`rejected`（配置未通过校验，未写入）或 `failed`（本次执行失败，未写入）；`config_applied` 表示本次配置是否落盘；`task_revision` 是任务的配置修订号，每次成功写入 +1；`task_status` 是**调用结束后仍然有效**的任务状态（失败时即上一次成功状态）；失败或拒绝时 `error` 给出 `code`、`message`、`field`（如 `holdouts.samples.0.label_ref`）与 `retryable`。配置在写入前完成校验：结构不合法的补丁被拒绝，任务目录保持不变。

发布必须有整册复核：`whole_book` 缺失时 `finalize` 返回 `needs_input` 与 `whole_book_required`，`next_action.action` 为 `advance`；MCP 在 `discover` 时写入默认级别 `{guided: true, source_first: true}`（source-first，正式级别），较轻级别必须在任务开始前显式声明（见下表），开始后只能加强。门禁与质量级别记在交付物里：`result.json.quality_level` 为 `source_first` / `guided` / `whole_book` / `engine_only`，`result.json.gates_not_checked` 与 `report.coverage.gates` 中的 `not_checked` 表示该门禁本次未判定。

| quality_level | 配置 | 复核强度 |
|---|---|---|
| `source_first` | `guided: true, source_first: true` | 逐页二读 + 逐串原图独立顺序（`ordered_module_refs`/`ordered_module_points`） |
| `guided` | `guided: true, source_first: false` | 逐页二读 + 逐串沿用草稿成员（`module_ids`/`verified`） |
| `whole_book` | `guided: false` | 仅页登记 + `census`/`access_checks`/`verified` |
| `engine_only` | 任务无 `whole_book` | 仅引擎级校验（自行构造的 CLI 任务） |

- `topology.json` 保存整册四级关系、原图证据、候选和未决。物理组串键为 `string_id`，印刷重号用 `original_string_id` 回查。声明数为 `declared_module_count`，提取数为 `module_count`。未知单值为 `null`。顺序未知时 `ordered_module_ids` 为 `null`，已证实的成员在 `member_ids`。
- `report.json` 保存 `coverage`、`validation` 和 `audit`。门禁区分 `pass`、`fail`、`not_checked` 和 `not_applicable`，保留整册范围、普通留样、独立留样、直流、电气和原图计数。手工清单的范围或独立留样可以记录 `not_checked`，并按带未决交付。查看 `audit.paths.unavailable` 可定位缺少路径几何复算的组串。
- 草稿和准备报告可用 `read_artifact` 读取。原图裁图和叠加由 `view_evidence` 按需返回。发布目录的 `provenance/` 保存可复算快照。

历史复查用 `read_artifact` 的 `audit` 用途，传入任务 ID 和发布 ID。复算使用发布快照及登记的原件，当前任务结果继续保留。参见 [JSON Schema](io-schema.json)。
若发布之后提取引擎发生过变化，`audit` 会报 `engine_changed` 并只校验登记的证据与产物哈希，不再做逐字节重算，也不会给出串级 `stale` 结论。
