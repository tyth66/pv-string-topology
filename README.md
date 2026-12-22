# 光伏电气拓扑提取

`pv_topology` 从一册 PDF、DXF 或 DWG 施工图及本次指定的参考图中提取逆变器、MPPT、端子、组串和组件关系。一个任务处理一册图纸，所有区域汇入同一份整站拓扑。

- [光伏电气拓扑整体架构](docs/光伏电气拓扑整体架构.md)（当前实现的分层、运行时、数据与基础设施）
- [自动复核与自动修复](docs/自动复核与自动修复.md)（复核组、原图图集、review_ref、自动修复与择优）
- [光伏电气拓扑统一架构与重构设计方案](docs/光伏电气拓扑统一架构与重构设计方案.md)（目标架构、设计决策与迁移验收目标）
- [统一架构迁移验证记录](docs/archive/统一架构迁移验证记录.md)（旧路径退出证据、2.0 切换与真实图册对照）
- [R10 真实图册对照评测](docs/R10真实图册对照评测.md)（真实图册的自动修复 A/B、真实模型消耗与自主性首轮实测）
- [自主智能体架构与交付边界](docs/自主智能体架构与交付边界.md)（自主智能体的目标、当前实现与交付边界）
- [光伏电气拓扑统一数据契约与字段规范](docs/光伏电气拓扑统一数据契约与字段规范.md)（2.0 字段、证据、接口与存储规则）
- [光伏电气拓扑提取架构](docs/archive/光伏电气拓扑提取架构.md)（2026-12-15 包迁移阶段历史记录）
- [自主专业能力积累、验证与演进架构](docs/光伏电气拓扑自主专业能力积累、验证与演进架构.md)（跨任务能力验证与晋级目标）
- [专业工具操作说明](SKILL.md)

依赖方向为 `pv_service → pv_agent → pv_topology`。MySQL 保存任务、恢复指针、调用预算及发布和预览索引，MongoDB 保存输入登记和 `MongoDBSaver` 检查点，Redis 负责队列、缓存和任务锁，MinIO 保存原图、工作文件和发布对象。基础 MCP 验证环境为 Python 3.14，服务与自主智能体支持 Python 3.11 及以上。

## 任务调查与核验

- 自主运行时程序按原图信号将确定用途写入 `units.json`，标记 `origin=automatic`，不生成实看记录。新任务只要已定位接线或接入表，就在调用模型前提取并保存工作稿。仅编号区待核的接线页先测走线，仍列入 `pending_units`。待核期间智能体仅调查原图，不能查看工作稿或后台试算。分类变更使旧工作稿失效，补齐分类后调用 `extract` 复用未变区域。全册均自动分类、试算范围和数量一致、每串成员与编号绑定均获原图支持、没有待复核问题时，程序直接申请交付，仍执行原图回放和契约验收。通过后写入 `accepted.json`，`provenance.model` 为 `null`。存在疑点时，主智能体接收已有结果摘要和局部复核范围。已定位接线页只需核对编号区是否为图例，保留整页接线需非叠加原图完整覆盖指定裁片且 `scale >= 1`。其他待查单元及改判需整幅实看，每批最多八个单元。用 `classify_units(units=例外页, groups=[{"unit_ids":["P1","P2"],"decision":共同分类}])` 批量保存。原图证据不足时再查询局部图元。PDF 概览（`scale < 1`）不能单独支撑阵列和线路页分类、预期串数变更或关系修订。
- PDF 按原文件识别接线页。发现结果的 `topology_page_candidates` 列出首测页，`wiring_review_pages` 保留证据不足的页面。CAD 依据同一图框内的标题、组件和串号生成 `signals.wiring_frames`。仅指定接线角色时默认使用这些范围，显式提交的 `regions` 优先。接入表独立选区。首测完成后，`first_trial.wiring_review` 列出待核对的单元及接线试算未完成的单元。保留全册覆盖和交付校验。
- 无原生文字的矢量 PDF 会按图框分隔线定位图名栏，用 PyMuPDF 在本地识别小范围文字。`signals.vector_title` 保存用途关键词和原图坐标。OCR 用于图名分类和核读图例中的设备类型。设备编号、组串编号和接入行由图元或文字层读取。支架、接地等平面图需与同册接线页逐个匹配组件位置，冲突或缺证时仍交给智能体。中文识别使用本机的 `chi_sim.traineddata`，可用 `TESSDATA_PREFIX` 指定其所在目录。没有语言数据时仍执行几何识别，保留未判明的页面。
- 逐串查看 `label_binding_status`。程序从原图文字框、走线和附近组件轮廓独立定位路径，并比较完整成员集合。`supported` 表示绑定获支持，`conflict` 表示指向另一条路径，必须纠正后交付。`insufficient` 表示证据不足，禁止自动交付。编号绑定与成员集合、串联顺序分别验收。
- 反向检查保留所有原图观测。当支架图与接地图均自动匹配同一接线页、无串标、相同的平行双线分居组件两侧，且覆盖正式提取的每块组件恰好一次时，将这些双线作为支架线记录在 `reverse_check.mounting_rails_by_unit`。未配对的线段继续接受漏接检查。
- 无原生文字的 PDF 接入表支持逐字填充的矢量轮廓，要求有可识别的表名、按行排列的表头及窄矩形分栏线。程序在本机用字形模板读取逆变器编号、MPPT、端子、组串编号和块数，保留原图坐标及图元序号。轮廓字不计入原生文字数。串号缺字或与逆变器分组冲突时保留疑点。
- 后台自动测量接线和接入表。全册分类完成时冻结初始判断，返回 `first_trial` 差异。若状态为 `running`，仍可发起原图查看和分类；后台测量与前台工具共用同一单线程执行器，前台调用会等待当前测量批次完成，读取候选时再等待全部后台测量完成。可用 `read_artifact(role="first_trial", page=1)` 查看候选。程序或主智能体写入工作版本后才生成预览。`read_artifact(role="station", page=1)` 提供当前领域模型的逐串查询。通过 `read_artifact(role="topology", page=1)` 取得 `string_uid` 后，可直接用 `read_artifact(role="station", string_id=string_uid)` 查询单串及对应原图证据。
- `extract` 返回 `review` 和 `automatic_repairs`。程序按共享业务对象和证据位置生成复核组，并自动采用唯一、无退化的确定性修复；当前覆盖局部组件归属纠错、原图唯一顺序修复、重复成员清理、线路短断点拼接、标签与线路重新匹配、组件漏识别补偿和接入表 MPPT/端子错列重校准；路线规则保留组串电气连接、设备关系和已有原图支持的连接，接入表重校准只允许目标接入行的 MPPT/端子按原单元格重映射并携带单元格 `source_ref`；正式 PDF 读表器保留错列单元格供规则判断，未消歧前异常接入字段保持未决且异常值不进入正式设备清单（结构异常导致站级关系未生成时使用原始接入观测建立可比基线）。用 `review_evidence(groups=[...], mode="original"|"comparison", page=1)` 获取关联原图或对比图集及 `review_ref`；只有实际返回、非叠加且清晰度足够的原始瓦片登记为正式证据，低分辨率瓦片标记为概览且和高清引用互不覆盖。`unresolved_group` 可省略 `review_ref` 自动累计本任务当前版本已查看的原始图集，也可传单个引用或引用列表；对比图集不能关闭问题。完整复核组用 `read_artifact(role="review_groups", page=N)` 分页读取，`ready_for_decision` 同时要求证据完整且该组允许保留未决；覆盖统计与正式未决证据校验使用同一规则。直接调用或 Python 使用 `config.auto_repair`，Gateway 使用 `extraction_config.auto_repair`，可按 `repair_id` 否决或关闭自动修复。详见[自动复核与自动修复](docs/自动复核与自动修复.md)。
- `reverse_check` 分开统计完整成员集合与走线顺序。`membership_supported`、`membership_ambiguous`、`membership_insufficient` 分别表示原图支持、归属有争议和证据不足的组串数。逐串查看 `membership_reverse_status`。原图连续路径须独立覆盖相同的组件集合，且无跨串、未匹配轮廓或重复归属。总图与分图各自核对。几何支持数不能代表准确率。
- `reverse_check.auxiliary_paths` 记录 PDF 原图中已核实的辅助线。`locations` 按页面和轮廓范围去重，`paths` 统计这些位置的候选路径，`by_unit` 和 `by_kind` 按位置计数。原图观测保留判断依据和图元序号。参考页仍逐条检查表格分隔线、标注、带压块的导轨和安装构件。接线页只排除有双向密集斜纹及内外框的窄带或实心条，且短边须小于本页所有已测组件短边的 75%。同一位置有未解释路径、命中组件或与串号重叠时保留核查。
- `reverse_status` 保留相邻边核验结果。完整成员一致、串联顺序未给出或有多解时，设备关联使用成员反核结果，保留未决顺序，仅记录有共同支持的相邻边，无需为顺序单独派发复核。提交的顺序与唯一原图路径直接矛盾时仍须修正。跨串或断线时保留候选成员，`relations.series[].membership.status` 为 `unresolved`，分配数不等于已确认数。
- Python、MCP、Gateway 和服务固定使用 2.0。直接调用工具时从当前任务和原图生成站级输入。本地命令与服务在原图调查前绑定任务标识、输入文件、预期数量和创建时间。后台试提取与正式提取共享区域测量规则。结构化修订的组件目标和 `module_updates` 可使用 `module_uid`，同时提供 `module_id` 时须指向同一组件。
- 验收生成 `StationSnapshot`，工作区 `accepted.json` 只保存验收凭据。恢复时核对来源和选择，重新验收并比对版本。正式包由该快照生成，发布前检查任务输入与快照摘要。
- 服务将不可变工作清单和内容对象写入 MinIO，SQL 在当前执行轮次内更新恢复指针。模型和工具预占计数独立于快照。正式发布清理恢复指针及工作对象，保留调用计数。

