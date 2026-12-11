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
| `review` | 补读串标用 `labels`，接入用 `access`，实名设备映射用 `inverter_groups`，缺证或原图冲突用 `source_issues`，可附 `candidate_string_ids`。源图声明块数用 `declared_module_count`。描边字形用 `glyph_map` 直接提交本次映射对象。CAD 唯一提案用 `cable_acceptance` 提交 `proposal_sha256` 和 `handles`。当解析表明确记录某串 MPPT 未决时，`review.access` 要确认该串 MPPT 必须同时给出 `field_refs.mppt` 的单元格定位；只引用行或表头会保留未决，不会覆盖解析结论。 |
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

- 配置或持久结果发生变化时，一次提交使 `task_revision` 增加 1。仅改配置也增加版本，空操作保持原版本。
- `expected_task_revision`（`extract`/`finalize`/`advance` 均可传）用于乐观锁：与当前值不符时以 `stale_revision`、`field=expected_task_revision` 拒绝，并返回当前 `task_revision` 供重试；不符时不会执行引擎。
- `request_id`（同上三个工具）用于去重，并且只对应同一份请求内容。相同内容重试时返回当时保存的完整答复，含 `advance` 的阶段和工作项，并标 `deduplicated=true`；同一 ID 换了内容会被拒绝为 `invalid_config`、`error.field=request_id`，不会返回旧回执。保存最近 20 条未被拒绝的调用。
- `review_work.work_id` 是逻辑工作项标识，`review_work.work_revision` 绑定该决策的全部输入（条目标识与 `revision`、`requests`、待取证据、原件摘要、草稿指纹、`task_revision`）。按 `work_id` 缓存、按 `work_revision` 失效。
- `view_evidence_batch` 的 `evidence_records` 是统一证据记录：`kind`、`source_sha256`、`source_ref`（原件 ID、页或布局、坐标系、区域），以及请求能指认关系时附带的 `relation`（如 `string_id`）。字段行、图元或实体的精确定位仍使用原响应中的 `source_ref`。批量取证是整批成功后才登记账本；任一项失败不会把前面的项记成已取。`review_work.items[].evidence` 分别记录 `fetched`、`remaining` 与 `submitted`；服务端只能验证“取过”和“提交过”，不能把“看过”当成已核。
- `advance` 在单个任务锁内判断下一步、执行需要的提取和发布、生成工作项，并一次提交。
- 任一执行步骤失败时，恢复此前的任务配置、结果索引、草稿、留样冻结及引擎的可变产物。按内容寻址的几何准备缓存与已提交的发布可以继续使用。
- 提交开始前建立恢复日志。进程在提交点之前退出时，下次访问同一任务先恢复此前结果和发布指针。提交点之后退出时，用相同 `request_id` 取回已保存的回执。

## 状态与交付

工具返回结构化结果和 `result_path`。服务端保存 `result.json`。按 `status` 和 `next_action` 推进。

| `status` | 后续操作 |
|---|---|
| `needs_input` | 按 `diagnostics` 和 `next_action.fields` 补齐。通常重复 `extract`。若 `next_action` 为 `null` 且 `stage=blocked`，按 `review_work`/诊断给出的字段提交有定位的未决或 blocker，不要重复同一调用。 |
| `needs_review` | 全册草稿可读。按 `review_queue` 集中取证，完成整册复核后提交 `finalize`。 |
| `completed` | 审计一致，交付门禁通过。 |
| `completed_with_unresolved` | 审计一致，交付已证实的关系以及未决项或未通过的门禁。 |
| `failed` | 输入、执行或审计失败，诊断指出阻碍。 |

完成时 `next_action` 为 `null`。从 `result.json` 的 `publication_id` 和 `artifacts` 读取同次发布的两份文件。

`extract`、`finalize` 和 `advance` 的请求状态由 `request_status` 表示。`applied` 表示配置变化已提交，`observed` 表示本次沿用现有配置，`rejected` 表示请求未通过校验，`failed` 表示执行失败并恢复此前状态。`config_applied` 表示配置是否改变，`task_status` 和 `task_revision` 表示该请求结束时的有效任务状态与版本。失败或拒绝时 `error` 给出 `code`、`message`、`field`（如 `holdouts.samples.0.label_ref`）与 `retryable`。

