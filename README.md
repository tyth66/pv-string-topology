# 光伏电气拓扑提取

`pv_topology` 从一册 PDF、DXF 或 DWG 施工图及本次指定的参考图中提取逆变器、MPPT、端子、组串和组件关系。一个任务处理一册图纸，所有区域汇入同一份整站拓扑。

- [光伏电气拓扑统一架构与重构设计方案](docs/光伏电气拓扑统一架构与重构设计方案.md)（目标架构、迁移计划与验收标准）
- [统一架构迁移验证记录](docs/统一架构迁移验证记录.md)（验收场景、真实图册对照与旧路径退出条件）
- [自主智能体架构与交付边界](docs/自主智能体架构与交付边界.md)
- [光伏电气拓扑提取架构](docs/光伏电气拓扑提取架构.md)
- [专业工具操作说明](SKILL.md)

依赖方向为 `pv_service → pv_agent → pv_topology`。MySQL 保存任务、恢复指针、调用预算及发布和预览索引，MongoDB 保存输入登记和 `MongoDBSaver` 检查点，Redis 负责队列、缓存和任务锁，MinIO 保存原图、工作文件和发布对象。基础 MCP 支持 Python 3.10 及以上，服务与自主智能体支持 Python 3.11 及以上。

## 任务调查与核验

- 主智能体先收到整册原图观测分组，使用 `view_unit` 每批最多查看八个单元。用 `classify_units(units=例外页, groups=[{"unit_ids":["P1","P2"],"decision":共同分类}])` 批量保存。图集的 `inspect_detail` 标出密度异常、图表混合或以扫描为主的单元。PDF 概览（`scale < 1`）不能单独支撑阵列和线路页分类、预期串数变更或关系修订。
- 后台自动测量接线和原生接入表。全册分类完成时冻结初始判断，返回 `first_trial` 差异。若状态为 `running`，可继续调查原图，读取候选时再等待后台完成。可用 `read_artifact(role="first_trial", page=1)` 查看候选。只有主智能体选定并写入工作版本后才生成预览。`read_artifact(role="station", page=1)` 提供当前领域模型的逐串查询。通过 `read_artifact(role="topology", page=1)` 取得 `string_uid` 后，可直接用 `read_artifact(role="station", string_id=string_uid)` 查询单串及对应原图证据。
- `reverse_check` 按整册原图检查重复轮廓及线路穿越顺序。分别记录几何支持、歧义、冲突和证据不足。错边同时列出候选中缺乏支持的边和原图中未解释的边。对不支持的编码及缺少独立走线依据的关系，仍须查阅原图。几何支持数不能代表准确率。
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

| 环境变量 | 用途 |
|---|---|
| `PV_DATABASE_URL`、`PV_REDIS_URL` | SQLAlchemy 关系库（服务选型为 MySQL）和 Redis 连接 |
| `PV_MONGODB_URI`、`PV_MONGODB_DATABASE` | MongoDB 连接与数据库名，默认 `pv_topology` |
| `PV_MINIO_ENDPOINT`、`PV_MINIO_ACCESS_KEY`、`PV_MINIO_SECRET_KEY`、`PV_MINIO_SECURE`、`PV_MINIO_BUCKET` | MinIO 连接、TLS 和桶 |
| `PV_WORK_ROOT`、`PV_API_TOKENS` | 服务端工作目录根路径和 Bearer token 映射 |
| `PV_MAX_UPLOAD_BYTES`、`PV_MAX_REFERENCES`、`PV_MAX_PAGE_SIZE` | 单文件上限默认 64 MiB，参考图数默认 16，分页上限默认 200 |
| `PV_CELERY_QUEUE`、`PV_JOB_MAX_RETRIES`、`PV_JOB_LOCK_TTL_SECONDS`、`PV_JOB_CACHE_TTL_SECONDS`、`PV_WORK_SAVE_INTERVAL_SECONDS` | Celery 队列、任务重试、锁、进度缓存和工作目录保存间隔 |
| `PV_TASK_TIMEOUT_SECONDS` | 从任务 `created_at` 起算的硬截止秒数，默认 `3600`，`0` 立即超时。30 分钟是软目标 |
| `PV_MAX_MODEL_CALLS`、`PV_MAX_TOOL_CALLS`、`PV_MODEL_RETRIES` | 共享调用硬上限默认 `200` 和 `500`，模型重试默认 2 次 |
| `PV_RECURSION_LIMIT`、`PV_SKILL_MAX_COUNT`、`PV_SKILL_MAX_BYTES`、`PV_EXPERIENCE_DIR` | 递归步数、技能数量与单文件字节限制、已验证经验目录 |
| `PV_VLM_BASE_URL`、`PV_VLM_MODEL`、`PV_VLM_API_KEY`、`PV_VLM_MAX_TOKENS`、`PV_VLM_TIMEOUT` | 多模态模型网关配置 |
| `PV_SANDBOX_DOMAIN`、`PV_SANDBOX_KEY`、`PV_SANDBOX_IMAGE`、`PV_SANDBOX_TIMEOUT` | OpenSandbox 临时 Python 分析，未配置域时不启用 |
| `PV_LANGFUSE_PUBLIC_KEY`、`PV_LANGFUSE_SECRET_KEY`、`PV_LANGFUSE_HOST`、`PV_OTEL_ENABLED` | 可选可观测性配置 |