## 源码启动

以下命令在仓库根目录执行。`--no-install-project` 只同步锁定依赖，项目代码由仓库根目录直接导入。

```bash
uv sync --frozen --extra service --no-install-project
.venv/bin/python -B -m uvicorn pv_service.api:app --host 0.0.0.0 --port 8000
.venv/bin/python -B -m celery -A pv_service.worker:celery_app worker --loglevel=INFO --concurrency=2
.venv/bin/python -B -m pv_topology.interfaces.mcp_server --professional
```

基础 MCP 环境使用 `uv sync --frozen --extra mcp --no-install-project`，启动时省略 `--professional`。Gateway 在 Worker 进程内直接调用 Python 专业工具，每个任务共享一个 TaskStore 和选定的领域快照。外部 MCP 单独启动。

MCP 使用 stdio。在客户端中把路径替换为项目目录和该目录的 `.venv`：

```toml
[mcp_servers.pv_topology]
command = "/path/to/repo/.venv/bin/python"
args = ["-B", "-m", "pv_topology.interfaces.mcp_server"]
cwd = "/path/to/repo"
```

### 配置

服务与智能体统一读取 `PV_` 环境变量。模块导入不加载完整必填配置，API 处理请求或 Worker 执行任务时才构造 `ServiceSettings`。运行日志和任务状态只保留脱敏信息。

Worker 单独读取 `PV_CELERY_QUEUE`、`PV_JOB_MAX_RETRIES`、`PV_JOB_RETRY_BASE_SECONDS`、`PV_JOB_LOCK_TTL_SECONDS`、`PV_JOB_CACHE_TTL_SECONDS` 和 `PV_WORK_SAVE_INTERVAL_SECONDS`。这些参数不经过 `ServiceSettings`；其中后五项由 `worker.py` 直接读取环境变量，非法值回退默认值。

| 环境变量 | 用途 |
|---|---|
| `PV_DATABASE_URL`、`PV_REDIS_URL` | SQLAlchemy 关系库（服务选型为 MySQL）和 Redis 连接 |
| `PV_MONGODB_URI`、`PV_MONGODB_DATABASE` | MongoDB 连接与数据库名，默认 `pv_topology` |
| `PV_MINIO_ENDPOINT`、`PV_MINIO_ACCESS_KEY`、`PV_MINIO_SECRET_KEY`、`PV_MINIO_SECURE`、`PV_MINIO_BUCKET` | MinIO 连接、TLS 和桶 |
| `PV_WORK_ROOT`、`PV_API_TOKENS` | 服务端工作目录根路径和 Bearer token 映射 |
| `PV_MAX_UPLOAD_BYTES`、`PV_MAX_REFERENCES`、`PV_MAX_PAGE_SIZE` | 单文件上限默认 64 MiB，参考图数默认 16，分页上限默认 200 |
| `PV_CELERY_QUEUE`、`PV_JOB_MAX_RETRIES`、`PV_JOB_RETRY_BASE_SECONDS`、`PV_JOB_LOCK_TTL_SECONDS`、`PV_JOB_CACHE_TTL_SECONDS`、`PV_WORK_SAVE_INTERVAL_SECONDS` | Celery 队列、任务重试、重试间隔、锁、进度缓存和工作目录保存间隔 |
| `PV_TASK_TIMEOUT_SECONDS` | 从任务 `created_at` 起算的硬截止秒数，默认 `3600`，`0` 立即超时。30 分钟是软目标 |
| `PV_MAX_MODEL_CALLS`、`PV_MAX_TOOL_CALLS`、`PV_MODEL_RETRIES` | 共享调用硬上限默认 `200` 和 `500`，模型重试默认 2 次 |
| `PV_RECURSION_LIMIT`、`PV_SKILL_MAX_COUNT`、`PV_SKILL_MAX_BYTES`、`PV_EXPERIENCE_DIR` | 递归步数、技能数量与单文件字节限制、已验证经验目录 |
| `PV_VLM_BASE_URL`、`PV_VLM_MODEL`、`PV_VLM_API_KEY`、`PV_VLM_MAX_TOKENS`、`PV_VLM_TIMEOUT` | 多模态模型网关配置 |
| `PV_SANDBOX_DOMAIN`、`PV_SANDBOX_KEY`、`PV_SANDBOX_IMAGE`、`PV_SANDBOX_TIMEOUT` | OpenSandbox 临时 Python 分析，未配置域时不启用 |
| `PV_LANGFUSE_PUBLIC_KEY`、`PV_LANGFUSE_SECRET_KEY`、`PV_LANGFUSE_HOST`、`PV_OTEL_ENABLED` | 可选可观测性配置 |

### 图纸语义 profile

`discover` 支持可选的 `semantic_profile`。它只描述图纸词汇和编号语法，PDF、DXF、DWG 的几何提取、拓扑编译和验收逻辑保持不变。profile 会保存到任务 `task.json` 和 `discovery.json`，后续接入表解析、独立原图复核及区域缓存自动复用同一份 profile。默认 profile 不写入 extraction settings，因此默认图纸仍复用原有 settings 和缓存键。

```json
{
  "semantic_profile": {
    "wiring_titles": ["PV DC route plan"],
    "access_titles": ["PV connection schedule"],
    "headers": {
      "inverter": ["Device"],
      "mppt": ["Tracker"],
      "string": ["Circuit"],
      "count": ["Modules per string"]
    },
    "string_patterns": ["(?i)^INV[0-9]+-[0-9]+$"],
    "cad_access_header_patterns": ["(?ix)^([a-z0-9#]+)\\s+PV\\s+table$"]
  }
}
```

未提供 profile 时使用内置中英文词汇。无法由结构和 profile 唯一确定的页面或关系才进入调查范围。

`compose.yaml` 是可选的本地部署。默认 profile 只启动 MySQL、Redis、MongoDB 和 MinIO，`api`、`worker` 与 `beat` 位于可选的 `backend` profile；Beat 按周期触发未完成资源清理。宿主机源码启动连接 `127.0.0.1` 上映射的端口，容器内后端使用 Compose 服务名。

## 原图工具与视觉探针

单张纵长 PDF 原图在图像预算内可自动分片，按从上到下顺序返回，整组共享原图引用。转录时用 `access.row_tiles` 传入各片的行列表，跨片边界仅合并完全相同且有组串编号的连续行。CAD 接入表仅在表格层唯一且具有文字候选层时自动试测。数量提示不自动确定重复页，最终范围由智能体决定。

安装 `service` 依赖后可用 `pv-topology-check-api` 验证 `PV_VLM_*` 对应模型能否读出合成图中的 `PV-OK`。运行该命令会调用配置的模型服务。

## HTTP 服务契约

接口使用 `PV_API_TOKENS` 配置的 Bearer token 鉴权。任务和结果只允许所属用户访问。当前权限边界仅按任务 `owner` 隔离，`projects` 和 `project_permissions` 只记录元数据。

HTTP 仅支持 2.0。省略版本或发送 `Accept: application/json;version=2.0` 均可。显式仅请求 1.0 或其他不支持的版本返回 `406`。字段见[统一数据契约与字段规范](docs/光伏电气拓扑统一数据契约与字段规范.md)。

2.0 分页按组串 UID 排序，预览标记 `preview: true`。正式下载是一个以 `manifest.json`、`topology.json`、`evidence.json`、`issues.json`、`report.json` 为键的 JSON 对象。发布完成后清理工作区与预览，保留首次预览记录、原图对象和正式版本；未发布即终止的任务清理输入对象与登记。清理失败的终态任务由补偿清扫重试。已提交的产物读取失败返回 `502`。

| 接口 | 用途 |
|---|---|
| `POST /jobs` | 以 multipart 提交 `project`、`source`、可重复的 `references` 和可选外部预期 `expected`，返回 `202`、任务标识和 `Location` |
| `POST /station-jobs` | 以 multipart 提交 `project`、`manifest` 和全部 `drawings`。manifest 声明每册 `booklet_id`、主图 `source` 与参考图 `references`，返回 `202`、任务标识和 `Location` |
| `GET /jobs/{job_id}` | 查询任务状态、进度、预览可见性与版本字段、正式版本和清单摘要 |
| `POST /jobs/{job_id}/cancel` | 取消尚无发布索引的任务，后续旧 attempt 写入被拒绝 |
| `GET /jobs/{job_id}/results?page=1&page_size=50` | 分页读取已发布版本的组串、连接和原图证据 |
| `GET /jobs/{job_id}/download` | 下载已发布版本的 2.0 文件包 |
| `GET /jobs/{job_id}/preview?page=1&page_size=50` | 读取当前可用预览。省略分页参数时返回完整单页预览 |
| `GET /jobs/{job_id}/preview/download` | 下载当前预览索引对应的完整预览 JSON |