发布必须有整册复核：`whole_book` 缺失时 `finalize` 返回 `needs_input` 与 `whole_book_required`，`next_action.action` 为 `advance`；MCP 在 `discover` 时写入默认级别 `{guided: true, source_first: true, observation_first: true, policy_version: 2}`（source-first，正式级别），较轻级别必须在任务开始前显式声明（见下表），开始后只能加强。`observation_first` 与 `policy_version` 由服务端登记，客户端不能修改；没有 `policy_version` 的旧任务按版本 1（legacy）执行，不会静默切换。门禁与质量级别记在交付物里：`result.json.quality_level` 为 `source_first` / `guided` / `whole_book` / `engine_only`，`result.json.gates_not_checked` 与 `report.coverage.gates` 中的 `not_checked` 表示该门禁本次未判定。

新任务另有服务端登记的 `whole_book.observation_first` 与 `whole_book.policy_version`。逐页二读后先提交原图的 `observed_string_id`、各项观察及其定位，再查看逐串差异和普查对账。缺路径或顺序时，提交 `member_refs` 和 `path_unresolved`，后者含 `field`（`route` 或 `order`）、`reason` 与已查的 `source_refs`。已证实成员、逆变器和 MPPT 可以保留，未证实的串联边保持空。旧任务没有 `policy_version` 时沿用版本 1 的复核策略，不会被新引擎静默升级。

扫描件在等待原图观察期间，`preflight_report` 保留走线行的原图定位，暂缓公开解析出的组件和 MPPT 匹配。逆变器无法确认时，逐串观察填 `inverter_id: null` 和 `inverter_refs: []`，并用 `mppt_unresolved` 记录原因和查过的位置。已核实的成员和顺序可随带未决发布交付。

| quality_level | 配置 | 复核强度 |
|---|---|---|
| `source_first` | `guided: true, source_first: true` | 逐页二读 + 逐串原图独立顺序（`ordered_module_refs`/`ordered_module_points`） |
| `guided` | `guided: true, source_first: false` | 逐页二读 + 逐串沿用草稿成员（`module_ids`/`verified`） |
| `whole_book` | `guided: false, source_first: false` | 仅页登记 + `census`/`access_checks`/`verified` |
| `engine_only` | 任务无 `whole_book` | 仅引擎级校验（自行构造的 CLI 任务） |

- `topology.json` 保存整册四级关系、原图证据、候选和未决。物理组串键为 `string_id`，印刷重号用 `original_string_id` 回查。声明数为 `declared_module_count`，提取数为 `module_count`。未知单值为 `null`。顺序未知时 `ordered_module_ids` 为 `null`，已证实的成员在 `member_ids`。
- `report.json` 保存 `coverage`、`validation` 和 `audit`。门禁区分 `pass`、`fail`、`not_checked` 和 `not_applicable`，保留整册范围、普通留样、独立留样、直流、电气和原图计数。`scope`、`holdout`、`dc`、`source_count` 不通过会阻止正式发布；`electrical` 与 `independent_holdout` 允许按 `completed_with_unresolved` 交付，但失败状态必须保留。单条关系缺逆变器证据不再阻断整册：已证实成员照常交付，逆变器/MPPT 置 `null`，并在 `topology.unresolved` 写入带 `source_refs` 和影响范围的 `inverter_unresolved`；只有整册范围、身份或审计失败才禁止发布。手工清单的范围或独立留样可以记录 `not_checked`，并按带未决交付。查看 `audit.paths.unavailable` 可定位缺少路径几何复算的组串。
- 草稿和准备报告可用 `read_artifact` 读取。原图裁图和叠加由 `view_evidence` 按需返回。发布目录的 `provenance/` 保存可复算快照。

历史复查用 `read_artifact` 的 `audit` 用途，传入任务 ID 和发布 ID。复算使用指定发布的快照及登记的原件，交付索引也只核对该发布的条目。参见 [JSON Schema](io-schema.json)。
若发布之后提取引擎发生过变化，`audit` 会报 `engine_changed` 并只校验登记的证据与产物哈希，不再做逐字节重算，也不会给出串级 `stale` 结论。