`compose.yaml` 是可选的本地部署。默认 profile 只启动 MySQL、Redis、MongoDB 和 MinIO，`api` 与 `worker` 位于可选的 `backend` profile。宿主机源码启动连接 `127.0.0.1` 上映射的端口，容器内后端使用 Compose 服务名。

## 原图工具与视觉探针

单张纵长 PDF 原图在图像预算内可自动分片，按从上到下顺序返回，整组共享原图引用。转录时用 `access.row_tiles` 传入各片的行列表，跨片边界仅合并完全相同且有组串编号的连续行。CAD 接入表仅在表格层唯一且具有文字候选层时自动试测。数量提示不自动确定重复页，最终范围由智能体决定。

安装 `service` 依赖后可用 `pv-topology-check-api` 验证 `PV_VLM_*` 对应模型能否读出合成图中的 `PV-OK`。运行该命令会调用配置的模型服务。

## HTTP 服务契约

接口使用 `PV_API_TOKENS` 配置的 Bearer token 鉴权。任务和结果只允许所属用户访问。当前权限边界仅按任务 `owner` 隔离，`projects` 和 `project_permissions` 只记录元数据。

HTTP 仅支持 2.0。省略版本或发送 `Accept: application/json;version=2.0` 均可。显式仅请求 1.0 或其他不支持的版本返回 `406`。字段见[统一数据契约与字段规范](docs/光伏电气拓扑统一数据契约与字段规范.md)。

2.0 分页按组串 UID 排序，预览标记 `preview: true`。正式下载是一个以 `manifest.json`、`topology.json`、`evidence.json`、`issues.json`、`report.json` 为键的 JSON 对象。发布完成后清理工作区与预览，保留首次预览记录、原图对象和正式版本。已提交的产物读取失败返回 `502`。

| 接口 | 用途 |
|---|---|
| `POST /jobs` | 以 multipart 提交 `project`、`source`、可重复的 `references` 和可选外部预期 `expected`，返回 `202`、任务标识和 `Location` |
| `GET /jobs/{job_id}` | 查询任务状态、进度、预览可见性与版本字段、正式版本和清单摘要 |
| `POST /jobs/{job_id}/cancel` | 取消尚无发布索引的任务，后续旧 attempt 写入被拒绝 |
| `GET /jobs/{job_id}/results?page=1&page_size=50` | 分页读取已发布版本的组串、连接和原图证据 |
| `GET /jobs/{job_id}/download` | 下载已发布版本的 2.0 文件包 |
| `GET /jobs/{job_id}/preview?page=1&page_size=50` | 读取当前可用预览。省略分页参数时返回完整单页预览 |
| `GET /jobs/{job_id}/preview/download` | 下载当前预览索引对应的完整预览 JSON |

输入只接受 PDF、DXF 或 DWG。单个文件或参考图数量超限返回 `413`，分页 `page_size` 超限返回 `422`，不存在或无权查看的任务返回 `404`。输入登记后若任务创建失败，已写入对象会被清理。