输入只接受 PDF、DXF 或 DWG。单个文件或参考图数量超限返回 `413`，分页 `page_size` 超限返回 `422`，不存在或无权查看的任务返回 `404`。输入登记后若任务创建、入队或排队中取消，已写入对象与登记会被清理。

`GET /jobs/{job_id}` 返回 `preview_available`、`preview_first_available_at`、`preview_first_version` 和 `preview_version`。阶段预览与正式发布使用独立索引和摘要校验。`extract` 或 `commit_candidate` 成功保存工作区后生成独立预览版本，只有当前未取消、未被替代的 attempt 可以提交指针。首次预览记录 `preview_first_available_at` 和 `preview_first_version`，后续刷新、失效和重生成不改写这两个字段。

有效分类变化和正式发布都会使当前预览失效。此时 `/preview` 与 `/preview/download` 返回 `409`。已提交版本的对象缺失或摘要校验失败返回 `502`，分页参数错误返回 `400` 或 `422`。

`/results` 与 `/download` 只读取通过交付校验并发布的版本。未发布、`incomplete`、`failed` 或 `cancelled` 返回 `409`。只有 `completed` 或 `completed_with_unresolved` 提供正式结果。

多册任务的 `manifest` 使用以下结构，上传文件名必须覆盖每个 `source` 和 `references`，同一文件只能属于一册。

```json
{
  "booklets": [
    {"booklet_id": "dc", "source": "dc-main.pdf", "references": ["dc-table.pdf"]},
    {"booklet_id": "ac", "source": "ac-main.dxf", "references": []}
  ]
}
```

多册任务的 `GET /jobs/{job_id}` 在 `progress` 中增加 `total_booklets`、`completed_booklets`、`failed_booklets`、`current_booklet`、`station_phase` 和 `booklets`。每个 `booklets[booklet_id]` 至少包含 `status`，完成册包含 `version`，失败册包含 `problem_count` 或 `detail`。

正式 `manifest.json` 的 `booklets` 数组保存站级册 UID、`booklet_id`、该册全部来源 UID 和册级状态。`evidence.json` 额外保存每册的 `model_confirmation` 记录和站级 `station_confirmation` 记录。站级实体匹配由 `topology.json.station_entity_registry` 保存候选、决策、来源映射和未决决策，`topology.json.cross_file_registrations` 作为兼容投影保留跨册关系和页面锚点，未决匹配同时进入 `issues.json`。

## 预算、续行与恢复

`PV_TASK_TIMEOUT_SECONDS` 从任务 `created_at` 起算硬截止，恢复沿用同一截止时间。超过 30 分钟软目标后运行反馈提示收敛，任务仍可执行到硬截止。超时返回 `task_timeout`，Worker 保存工作区和可用预览，将任务结束为 `incomplete`。

动态预算保存在 `task_budget.json`。初始上限按盘点单元、参考图和页面信号估算，并受 `PV_MAX_MODEL_CALLS`、`PV_MAX_TOOL_CALLS` 约束。主智能体、普通子智能体和独立复核共用 `used`，`role_calls` 仅按 `lead` 和 `subagent` 记录审计用量。恢复沿用已消耗计数、增量额度与预算上限。

每累计 3 次有效进展事件，模型上限增加 `max(4, ceil(initial_model * 0.25))`，工具上限增加 `max(12, ceil(initial_tool * 0.25))`，均不超过硬上限。工作区同时记录 `revision` 和 `effective_revision`。`revision` 随工作区写入推进，`effective_revision` 只随有效进展推进。相同 `(unit_id, source_ref, full, overlay)` 的原图复看不产生有效进展，也不触发预算增量，调用本身仍计入已用额度。新证据裁片、复核观察、导致结果失效的分类变化、`record_string_count` 修订和有效提取写入才计有效进展。

主智能体有界续行最多 3 次。`finish_reason=length`，缺失 `finish_reason` 且输出 token 达到 `vlm_max_tokens`，或 `finish_reason=stop` 且已有工具活动、有效进展和无校验缺口时，运行时继续执行。连续两次截断且未同时具备工具活动与有效进展时以 `no_progress` 停止，3 次用尽时以 `limit` 停止。

模型失败按稳定类型归因。`400/413/422 model_invalid_request`、`401 model_authentication_failed`、`402 model_budget_exceeded`、`403 model_access_denied`、`404 model_not_found`、其余 4xx `model_request_rejected`、上下文溢出、拒绝和 `model_configuration_error` 不重试。`408 model_timeout`、`409 model_conflict`、`429 model_rate_limited`、5xx `model_service_unavailable`、连接和流错误可重试，默认重试 2 次。重试耗尽或不具可重试性的失败使任务结束为 `incomplete`，不发布正式结果。

历史压缩只修改发给模型的请求副本。最新图像批保留，较早图像块换成带原调用标识的占位。新选择或新查询出现后，更早的 `read_artifact(topology|manifest|issues)` 和 `query_primitives` 结果可换成摘要，只有节省超过 512 UTF-8 字节才替换。原保存产物、旧摘要和 MongoDB 检查点保持不变，回看时按原工具调用参数重取。该压缩不改变 Token 用量统计口径。

Worker 用 Redis 锁保护当前 attempt，并在 MySQL 认领任务。恢复时核对 MySQL 任务状态、输入摘要、MongoDB 检查点中的 `workspace_revision`、MinIO 工作区和已接受交付的选择摘要。发现缺失或失配时写入恢复问题，要求重新对账、`extract` 或 `commit_candidate`，不沿用旧候选。重试同一版本按摘要复用已写入内容，取消或被替代的 attempt 不能写入。

## 智能体角色、独立复核与经验

主智能体拥有整册操作和 `task`、`independent_review`、`record_string_count`、`run_python`、`request_delivery`、`review_evidence`。`analyst` 获得原图工具、规划、试验、读取试验、合并、匹配、编译、校验和 `read_candidate`，没有 `read_artifact`；它只能写授权范围内的隔离试验和候选，不能修改共享分类、提取结果或选定候选。`reviewer` 只获得 `view_unit`、`query_primitives`、`calibrate_region`，禁止 `overlay=true`。只有主智能体可以修改共享分类、提取结果和候选。

`task(description, subagent_type, unit_ids)` 只允许 `general-purpose` 或 `analyst`，`unit_ids` 非空、无重复且属于本册，最多 `PV_REVIEW_MAX_UNITS`（默认 64）。同一主图运行实例内，普通子图按 `(gateway.task, role, frozenset(unit_ids))` 复用会话和既往调查消息，不继承主智能体草稿、候选、其他角色、其他范围或其他任务。工作区 revision 变化时提示旧结论可能失效并重新核证。

`independent_review(unit_ids)` 每次创建临时 backend、全新图和独立上下文，`checkpointer=None`，不继承主智能体历史或候选。复核者只查看原图和中立图元。完整核看范围内整幅非叠加原图后可返回 `independent_observation`，包含 `observation_id`、`count` 和 `basis`。

`record_string_count(count, unit_id, source_ref, basis, difference_basis=None, independent_review_id=None)` 只允许主智能体调用。`source_ref` 必须精确复用该单元已查看的非叠加 `view_unit` 结果。没有外部预期或先前记录时，首份自主预期可以直接记录。改变外部 `expected` 或先前记录值时，必须提供 `difference_basis` 和有效 `independent_review_id`，复核观察须覆盖相应范围并具有相同数量。记录追加到 `runs/<task_id>/string_count.json`。修订使旧选择失效，须重新 `extract` 或 `commit_candidate` 后再申请交付。交付冻结后拒绝再修订。

技能只加载内置规则和经独立回归、显式审核的通用方法。技能正文来自静态方法词表，不写入任务文本、模型输出或站点数据。`PV_EXPERIENCE_DIR` 中已验证条目的正文哈希必须与静态方法一致。

`pv_agent.experience` 已提供 CLI，`candidates/`、`reports/`、`verified/` 分开保存。`verify` 使用与候选来源不重叠的样本运行 `topology_eval`，要求模块 F1、串成员 F1、已评估边 F1 及所有已评估字段准确率均为 1。`promote` 重新计算报告，核对与保存报告一致、样本回归通过且显式提供 `--reviewed-by`，并记录静态方法的 `skill_sha256` 供运行时复核。

```bash
.venv/bin/python -B -m pv_agent.experience collect --store DIR --task-dir TASK [--method-id ID]
.venv/bin/python -B -m pv_agent.experience import --store DIR --input CANDIDATE.json
.venv/bin/python -B -m pv_agent.experience verify --store DIR --candidate-id ID --samples SAMPLES.json
.venv/bin/python -B -m pv_agent.experience promote --store DIR --candidate-id ID --samples SAMPLES.json --reviewed-by REVIEWER [--report REPORT.json]
```

## 专业工具

专业模式提供 5 个整册工具和 16 个专业工具，两个 MCP 模式与 Python 入口共用同一套区域提取、接入匹配、编译和校验逻辑。

| 目的 | MCP 工具 | Python 函数 |
|---|---|---|
| 读取原图文字、路径、图层，校准区域参数 | `query_primitives`、`calibrate_region` | 同名 |
| 预览区域，独立试提取接线或接入表 | `plan_regions`、`trial_regions` | 同名 |
| 读取试验评分、组件、路线、表行和图集 | `read_trial`、`trial_glyphs` | 同名 |
| 按关联异常查看原图或对比复核图集 | `review_evidence` | `tools.review_evidence` |
| 合并区域，匹配接入表 | `merge_regions`、`match_access` | `merge_regions`、`match_candidate` |
| 编译串联边，核查覆盖、数量和冲突 | `compile_topology`、`validate_topology` | `compile_candidate`、`validate_candidate` |
| 读取候选，比较候选差异 | `read_candidate`、`list_candidates`、`diff_candidates` | `read_candidate`、`candidate_versions.list_candidates`、`candidate_versions.diff_candidates` |
| 记录择优依据，提交经复核的整站拓扑 | `select_candidate`、`commit_candidate` | `candidate_versions.select_candidate`、`commit_candidate` |

```python
from pv_topology import tools


def build_candidate(store: tools.TaskStore, task_id: str, config: dict):
    scope = tools.plan_regions(store, task_id, config)
    selections = {}
    for region in scope["regions"]:
        region_id = region["region_id"]
        trial = tools.trial_regions(store, task_id, [region_id], config)
        if trial["region_results"][region_id]["status"] != "done":
            return trial
        selections[region_id] = trial["trial_id"]
    merged = tools.merge_regions(store, task_id, selections, config)
    candidate = merged["candidate_id"]
    tools.match_candidate(store, task_id, candidate)
    tools.compile_candidate(store, task_id, candidate)
    return tools.validate_candidate(store, task_id, candidate)
```

### 结构化修订与候选择优

`extract`、`plan_regions`、`trial_regions` 和 `merge_regions` 接受 `config.revisions`。修订可用字段为 `revision_id`、`action`、`target`、`change`、`replaces`、`base`、`base_digest`、`depends_on`、`basis` 和 `source_ref`。`action` 取 `propose`、`supersede` 或 `revoke`；`propose` 需要 `target`、`change` 和非空 `basis`（`unresolved` 可用 `change.reason`），`supersede` 另需 `replaces`，`revoke` 不携带 `change` 且至少提供 `replaces`。`target.kind` 取 `module`、`label`、`route`、`access_row`、`electrical`、`continuation`、`unresolved` 或 `artifact`。`source_ref` 如提供，必须取自已查看的非叠加 `view_unit` 返回值，顶层与 `change.source_ref` 不一致时拒绝；确认电气连接等需要原图佐证的修订必须提供。

```python
from pv_topology import tools
from pv_topology.tools import candidate_versions

# base_config 为已完成区域规划与试验、且不含 revisions 和 revision_history 的基础配置，selections 为 region_id 到 trial_id 的映射。
revision = {
    "revision_id": "rev-electrical-1",
    "action": "propose",
    "target": {"kind": "electrical", "region_id": "R1", "route_id": "R1-a"},
    "change": {
        "type": "electrical",
        "region_id": "R1",
        "route_id": "R1-a",
        "inverter_id": "INV-A",
        "mppt": "MPPT1",
        "terminal": "PV1",
        "basis": "原图设备标注可见",
        "source_ref": source_ref,
    },
    "basis": "原图设备标注可见",
    "source_ref": source_ref,
}
result = tools.extract(store, task_id, {**base_config, "revisions": [revision]})
```

通用目标 `artifact` 通过 `role` 和 `path` 定位业务字段。`role` 支持 `discovery`、`units`、`settings`、`region`、`manifest`、`labels`、`corrections`、`topology`、`issues`、`result`。区域观测以区域 ID 作为路径首项。路径逐级使用字段名、从零开始的数组下标或唯一匹配的对象选择器。组串优先使用稳定的 `string_uid`。目标值和原图依据写入修订记录，实际修改通过同次请求中的参数、字形、范围或修正项生效。以下示例核对电气修订生成的 MPPT 原文。核对最终设备归属时，使用 `relations.string_connections` 中的 `mppt.target_uid`。

```python
topology = tools.read_artifact(store, task_id, "topology")
uid = next(row["string_uid"] for row in topology["strings"]
           if row["region_id"] == "R1" and row["route_id"] == "R1-a")
proposal = {
    "revision_id": "check-mppt",
    "action": "propose",
    "target": {"kind": "artifact", "role": "topology",
               "path": ["connection_observations", {"string_uid": uid}, "mppt"]},
    "change": {"value": "MPPT1"},
    "depends_on": [{"revision_id": revision["revision_id"]}],
    "basis": "逐串核对接入表的 MPPT 标注",
    "source_ref": source_ref,
}
result = tools.extract(store, task_id, {**base_config, "revisions": [revision, proposal]})
```

`base_digest` 绑定修改前的值。`depends_on` 可引用修订 ID 或业务地址。程序在本轮重建后核对提议值及依赖，缺失或不一致时返回 `invalidations`，移除失效判断产生的修正，再生成受影响的结果。撤销通用提议会解除该判断，独立提交的上游输入需要单独修订。

`request_delivery` 遇到失效项会返回 `revision_invalidations` 并阻止发布。主智能体的工具回复自动附带最多两处可定位的原图，其余位置按 `source_ref` 调用 `view_unit`。重新判断后用新的 `revision_id` 提交 `supersede` 或 `revoke`，以 `replaces` 指向旧记录。

候选构建、比较和择优使用同一套修订与校验接口。`list_candidates` 返回 `candidates`、`valid_candidate_ids`、`selection` 和 `frozen`。`diff_candidates` 对已形成站级关系的候选按组串、组件、设备、关系和问题 UID 比较。未形成站级关系的草稿按观测记录比较，返回 `changed`、`equal`、`summary`、`strings`、`connections`、`modules`、`issues`、`inputs`、`validation` 和 `invalidations`。`select_candidate` 记录基于已查看非叠加原图 `source_ref` 的择优依据，不删除候选。`commit_candidate` 核验原图和已选试验证据后，不使用增量缓存重建站级合并、接入匹配、编译和校验并比对已校验候选，拒绝待分类、失败或仍有修订失效的候选。存在多个有效候选时，先记录选择，或同时向 `commit_candidate` 传入 `rationale` 与 `evidence_refs`；否则交付校验会以 `candidate_selection` 阻止发布。

```python
def build_candidate(revision):
    merged = tools.merge_regions(
        store, task_id, selections, {**base_config, "revisions": [revision]}
    )
    candidate_id = merged["candidate_id"]
    tools.match_candidate(store, task_id, candidate_id)
    tools.compile_candidate(store, task_id, candidate_id)
    tools.validate_candidate(store, task_id, candidate_id)
    return candidate_id

revision_b = {
    **revision,
    "revision_id": "rev-electrical-2",
    "change": {**revision["change"], "mppt": "MPPT2", "terminal": "PV2"},
}
candidate_a = build_candidate(revision)
candidate_b = build_candidate(revision_b)
listed = candidate_versions.list_candidates(store, task_id)
diff = candidate_versions.diff_candidates(store, task_id, candidate_a, candidate_b)
candidate_versions.select_candidate(
    store, task_id, candidate_a,
    rationale="原图设备标注与候选 A 一致",
    evidence_refs=[source_ref],
)
tools.commit_candidate(store, task_id, candidate_a)
```

服务 Worker 在发布提交后清理工作区。本地运行时默认在交付接受后调用 `freeze_candidate_selection`。冻结时删除淘汰候选的系统生成目录和独占试验，并按获选候选的缓存选择裁剪 `.artifacts`，保留共享产物、试验和证据；冻结后拒绝继续修改工作区。`commit_candidate` 与 `inspect_delivery` 的增量边界见下节。

### 中间产物依赖与增量重算

日常交互通过 `extract` 和候选构建入口使用任务内 `pv_topology.workspace.artifacts.ArtifactCache`。`merge_wiring`、`match_access`、`compile_topology` 和 `validate_station` 保持原签名，新增仅关键字参数 `cache: ArtifactCache | None = None`；未传时直接执行原计算。直接提取与候选构建在同一任务内共享 `.artifacts` 节点。`merge_wiring` 为每条路线写入不依赖业务标签的稳定 `string_uid`。`compile_topology` 按 `string_uid` 使用 `station.string.<hash>` 节点编译单串，`validate_station` 按同一身份使用 `validation.string.<hash>` 节点校验单串；站级编译与校验节点在命中时复用，输入变化时重组站级并复用未受影响的串节点。

后台首次试算、正式提取和自动修复候选共享任务内的原图反核缓存。`validation.original_paths` 按实际解析文件的内容摘要和 PDF 页码或 CAD 布局保存文字、表格和走线观测。文件内容变化会使对应文件的观测全部失效。`validation.path_matches` 按单页或布局的走线轮廓、组件编号和有效原图框复用几何匹配。仅修改电气字段时无需重新求交。每次仍检查组件投影、当前归属、跨页冲突和接入关系。试算不写入正式分类、已看记录或修订，缓存命中也不代替原图查看。

`ArtifactCache(task_dir, *, enabled=True, staging=None)` 的 `compute(name, dependencies, build, *, version=1)` 以节点名、显式版本和按名记录的直接输入实际内容指纹判断复用，并校验任务身份、输入和产物摘要。缓存文件按内容寻址保存为 `.artifacts/<name>.<cache_key[:40]>.json`，多个历史版本可以并存，交替切换候选时可复用旧版本。`selection()` 返回本次实例使用的节点及引用的子节点，`prune(*selections)` 只保留选定节点及其依赖闭包并删除其他缓存文件。