`GET /jobs/{job_id}` 返回 `preview_available`、`preview_first_available_at`、`preview_first_version` 和 `preview_version`。阶段预览与正式发布使用独立索引和摘要校验。`extract` 或 `commit_candidate` 成功保存工作区后生成独立预览版本，只有当前未取消、未被替代的 attempt 可以提交指针。首次预览记录 `preview_first_available_at` 和 `preview_first_version`，后续刷新、失效和重生成不改写这两个字段。

有效分类变化和正式发布都会使当前预览失效。此时 `/preview` 与 `/preview/download` 返回 `409`。已提交版本的对象缺失或摘要校验失败返回 `502`，分页参数错误返回 `400` 或 `422`。

`/results` 与 `/download` 只读取通过交付校验并发布的版本。未发布、`incomplete`、`failed` 或 `cancelled` 返回 `409`。只有 `completed` 或 `completed_with_unresolved` 提供正式结果。

## 预算、续行与恢复

`PV_TASK_TIMEOUT_SECONDS` 从任务 `created_at` 起算硬截止，恢复沿用同一截止时间。超过 30 分钟软目标后运行反馈提示收敛，任务仍可执行到硬截止。超时返回 `task_timeout`，Worker 保存工作区和可用预览，将任务结束为 `incomplete`。

动态预算保存在 `task_budget.json`。初始上限按盘点单元、参考图和页面信号估算，并受 `PV_MAX_MODEL_CALLS`、`PV_MAX_TOOL_CALLS` 约束。主智能体、普通子智能体和独立复核共用 `used`，`role_calls` 仅按 `lead` 和 `subagent` 记录审计用量。恢复沿用已消耗计数、增量额度与预算上限。

每累计 3 次有效进展事件，模型上限增加 `max(4, ceil(initial_model * 0.25))`，工具上限增加 `max(12, ceil(initial_tool * 0.25))`，均不超过硬上限。工作区同时记录 `revision` 和 `effective_revision`。`revision` 随工作区写入推进，`effective_revision` 只随有效进展推进。相同 `(unit_id, source_ref, full, overlay)` 的原图复看不产生有效进展，也不触发预算增量，调用本身仍计入已用额度。新证据裁片、复核观察、导致结果失效的分类变化、`record_string_count` 修订和有效提取写入才计有效进展。

主智能体有界续行最多 3 次。`finish_reason=length`，缺失 `finish_reason` 且输出 token 达到 `vlm_max_tokens`，或 `finish_reason=stop` 且已有工具活动、有效进展和无校验缺口时，运行时继续执行。连续两次截断且未同时具备工具活动与有效进展时以 `no_progress` 停止，3 次用尽时以 `limit` 停止。

模型失败按稳定类型归因。`400/413/422 model_invalid_request`、`401 model_authentication_failed`、`402 model_budget_exceeded`、`403 model_access_denied`、`404 model_not_found`、其余 4xx `model_request_rejected`、上下文溢出、拒绝和 `model_configuration_error` 不重试。`408 model_timeout`、`409 model_conflict`、`429 model_rate_limited`、5xx `model_service_unavailable`、连接和流错误可重试，默认重试 2 次。重试耗尽或不具可重试性的失败使任务结束为 `incomplete`，不发布正式结果。

历史压缩只修改发给模型的请求副本。最新图像批保留，较早图像块换成带原调用标识的占位。新选择或新查询出现后，更早的 `read_artifact(topology|manifest|issues)` 和 `query_primitives` 结果可换成摘要，只有节省超过 512 UTF-8 字节才替换。原保存产物、旧摘要和 MongoDB 检查点保持不变，回看时按原工具调用参数重取。该压缩不改变 Token 用量统计口径。

Worker 用 Redis 锁保护当前 attempt，并在 MySQL 认领任务。恢复时核对 MySQL 任务状态、输入摘要、MongoDB 检查点中的 `workspace_revision`、MinIO 工作区和已接受交付的选择摘要。发现缺失或失配时写入恢复问题，要求重新对账、`extract` 或 `commit_candidate`，不沿用旧候选。重试同一版本按摘要复用已写入内容，取消或被替代的 attempt 不能写入。