`dependencies` 须包含上游实际内容，`build` 产物限 JSON 类型，自定义对象由调用方编解码。依赖值内部的字典顺序参与指纹，产物 JSON 往返保持原顺序；命中结果不重排字典，避免改变下游 `issue_id`。`enabled=False` 时直接调用 `build`，不做缓存 I/O。传入 `staging` 时从 `task_dir/.artifacts` 读取；命中节点直接复用，不复制、不写盘，只有新建或失效重算的节点写入 `staging/.artifacts`；未传时就地更新任务内 `.artifacts`。发布时 `.artifacts` 按 `staging` 中新建或重建的节点文件逐个替换或新增，命中和未触碰节点保留原文件。

复用与失效按实际内容传播：相同输入重跑复用已命中节点；只改一个区域参数时仅重算该区域及受影响下游；只改接入表时复用接线合并，只登记未决处置时复用编译。计算逻辑变化时须提升显式 `version`；`version` 变化、直接依赖内容变化、任务身份不符、输入或产物摘要不匹配、节点文件缺失或损坏时，节点失效并重建。缓存只位于任务目录，不跨任务复用。

区域与试验仍使用现有 `regions/`、`trials/` 目录，区域缓存按源文件与原图摘要、区域几何、测量参数和版本域复用，同一任务内可复用任务目录或既有试验的区域缓存，不跨任务复用。PDF 接线区域的预处理产物保存在区域目录；胜出的 `prepared.json` 与字形图集随区域结果保留，候选预处理另存为可重建的 `prepared-cache-*.json`。复用前校验含 `pdf-preprocess-v1` 的输入键、`prepared.json` 与 PNG 字形图集摘要，无有效产物时重新预处理。

候选阶段把合并、接入匹配、编译和校验的缓存选择记录在 `candidates/<candidate_id>/inputs.json` 的 `cache` 中，多个候选版本可以共享或并存。存在多个有效候选时，`select_candidate` 记录理由和已查看的非叠加原图 `source_ref`，`freeze_candidate_selection` 幂等冻结获选候选，删除淘汰候选的系统生成目录和独占试验，并按获选候选的缓存选择裁剪 `.artifacts`，保留获选版本依赖的共享产物、试验和证据。

`commit_candidate` 核验原图和已选试验证据后，不使用增量缓存重建站级合并、接入匹配、编译和校验，并比对已校验候选，不重新测量区域。`extract(..., use_cache=False)` 直接执行提取全流程。`inspect_delivery` 默认 `use_verified_cache=True`，不读取 `.artifacts` 或磁盘区域缓存。首次验收从原图独立测量全部区域；验收通过后写入进程内可信区域记录，同进程重复验收只复用完整区域依赖指纹未变的记录，仍每次执行合并、接入匹配、编译和整站校验，并与保存的 `result`、`topology`、`issues`、`manifest`、`labels` 逐项比对。进程重启、规则版本或依赖变化、记录缺失或损坏时回退冷测。`inspect_delivery(..., use_verified_cache=False)` 绕过可信区域复用，从原图全量冷测对照。

服务恢复的工作区快照不保存 `.artifacts` 和任务/试验 `regions/<region_id>/prepared-cache-*.json`；胜出的 `prepared.json`、字形图集及区域/试验证据保留。恢复后 `.artifacts` 为空并按当前输入冷算，缺少的 `prepared-cache-*.json` 按需重建。

组串级增量重算、结构化修订和自主交付的八条业务决策与六阶段验收目标见[组串级增量重算与自主交付决策](docs/自主智能体架构与交付边界.md)。当前实现覆盖稳定 `string_uid`、串级编译与校验缓存、结构化修订与失效反馈、多版本候选缓存与冻结，以及带冷测回退的可信区域复用。

### 坐标契约

模块 `polygon`、`bbox`、`center` 使用所属清单或 topology 的 `source.coordinate_frame`；PDF 提取结果统一为 `drawing_xy`。证据位置使用 `source_ref.coordinate_frame`：PDF 为 `pdf_display_pt`，CAD 为 `drawing_xy`。

- `pdf_display_pt`：PDF 页面旋转后的显示坐标，左上原点、x 向右、y 向下，单位 pt。文字、路径和 rect 在解析时已应用页面旋转，后续不再重复旋转。
- `drawing_xy`：下游统一绘图坐标，x 向右、y 向上。PDF 多页画布按页拼接，换算为 `x = x_display + offset_x_pt`、`y = page_height_pt - y_display`；`offset_x_pt` 和 `page_height_pt` 取该页 `source.regions[]`，不是区域裁剪偏移。
- `source_ref.bbox` 已在自身 `coordinate_frame` 中；`source.bounds` 和 `source.regions[].bounds` 是区域裁剪边界（PDF 为 `pdf_display_pt`，CAD 为 `drawing_xy`）。三者都直接复用，不追加 offset、不翻转 y、不再应用旋转或 `source.regions[].transform`。
- `source.regions[].transform` 为六个数 `[a,b,c,d,e,f]`，把区域组件多边形映射到共同物理坐标 `(a*x+c*y+e, b*x+d*y+f)`，只用于区域对齐和合并，不用于定位框。
- PDF 线路的 `source_polyline_pt` 在 `pdf_display_pt`，`source_polyline_xy` 在 `drawing_xy`；扫描路径可能只有前者，CAD 只有后者。优先用 `view_unit(..., overlay=true)` 按来源叠加坐标。

### 分类、范围与参数

整页单一用途可只给 `decision` 与 `roles`，混合页用 `regions`。`decision` 取 `extract`、`reference`、`ignore`，`roles` 取 `wiring`、`access`、`system`、`drawing`、`notes`。整页或区域完全重复用 `duplicate_of`；移除区域用 `{"region_id":"roof-A","remove":true}`；确认不同视图表示同一物理区域时给相同 `physical_id`。

```json
{
  "P1": {"decision": "reference", "roles": ["notes"], "reason": "封面或图纸目录"},
  "P2": {"decision": "extract", "reason": "左侧接线，右侧接入表", "regions": [
    {"region_id": "roof-A", "role": "wiring", "bounds": [10, 10, 610, 510]},
    {"region_id": "table-A", "role": "access", "bounds": [630, 10, 810, 510],
     "access": {"row_tolerance_pt": 1, "column_tolerance_pt": 3}}
  ]},
  "P3": {"decision": "reference", "roles": ["wiring"], "duplicate_of": "P2", "reason": "整页接线与 P2 重复"},
  "ref1-L1": {"decision": "reference", "roles": ["access"],
              "access": {"access_table_layer": "TABLE", "access_text_layer": ["TEXT"],
                         "inverter_group": ["G1=INV-7"]}}
}
```

- `config.scope.regions` 写入分类台账，例如 `{"scope":{"regions":[{"pages":[1,2],"role":"wiring"}]}}`；CAD 用 `layout` 和 `bounds`。`config.calibration.access_tables` 可补交 PDF 表规格。参数不能替代已看原图。
- `config.parameters` 是具名参数组映射。PDF 组含 `module`、`cable`、`label`，扫描区域用 `raster_wiring`、`label`；CAD 组含 `module_layer`、`wire_layer` 及 `cad_polyline` 或 `cad_segmented` 专用键。区域 `parameters`、`config.unit_parameters`、`config.by_role.wiring` 依次选择已定义组名；显式 `unit_parameters` 后未指定页不再自动套用唯一组；`{"parameters":{}}` 清除参数组回到自动测量。同一组对象整组替换，补 `terminal_blocks` 时须保留已用的 `label_layer`、`wire_layer`、`label`。
- `config.declared_totals.source_ref` 必须来自已查看的非叠加原图视图；`config.outline_reviews` 按区域提交原图确认排除的 `seqnos` 和 `reason`，全部保留时给空列表，不按设计总量删减。
- `mode=manual_pdf` 配合 `manifest` 仅在本地 `pv_topology.tools` Python 流程可用。`inventory.type=explicit` 使用带 `module_id` 与 `bbox` 或 `polygon` 的 `modules`；`grid` 使用 `row_bounds`、`column_bounds`、`occupied_runs`，路线可用 `row_runs`。Gateway 拒绝该模式或 `manifest`，正式服务校验也拒绝发布。

```json
{"mode":"pdf","parameters":{"roof":{"module":{"stroke":[0.4,0.4,0.4],"size_pt":[20,10],"size_tolerance_pt":0.05},"cable":{"encoding":"stroked-polylines","stroke":[[0,0.5,0]],"width_range":[0.62,0.67],"min_span":15,"join_tolerance":0.05},"label":{"style":"native_text","id_pattern":"(G1-\\d+)\\((\\d+)\\)","match_distance_pt":12,"match_margin_pt":2}}}}
```

```json
{"mode":"cad_polyline","parameters":{"roof":{"module_layer":"MODULE","wire_layer":"DC","label_layer":["LABEL"],"terminal_blocks":["POS","NEG"]}}}
```

### 参数入口与文本读取

直接 MCP 和 Python 工具使用 `config`。Deep Agents 与 Tool Gateway 面对 LangChain 保留参数，将工具参数改名为 `extraction_config`，调用前再映射回 `config`。`plan_regions`、`trial_regions`、`merge_regions`、`extract` 均遵守这个区别。

`glyph_chars` 按区域提交图集字符，例如 `{"R1": {"atlas_id": "A1", "chars": "123?4"}}`。直接 MCP 或 Python 放入 `config.glyph_chars`，Gateway 工具放入 `extraction_config.glyph_chars`。`chars` 必须与当前图集字形一一对应，每个字形一个非空白字符，`?` 表示仍待核读。按 `region_id` 合并，提交 `{}` 清除已有字形字符。未知区域、长度不符、空白字符、图集 `atlas_id` 不符或与旧 `glyph_map` 冲突会在写入前拒绝。旧 `glyph_map` 继续兼容。用 `read_artifact(role="glyphs", region_id=...)` 或 `trial_glyphs` 查看图集和字形 ID。

`query_primitives` 的直接参数为 `task_id, unit_id, kind, bounds, layers, offset, limit, fragment`。Gateway 增加布尔参数 `detail`（默认 `false`）。`kind=text` 且 `detail=false` 时返回紧凑 `columns/records`，保留当前 MCP 页全部文字，坐标字段约到 0.1，给出 `source_record_count`、`projection`（`text_lines` 或 `text_entities`）及每行 `record_offset`/`record_count`。跟进 `next_offset`、`next_fragment` 和原 `fragment`，用 `offset=record_offset`、`limit=record_count`、`detail=true` 可取得原始精确字段。

`calibrate_region(mode="pdf_access")` 只适用于 PDF 页面，只读且不写查看记录或分类。状态取 `parsed`、`parsed_with_gaps`、`matched_no_rows`、`no_match`、`no_native_text` 或 `raster_region`，返回 `mode`、`source_ref`、`access`、`summary`、`notes` 和分页记录。结果来自原生文字或受支持的轮廓字，接入关系还需核对接线图。

### 修正、几何与接入表

`electrical` 支持同区域批量 `rows`。顶层只允许 `type`、`rows`、`region_id`、`basis`、`status`、`source_ref`、`inverter_id`，不得同时带 `route_id` 或 `remove`。每行只允许 `route_id`、`inverter_id`、`mppt`、`terminal`，`route_id` 非空且不重复，至少给一个设备字段，不得带 `remove`。每批共享 `region_id`、`basis`、`status`、`source_ref`、`inverter_id`（如提供），批量内不能混用状态，不同状态须分批提交。`status` 取 `confirmed`、`inferred` 或 `unresolved`，默认 `confirmed`，`confirmed` 必须有实看非叠加 `source_ref`。

`route` 修正使用 `ordered_module_ids` 或 `member_ids` 之一。有序修正可显式设 `status=inferred`，省略时若已有 `inferred` 路线且顺序相同或整串反向则保留 `inferred`，否则为 `traced`。`member_ids` 只能产生 `membership_only`，不生成顺序和边。`direction_basis` 取 `canonical`、`inferred_polarity` 或 `verified_polarity`，省略时退回 `canonical`，`verified_polarity` 需要原图 `source_ref` 和依据。幅面文字与线路冲突时保留实际走线，不移动组件去满足数量。新增原属其他路线的组件、或提交顺序违背原生唯一穿越顺序时返回 `drawing_route_conflict`，详情含原路线与修订路线、原顺序与提交顺序及定位。已保存的冲突在交付复算时报 `replay_error`。

CAD `render_layout` 传入 `bounds` 时，按块几何经 INSERT 变换后的包围盒与裁区相交决定展开哪些块，锚点不在裁区内也可能展开。整图不传 `bounds` 且已有直接几何时，顶层块只保留锚点，不展开块几何，没有直接几何才展开顶层块。视口按变换后的锚点或块几何与 clip 相交决定展开，返回 `blocks_expanded`。

CAD 参数 `terminal_blocks` 按 `[正, 负]` 指定两端端子块。只有线路两端各自唯一命中端子块且正好组成该正负对时，才设置 `direction_basis=verified_polarity` 和 `terminal_handles`，并按正到负排列。纯几何结果不猜极性或端子。CAD `label.match_evidence.method=margin_only_claimed_competitors` 表示唯一余量绑定，编译后写入 `strings[].label_match_evidence`，并使 `evidence_status.label` 为 `inferred`。

PDF 原生极性识别要求两端存在配对的描边近圆与圆内居中的填充直杠。单条水平直杠为 `-`，两条正交直杠为 `+`。线路无歧义穿越和有序成员，两端各命中唯一圆圈且分别属于不同圆圈，两个圆圈仅被该路线占用，符号恰为 `+` 和 `-`，端点邻点位于圆外，才按正到负统一顺序和折线方向，写入 `direction_basis=verified_polarity` 与 `direction_evidence`。该规则只确定串两端极性，不推断逆变器端子。

PDF `access.rows` 只用于 PDF 页面，区域须有 `bounds`，不得提供 `access.source`。可选 `access.columns` 非空、无重复、属于允许字段且必须包含 `group_id`、`mppt`、`terminal`。有 `columns` 时每行为等长数组，否则每行为对象。允许字段为 `string_id`、`group_id`、`inverter_id`、`mppt`、`terminal`、`count`、`source_ref`、`blank`、`reserved`、`seq`、`location`、`inverter_capacity_kw`。`string_id` 可省略或为 `null`。有串号时 `blank` 和 `reserved` 都不能为 `true`，`count` 省略或给正整数。无串号和 `reserved=true` 表示明确备用，其余无串号行默认 `blank=true`；无串号且 `blank=false` 只在 `reserved=true` 时合法，`blank` 与 `reserved` 不能同时为 `true`。空行 `count` 省略或为 0。

PDF `access.source_ref` 可覆盖或位于区域 `bounds` 内，供整块行共用。单行 `source_ref` 位于区域 `bounds` 内并覆盖整块引用。所有引用都必须来自已查看的非叠加 `view_unit`，整块和逐行来源都在 `extract` 时校验。

### 总图和分图的重复拓扑

局部放大图和总图都选为接线提取范围。程序在匹配接入表之前比较同一 PDF 不同页面的接线区域。已有 `physical_id` 或显式区域变换时沿用原有配准规则。

- 自动关联要求总图包含更多线路，分图按统一比例缩小并平移后，至少三条具有相同完整标签的线路在二维空间分散分布。逐串比较全部组件框、顺序和原始线形，允许整串反序。误差上限取总图该串最短组件边长的 5%。不自动推断旋转、镜像或非等比例变换。
- `result.merge.view_matches` 记录区域对、比例、显示坐标平移量、匹配与未匹配数量。多个总图均可匹配时保留独立候选。局部冲突只保留相关线路。缺标签且没有候选文字时，只有唯一对应的完整几何才可归并，编号列在 `geometry_only_codes`。总图 UID 和两页来源保留，推断线路仍为推断状态。
- `reverse_check.duplicate_views` 按区域对逐边检查两页原图。任一侧缺证会产生 `duplicate_view_review`。两侧几何均支持的线路仍可能跨越其他组串，须同时查看 `original_path_boundary`。

### 结果、证据与终验

`result.reverse_check` 独立读取整册原图，按图纸摘要和单元定位缓存原始观测。修改候选时重新比较，服务终验从原图复查。手工清单也执行反向检查，服务正式交付仍要求可复算的提取模式。