## 智能体角色、独立复核与经验

主智能体拥有整册操作和 `task`、`independent_review`、`record_string_count`、`run_python`、`request_delivery`。`analyst` 获得原图工具、规划、试验、读取试验、合并、匹配、编译、校验和 `read_candidate`，没有 `read_artifact` 或写工具。`reviewer` 只获得 `view_unit`、`query_primitives`、`calibrate_region`，禁止 `overlay=true`。只有主智能体可以修改共享分类、提取结果和候选。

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

专业模式提供 5 个整册工具和 15 个专业工具，两个 MCP 模式与 Python 入口共用同一套区域提取、接入匹配、编译和校验逻辑。

| 目的 | MCP 工具 | Python 函数 |
|---|---|---|
| 读取原图文字、路径、图层，校准区域参数 | `query_primitives`、`calibrate_region` | 同名 |
| 预览区域，独立试提取接线或接入表 | `plan_regions`、`trial_regions` | 同名 |
| 读取试验评分、组件、路线、表行和图集 | `read_trial`、`trial_glyphs` | 同名 |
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

`calibrate_region(mode="pdf_access")` 只适用于 PDF 页面，只读且不写查看记录或分类。状态取 `parsed`、`parsed_with_gaps`、`matched_no_rows`、`no_match`、`no_native_text` 或 `raster_region`，返回 `mode`、`source_ref`、`access`、`summary`、`notes` 和分页记录。结果只是原生文字观察，不是电气真值。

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
- `labels_matched / labels_review / labels_unverified` 统计带块数的原生文字和支持的 PDF 轮廓字核对结果。正向提取从字形图集自动读取三横杠、16 位的分片轮廓字，例如 `AB12-03-MPPT1-14`，也识别 `MTTP`。显式字形配置优先。反向核验重新测量全页每处笔画，不读取正向字典或接入表答案。两次识别共享模板，仍可能有相同的误读。
- `outline_labels` 统计完整识别的轮廓字位置。`cross_page` 按编号核对逆变器分组、MPPT 分栏、端子列和块数。`matched` 表示原图编号有唯一完整接入列，且各视图的 MPPT 和块数一致。`agreeing_views` 列出最多八对共同编号较多的页面，不自动合并页面或确认物理接线。缺号、重号或矛盾按编号生成 `cross_page_review`，附原图位置和候选列。已确认接入与唯一原表列直接矛盾时须修订。
- `cross_page.paired_code_conflicts` 统计同一逆变器下能唯一配对的缺号与重号。要求同源多页串标一致、实走块数一致、原表两列属于不同 MPPT 且能一一对应。此时可用 `cross_page_agreement` 确认 MPPT 并引用原表格位置，端子只保留候选。单页、多解或接入行已修正时不做自动配对。
- 有编号端子可依据组串编号栏的明确空闲标记判定未接入。斜杠还要求同表段有编号及块数样例、MPPT 归属唯一、列界完整且列内除端子号和斜杠外没有其他文字。空白不作空闲依据。占用和未接入证据冲突时保留 `unknown`。
- 同一串的接线标注和接入表块数一致、走线计数不同时，按 `plan_table_agree_trace_differs` 合并为一项，保留各页标签、线路及表格位置。登记未决须用非叠加原图覆盖全部证据区域。
- 单串详情只返回相关设备。超出分页预算且返回 `unresolved_scope=issue_refs` 时，按 `issue_id` 在问题清单中核读完整证据。`detail_scope=station_relations` 表示已省略重复的原始观测与设备证据列表，串联边证据仍保留。可用 `role=station` 和组串 UID 读取关联证据。
- `unexplained_access_cells` 统计 PDF 接入表组串编号行中未解释的编号。空白及备用位不算组串。`access_labels_matched` 只表示表内编号回查一致。接入值按独立可读的原始单元格或 CAD 句柄核对，见 `access_fields_matched / access_fields_unverified / access_conflicts`。
- `issue_groups` 按原因汇总，附受影响单元、有限数量的坐标和差异。使用非叠加原图覆盖每个待复核区域，跨页关系需核对两端。直接矛盾须修订。缺证或多解边经复核保留未决后，`checked_edges` 仍统计检查过的候选边，`series_edge_count` 只计已确认片段内的边。

工作结果状态取 `needs_classification`、`needs_correction`、`completed`、`completed_with_unresolved` 或 `failed`。`failed` 优先于待分类和问题状态，其他区域已有结果保留。服务层另维护 `queued`、`running`、`recovering`、`validating`、`correcting`、`completed`、`completed_with_unresolved`、`incomplete`、`failed`、`cancelled`。

`topology.strings[].evidence_status` 固定包含 7 项，值取 `confirmed`、`inferred` 或 `unresolved`。

- `label` 需要非空 `label_text`、非空 `evidence` 或 `basis` 以及对象 `source_ref`。标签状态为 `inferred` 或带 `match_evidence` 时为 `inferred`，状态为空或 `confirmed` 时为 `confirmed`，其他情况为 `unresolved`。
- `membership`、`order`、`edges` 依据路线证据和一致性判定。无 `trace_evidence`、`source_ref` 或 `source_refs`，以及缺成员、孤立共享成员、成员集合不一致时为 `unresolved`。路线状态 `traced` 对应 `confirmed`，`inferred` 对应 `inferred`，`membership_only` 的成员为 `confirmed` 且顺序与边为 `unresolved`。顺序只在路线有可追溯顺序且与成员一致时成立，边必须与顺序生成的相邻对完全一致。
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
```

CI 在只安装依赖、不安装项目包的条件下运行测试。Python 3.10 使用 `mcp` 额外依赖，Python 3.13 使用 `service` 额外依赖。`tests/test_service_evaluation.py` 覆盖评测清单、真值冻结、预览版本竞态、服务端计时、动作摘要、费用口径和 ASGI 生命周期；预算、续行、历史压缩、模型失败归因、子图复用、字形字符、接入校准、CAD 渲染、路线冲突、批量电气修正、PDF 极性和逐串证据状态也有专项测试。中间产物多版本缓存、staging 命中不写盘、未触碰节点保留、字典顺序与 `issue_id` 稳定、稳定 `string_uid`、串级编译与校验节点、结构化修订与失效反馈、增量重算、候选比较、择优与冻结裁剪、交付可信区域复用及冷测回退，以及工作区快照排除 `.artifacts` 与 `prepared-cache-*.json` 并保留胜出 `prepared.json`，由 `tests/test_workspace_artifacts.py`、`tests/test_artifact_dependencies.py`、`tests/test_artifact_flow.py`、`tests/test_string_incremental.py`、`tests/test_structured_revisions.py`、`tests/test_candidate_versions.py`、`tests/test_incremental_delivery.py`、`tests/test_region_dependency_cache.py` 和 `tests/test_preview_storage.py` 覆盖。

已实测的边界：

- 隔离真实 Redis、MongoDB、MySQL、MinIO、FastAPI 和非 eager Celery 已用脚本模型与合成图跑通。15:48:08 UTC 该合成样本从上传到可读预览为 1.454 秒，到正式结果为 1.889 秒；数值只代表这个样本，不代表整册或生产性能。
- 阶段预览、正式发布隔离、任务 `owner` 归属、动态预算、有界续行、修订独立复核、字形字符绑定、子图隔离与复用、Worker 恢复、经验 CLI 和专项评测均有对应测试。
- 曾有一次真实 VLM 直接运行主册得到相符数量，但未核读串标和接入表，不能据此判定验收通过。另一次真实图纸经 HTTP 服务和四存储到达阶段预览后，因第三方模型预算拒绝结束为 `incomplete`，未发布。

尚未验证的范围：

- **独立样本已核对，尚无第三方模型在整套真实验收图册上的端到端通过率。**后续真实验收报告由独立流程生成，本仓库不固化站点数量或验收答案。
- 真实生产规模图册的并发吞吐、超时和故障注入压力，以及 `compose.yaml` 的 `backend` profile 多容器全栈联调。
- Langfuse 和外部 OpenTelemetry 导出链路，以及项目共享授权接口。