- `supported / conflict / ambiguous / insufficient` 统计逐串几何结论，单串见 `relations.series[].reverse_status`。`observed_modules` 仅计与原始路径上轮廓唯一匹配的组件，`unmatched_modules` 不能直接解释为漏提数量。
- PDF 反向核验在拼接导线前辨认线槽等狭长闭合外框。要求四边能由连续的三角形图元还原，且有同页成组的图例色框支持。未直接匹配色框的轮廓还须与相邻两段已识别外框的双边对齐。开口折线、独立导线及单凭颜色无法区分的穿越仍按原图路径检查。`excluded_outlines` 记录排除的外框总数、各单元数量、仅靠对齐识别的数量和示例定位。外框数量与异常数量不一一对应。
- `labels_matched / labels_review / labels_unverified` 统计带块数的原生文字和支持的 PDF 轮廓字核对结果。正向提取从字形图集自动读取三横杠、16 位的分片轮廓字，例如 `AB12-03-MPPT1-14`，也识别 `MTTP`。默认 `dash` 还支持单个大写字母、两位数字、横杠及一到两位序号组成的填充轮廓字，例如 `N02-13`。短串号只提供编号，不能据此确认逆变器、MPPT、端子或组件块数。同页重号保留各自路径、原始编号和定位，按 `duplicate_label` 调查。显式字形配置优先。反向核验重新测量全页每处笔画，不读取正向字典或接入表答案。两次识别共享模板，仍可能有相同的误读。
- `outline_labels` 统计完整识别的轮廓字位置。带 MPPT 和块数的轮廓字进入 `cross_page`，短串号仅在原表存在同组记录时参与接入列核对。`matched` 表示编号有唯一完整接入列，且串标中可读的 MPPT 和块数与该列一致。`agreeing_views` 列出最多八对共同编号较多的页面，不自动合并页面或确认物理接线。缺号、重号或矛盾按编号生成 `cross_page_review`，附原图位置和候选列。已确认接入与唯一原表列直接矛盾时须修订。
- 没有同组接入记录时，若同一 PDF 的接线页与另一页各有一个相同的带框设备编号，`cross_page.group_markers` 返回两页定位和不重复的短串号数量。已匹配到接线页的辅助图不参与框号计数。仅凭框号不写入逆变器、MPPT 或端子。
- 若接线页有同色、匹配前缀的 `N** 光伏逆变器` 类图例，且另一页已归为系统图，程序从框号、图例和总图建立逆变器实体。仅对原图串标唯一、成员反核通过、同组至少两条线路同色且占多数的路径写入逆变器归属。颜色仅用于排查冲突。走线存疑的保留候选，重号路径不分配。
- `cross_page.system_views` 按同一文件、接线页与系统页各唯一的 `INV` 编号关联图块，按列记录可读的 MPPT 标注。系统图文字层中不可辨的编号不按连续序号补齐。接线页还支持特定单线笔画字体的 `INVxx的Sxx、Sxx串接入MPPTx` 说明。工作拓扑 `system_inverters` 保存设备、逐串说明和原图定位。MPPT 从属于各自逆变器，端子仍须有明确依据。
- 每页接入说明的逆变器集合、组串数量和编号出现次数都参与核对。出现次数不同生成 `system_label_counts`，保留说明中的设备关系。无法唯一隔离冲突时暂停本页路径分配。同页同号多解时 `system_candidates` 按逆变器、MPPT 成对保留。
- 同页重号可用同文件说明页或系统页的逆变器汇总表消歧。程序按 Wp、组件数量、直流 kW、逆变器 kW 和容配比复核表格行。整页串标、组件归属、块数和原图走线核对通过后，沿水平、垂直和两条对角方向的空隙逐区切分，每串保持完整。要求整页分区唯一，且每区串号集合及组件总数与设备逐项相符。两台设备串号集合和总数相同时，可用同文件系统图首串的块数区分。程序核对设备标题、首串编号、起始和末尾连续组件编号，两种归属中仅一组与原图相符才分配，仍可互换时保留候选。原表行见 `system_inverters[].capacity`，重号路径的分区见 `connection_observations[].partition`。保留原始编号，设备归属确定后按同一逆变器检查重号。`cross_page.system_links.partition_linked` 统计由分区消歧的路径数，已包含在 `linked` 中。其中通过系统图首串区分的路径计入 `system_anchor_linked`。
- 组串的 `original_code` 按已确认的逆变器 UID 查重，导出的 `code` 和 UID 仍在全站唯一。相同串号属于不同逆变器时可复用。同机重号即使 MPPT 不同也会生成 `code_conflict`。归属未决时保留原有重号复核，候选设备不作为确认依据。
- 全册分类和提取完成后，若未发现接入表、端子记录或相关疑点，已识别设备的接线页或已确认逆变器与 MPPT 的路径可标记 `terminal_unmarked`。端子保持 `unresolved`，正式结果保留逐串缺证原因，工作复核清单不再为此逐串派单。仅剩这类缺口时状态为 `completed_with_unresolved`。有接入表、端子候选、冲突或已有复核决定时继续核对相应证据。
- 跨页框号和图例已确认逆变器、全册未识别到 MPPT 设备时，孤立的 MPPT 缺失按同源同页同一逆变器归组。复核原图同时覆盖设备框号和相关串标，逐串保留问题及证据校验。涉及走线或归属冲突的路径独立调查。
- 编号冲突页先只用组件位置、分区串数和组件总数划分。分区必须唯一，且同一台设备分区内的重号与缺号要完整解释本页差异。重号的所有出现位置留待复核，其他路径按分区独立核对。成员反核不足的路径仅参与空间范围计算，不写入连接。复核项保留实际路径 ID、重号区域和设备接入说明，按 `isolated_label_paths` 统计隔离的路径数。
- `cross_page.paired_code_conflicts` 统计同一逆变器下能唯一配对的缺号与重号。要求同源多页串标一致、实走块数一致、原表两列属于不同 MPPT 且能一一对应。此时可用 `cross_page_agreement` 确认 MPPT 并引用原表格位置，端子只保留候选。单页、多解或接入行已修正时不做自动配对。
- 有编号端子可依据组串编号栏的明确空闲标记判定未接入。斜杠还要求同表段有编号及块数样例、MPPT 归属唯一、列界完整且列内除端子号和斜杠外没有其他文字。空白不作空闲依据。占用和未接入证据冲突时保留 `unknown`。
- 同一串的接线标注和接入表块数一致、走线计数不同时，按 `plan_table_agree_trace_differs` 合并为一项，保留各页标签、线路及表格位置。登记未决须用非叠加原图覆盖全部证据区域。
- 单串详情只返回相关设备。超出分页预算且返回 `unresolved_scope=issue_refs` 时，按 `issue_id` 在问题清单中核读完整证据。`detail_scope=station_relations` 表示已省略重复的原始观测与设备证据列表，串联边证据仍保留。可用 `role=station` 和组串 UID 读取关联证据。
- `unexplained_access_cells` 统计 PDF 接入表组串编号行中未解释的编号。空白及备用位不算组串。`access_labels_matched` 只表示表内编号回查一致。接入值按独立可读的原始单元格或 CAD 句柄核对，见 `access_fields_matched / access_fields_unverified / access_conflicts`。
- `issue_groups` 按原因汇总，附受影响单元、有限数量的坐标和差异。使用非叠加原图覆盖每个待复核区域，跨页关系需核对两端。直接矛盾须修订。缺证或多解边经复核保留未决后，`checked_edges` 仍统计检查过的候选边，`series_edge_count` 只计已确认片段内的边。

工作结果状态取 `needs_classification`、`needs_correction`、`completed`、`completed_with_unresolved` 或 `failed`。`failed` 优先于待分类和问题状态，其他区域已有结果保留。服务层另维护 `queued`、`running`、`recovering`、`validating`、`correcting`、`completed`、`completed_with_unresolved`、`incomplete`、`failed`、`cancelled`。

`topology.strings[].evidence_status` 固定包含 7 项，值取 `confirmed`、`inferred` 或 `unresolved`。

- `label` 需要非空 `label_text`、非空 `evidence` 或 `basis` 以及对象 `source_ref`。标签状态为 `inferred` 或带 `match_evidence` 时为 `inferred`，状态为空或 `confirmed` 时为 `confirmed`，其他情况为 `unresolved`。
- `membership`、`order`、`edges` 依据路线证据和一致性判定。无 `trace_evidence`、`source_ref` 或 `source_refs`，以及缺成员、孤立共享成员、成员集合不一致时为 `unresolved`。原图成员反核不足或有争议时，成员、顺序和边均保留未决。证据充分时，路线状态 `traced` 对应 `confirmed`，`inferred` 对应 `inferred`，`membership_only` 的成员为 `confirmed` 且顺序与边为 `unresolved`。顺序只在路线有可追溯顺序且与成员一致时成立，边必须与顺序生成的相邻对完全一致。
- `inverter_id`、`mppt`、`terminal` 取自校验后的连接状态，只有 `confirmed` 或 `inferred` 保留，其余为 `unresolved`。

工作结果缺少 `evidence_status`，或重放规则与当前代码不一致时，`inspect_delivery` 报 `replay_mismatch`。需要重新调用 `extract` 或 `commit_candidate` 生成当前规则的工作版本并再次申请交付。

`inspect_delivery` 不读取 `.artifacts` 或磁盘区域缓存。默认 `use_verified_cache=True` 时，首次验收从原图独立测量全部区域；验收通过后写入进程内可信区域记录，同进程重复验收只复用完整区域依赖指纹未变的记录，仍每次执行合并、接入匹配、编译和整站校验，并与保存的 `result`、`topology`、`issues`、`manifest`、`labels` 逐项比对。进程重启、规则版本或依赖变化、记录缺失或损坏时回退冷测。`use_verified_cache=False` 从原图全量冷测对照。重算异常报 `replay_error`，原图变化报 `source_changed`。日常交互的增量重算和缓存边界见上文“中间产物依赖与增量重算”。

`topology.source` 不输出 `sha256` 和 `original_source`。`source.regions` 保留有值的 `source_id`、`unit_id`、`region_id`、`role`、`page`、`layout`、`physical_id`、`coordinate_frame`、`offset_x_pt`、`page_height_pt`、`unrotated_to_display`、`transform`、`bounds`、`bounds_pt`、`bbox`、`crop_xy`。

`string_connections` 在严格唯一条件下保留接入表来源。标签的 `electrical_assignment.claims` 只指向一个 `row_id`，该 `row_id` 只匹配一行且仅归属该串时，才可补充 `mppt_source_ref`、`terminal_source_ref` 和 `count_source_ref`。MPPT 与端子来源要求原行对应字段未修正、连接值与行值一致、连接状态为 `confirmed` 或 `inferred`、依据为 `access_table` 或 `access_row_inferred`，且存在定位。计数来源要求声明块数等于原行 `count`、计数未修正、存在定位，并且标签 `count_claims` 有同值和同来源。来源只保留 `source_id`、`unit_id`、`region_id`、`page`、`layout`、`coordinate_frame`、`layer`、`entity_handles`、`seqnos`、`bbox`；不输出 `inverter_source_ref`。表中已有行修正时，连接同时保留 `access_row_correction_ids`，`topology.access_row_corrections` 汇总行修正。

## 评测与源码入口

### 源码基准和自动运行器

`pv_topology.evaluation.topology_eval` 对比预测与基准 JSON，首个参数可传正式包目录或单份预测 JSON。正式包目录会校验版本和文件摘要。组件按几何就近一对一匹配，组串按成员重叠匹配，相邻边按无向边集合比较，设备字段单独统计，可用 `--module-map` 提供模块映射并用 `--tolerance` 设置几何容差。

```bash
.venv/bin/pv-topology-eval "$BUNDLE_PATH" truth.json --module-map map.json --tolerance 5
```

### 本地单册提取和批量评测

使用 Python 3.11 及以上版本，执行 `uv sync --extra service`。两个命令共用服务的 `run_booklet`、Gateway、模型配置和调用预算。每册在独立任务目录中保存输入、预算及 `run.json`。通过验收后，`bundle_path` 指向按版本保存的五文件包。未完成任务保留调查问题，不参与正式评分。

```bash
.venv/bin/pv-topology-runner drawing.pdf --reference access=table.dxf \
  --workspace runs --budget-seconds 900 --output report.json
.venv/bin/pv-topology-benchmark manifest.json --workspace runs \
  --output results.json --tolerance 5 --budget-seconds 900
```

清单为数组或 `{"booklets":[...]}`，每项必须含 `source`，可选 `name`、`references`、`truth`、`label_pattern` 和非负整数 `expected`。图纸和真值路径相对清单解析。单册对应参数为 `--label-pattern` 和 `--expected`。两条命令均移除了旧调度器的分诊批次、图片尺寸、并发和纠错轮次选项。出现未完成任务、运行失败或评分错误时命令返回非零退出码。

### HTTP 服务评测

预测输入须包含站级 `relations`。评测器从工作拓扑、正式拓扑或五文件包读取组串成员、已确认相邻边和设备接入。未完成分类或存在结构冲突的草稿可查看观测，需完成站级校验后再评分。经验验证对所有有真值标注的接入字段检查确认状态和取值。

`pv_service.evaluation` 在提交、查询和下载时请求 2.0，核对任务、版本、清单及四份业务文件的摘要后评分。多坐标系评测的真值组件需要 `coordinate_frame_uid`，避免跨页按相同 XY 配对。

```bash
.venv/bin/python -B -m pv_service.evaluation manifest.json --base-url http://127.0.0.1:8000 \
  --output results.json --actions-dir runs --group main_acceptance
```

评测清单顶层只能是包含非空 `booklets` 的对象。每册允许 `name`、`group`、`project`、`source`、`references`、`expected`、`truth`、`actions`，`source` 必填，名称取显式 `name` 或文件名主干且不能重复。`group` 取 `main_acceptance`、`multi_book_regression` 或 `independent_blind`，默认 `main_acceptance`；`--group` 可重复筛选。相对路径相对清单目录解析。开始前冻结全部选中真值，缺失或无效真值按册记录状态，不阻断其他册。`--token` 默认读取 `PV_SERVICE_TOKEN`，`--actions-dir` 按 `<job_id>/actions.jsonl` 查找，`--pricing` 读取 `input_per_million`、`output_per_million` 和 `currency`。

```json
{"booklets": [{"name": "booklet-a", "group": "main_acceptance", "project": "evaluation", "source": "../pdf/booklet-a.pdf", "truth": "truth/booklet-a.json"}]}
```

`pv_service.evaluation` 轮询 `GET /jobs/{job_id}`。首次出现可读预览时读取 `/preview?page=1&page_size=1` 和 `/preview/download`，正式结果仍从已发布 `/download` 读取。评测比对任务 `preview_first_version`、当前 `preview_version`、预览页版本和下载版本，出现版本不一致即标记 `version_mismatch`；不一致预览不计入 `preview_metrics` 和首次预览耗时。可用预览必须提供首版本、当前版本及清单摘要。

首次预览耗时优先使用服务端 `created_at` 到 `preview_first_available_at` 的 `server_timestamps`，缺失时回退客户端 HTTP 时钟。正式交付耗时从提交到正式下载完成。动作摘要按 `lead`、`reviewer`、`analyst`、`general-purpose`、`unknown`、`other` 统计模型成功、错误、恢复、Token、耗时、`calls_with_tool_requests` 和 `truncated_calls`；同角色后续成功最多抵消一次更早的同角色错误，不跨角色抵消。摘要另记续行请求与停止、委派 `started`、`graph_created`、`graph_reused`、`history_inherited`、裁剪、校准、提取重跑、交付尝试和问题减少。委派统计不混入模型和工具调用总数。未提供计价或缺 Token 时费用为 `null`，批次费用只在该批全部册都有费用且币种一致时汇总。

## 验证与边界

```bash
.venv/bin/ruff check pv_topology pv_agent pv_service tests
.venv/bin/python -B -m pytest -q -p no:cacheprovider
.venv/bin/python -m mypy
./verification/check-tla.sh
.venv/bin/python -B -m pv_service.lab list
.venv/bin/python -B -m pv_service.lab reproduce backup-remove-denied --output evidence.json
```

服务缺失场景可用 `pv-service-lab` 做确定性故障注入并输出任务行、对象/登记快照、文件树和事件时间线，覆盖入队回执丢失、领取耗尽、备份删除失败和孤立输入清理；状态机不变量与 Mermaid/TLC 状态图见 [任务生命周期验证](docs/verification/job-lifecycle.md)；缓存依赖、命中与裁剪闭包见 [中间产物缓存验证](docs/verification/candidate-cache.md)；高成本提示词规则对照见 [规则消融](docs/verification/rule-ablation.md)。Ruff 选中的 `S110` 与 `tests/test_source_hygiene.py` 禁止空 `except`、`ignore_errors=True` 和 `# noqa`/`type: ignore` 等抑制注释。`tests/test_agent_contract_docs.py` 校验 `SKILL.md`、`pv-booklet`、客户端默认提示和专业 MCP 工具目录与 Gateway 工具契约一致。

CI 在只安装依赖、不安装项目包的条件下运行测试；真实 `Storage`/Mongo/Redis 故障闭环可用本机 S3 兼容端点验证，见 [真实后端验证](docs/verification/real-backend.md)。Python 3.14 分别使用 `mcp` 与 `service` 额外依赖，Python 3.13 使用 `service` 额外依赖；独立集成任务启动 MySQL 与 Redis 服务容器、拉取 Mongo/Redis/基础 Alpine 镜像，并在容器内从 Go/MinIO 源码构建真实 MinIO 镜像，执行真实存储/HTTP/Worker 集成测试（可用 `PV_TEST_MONGO_IMAGE`、`PV_TEST_MINIO_IMAGE`、`PV_TEST_REDIS_IMAGE` 覆盖镜像，`PV_TEST_MYSQL_URL` 与 `PV_TEST_REDIS_URL` 指向 CI 服务）。`tests/test_service_evaluation.py` 覆盖评测清单、真值冻结、预览版本竞态、服务端计时、动作摘要、费用口径和 ASGI 生命周期；预算、续行、历史压缩、模型失败归因、子图复用、字形字符、接入校准、CAD 渲染、路线冲突、批量电气修正、PDF 极性和逐串证据状态也有专项测试。中间产物多版本缓存、staging 命中不写盘、未触碰节点保留、字典顺序与 `issue_id` 稳定、稳定 `string_uid`、串级编译与校验节点、结构化修订与失效反馈、增量重算、候选比较、择优与冻结裁剪、交付可信区域复用及冷测回退，关联复核组、原图复核图集、`review_ref` 批量未决、确定性自动修复与智能体否决，以及工作区快照排除 `.artifacts` 与 `prepared-cache-*.json` 并保留胜出 `prepared.json`，由 `tests/test_workspace_artifacts.py`、`tests/test_artifact_dependencies.py`、`tests/test_artifact_flow.py`、`tests/test_string_incremental.py`、`tests/test_structured_revisions.py`、`tests/test_candidate_versions.py`、`tests/test_incremental_delivery.py`、`tests/test_region_dependency_cache.py`、`tests/test_preview_storage.py`、`tests/test_review_groups.py` 和 `tests/test_auto_repair.py` 覆盖。

已实测的边界：

- 隔离真实 Redis、MongoDB、MySQL、MinIO、FastAPI 和非 eager Celery 已用脚本模型与合成图跑通。15:48:08 UTC 该合成样本从上传到可读预览为 1.454 秒，到正式结果为 1.889 秒；数值只代表这个样本，不代表整册或生产性能。
- 阶段预览、正式发布隔离、任务 `owner` 归属、动态预算、有界续行、修订独立复核、字形字符绑定、子图隔离与复用、Worker 恢复、经验 CLI 和专项评测均有对应测试。
- 曾有一次真实 VLM 直接运行主册得到相符数量，但未核读串标和接入表，不能据此判定验收通过。另一次真实图纸经 HTTP 服务和四存储到达阶段预览后，因第三方模型预算拒绝结束为 `incomplete`，未发布。

尚未验证的范围：

- **独立样本已核对，尚无第三方模型在整套真实验收图册上的端到端通过率。**后续真实验收报告由独立流程生成，本仓库不固化站点数量或验收答案。
- 真实生产规模图册的并发吞吐、超时和故障注入压力，以及 `compose.yaml` 的 `backend` profile 多容器全栈联调。
- Langfuse 和外部 OpenTelemetry 导出链路，以及项目共享授权接口。
