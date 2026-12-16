# 光伏电气拓扑提取

`pv_topology` 从一册 PDF、DXF 或 DWG 施工图及本次指定的参考图中提取逆变器、MPPT、端子、组串和组件关系。每册使用一个任务，所有区域汇入同一份整站拓扑。

- [自主智能体架构与交付边界](docs/自主智能体架构与交付边界.md) 记录服务的自主规划、独立核查、临时 Python 执行和正式发布边界。
- [光伏电气拓扑提取架构](docs/光伏电气拓扑提取架构.md) 记录现有工具库、自动运行器及包迁移验收。
- [智能体操作说明](SKILL.md) 说明如何调用现有工具看图、提取和纠错。

服务代码分布在 `pv_service`、`pv_agent` 和 `pv_topology` 三个包中，依赖方向为 `pv_service → pv_agent → pv_topology`。MySQL 管理用户、项目、任务状态、任务所有权和发布索引，MongoDB 保存结构化拓扑证据、工作记录和发布版本。LangGraph 通过 `langgraph-checkpoint-mongodb` 提供的 `MongoDBSaver` 持久化检查点。Redis 承担队列、缓存和分布式锁，MinIO 保存原始图纸、工作文件和发布结果。基础 MCP 工具支持 Python 3.10 及以上，服务与自主智能体支持 Python 3.11 及以上。

## 启动

以下命令在仓库根目录执行。根目录保留唯一的 `.venv`，由 uv 按 `pyproject.toml` 和 `uv.lock` 管理，本地运行直接从源码导入项目包：

```bash
uv sync --frozen --extra mcp --no-install-project
.venv/bin/python -B -m pv_topology.interfaces.mcp_server
```

`--no-install-project` 只同步锁定的依赖，项目代码由仓库根目录直接导入。各入口通过 `.venv/bin/python -m` 直接从源码运行。

MCP 使用 stdio。在客户端注册时替换项目目录并指向项目 `.venv` 的 Python。DWG 需要 LibreDWG 的 `dwg2dxf`，转换件保存在本次任务内。

```toml
[mcp_servers.pv_topology]
command = "/path/to/pv-string-topology/.venv/bin/python"
args = ["-B", "-m", "pv_topology.interfaces.mcp_server"]
cwd = "/path/to/pv-string-topology"
```

## 服务与自主智能体

服务入口由 FastAPI、Celery 任务执行器和 `pv_agent.runtime.run_booklet` 组成。上传接口创建任务后调用 `extract_booklet.delay(job_id)`。Worker 通过 Redis 任务锁保护同一次执行，在关系库中认领任务，从 MinIO 和 MongoDB 恢复任务工作目录，再把 `MongoDBSaver` 传给 `pv_agent.runtime.run_booklet`。智能体使用 Deep Agents 与 LangGraph 驱动专业 MCP 工具。主智能体通过 `request_delivery` 申请确定性校验，只有校验通过的版本才会发布到 MongoDB 和 MinIO，并在关系库中写入发布索引。

### 依赖安装

```bash
uv sync --frozen --extra service --no-install-project
```

`pyproject.toml` 和 `uv.lock` 是依赖的唯一来源。`service` 额外依赖包含 FastAPI、Uvicorn、Celery、Redis、SQLAlchemy、PyMySQL、MongoDB 驱动、`langgraph-checkpoint-mongodb`、MinIO、Deep Agents SDK、FastMCP、OpenTelemetry 和 Langfuse。基础 MCP 环境使用 `uv sync --frozen --extra mcp --no-install-project`，服务相关测试在基础环境中通过 `pytest.importorskip` 自动跳过。

### 配置

服务与智能体统一读取 `PV_` 环境变量。模块导入时不要求提供完整必填配置，API 处理请求或 Worker 执行任务时才加载 `ServiceSettings`。敏感值不要提交到仓库，运行日志和任务状态只保留脱敏信息。

| 环境变量 | 说明 |
|---|---|
| `PV_DATABASE_URL` | SQLAlchemy 连接串，生产选型为 MySQL，例如 `mysql+pymysql://USER:PASSWORD@HOST:3306/pv_topology?charset=utf8mb4` |
| `PV_REDIS_URL` | Redis 连接串，供 Celery 和 Worker 的任务锁、缓存使用 |
| `PV_MONGODB_URI`、`PV_MONGODB_DATABASE` | MongoDB 连接串和数据库名，数据库名默认 `pv_topology` |
| `PV_MINIO_ENDPOINT`、`PV_MINIO_ACCESS_KEY`、`PV_MINIO_SECRET_KEY`、`PV_MINIO_SECURE`、`PV_MINIO_BUCKET` | MinIO 连接和桶配置 |
| `PV_WORK_ROOT` | 服务端任务独占工作目录的根路径 |
| `PV_API_TOKENS` | 用户名到 Bearer token 的 JSON 对象，例如 `{"alice":"replace-with-token"}` |
| `PV_MAX_UPLOAD_BYTES`、`PV_MAX_REFERENCES`、`PV_MAX_PAGE_SIZE` | 单个上传文件字节上限（默认 64 MiB）、参考图数量上限（默认 16）、结果分页 `page_size` 上限（默认 200） |
| `PV_CELERY_QUEUE` | Celery 队列名，默认 `pv.extract` |
| `PV_JOB_MAX_RETRIES`、`PV_JOB_LOCK_TTL_SECONDS`、`PV_JOB_CACHE_TTL_SECONDS`、`PV_WORK_SAVE_INTERVAL_SECONDS` | 任务重试、锁有效期、进度缓存和工作目录保存间隔 |
| `PV_VLM_BASE_URL`、`PV_VLM_MODEL`、`PV_VLM_API_KEY`、`PV_VLM_PROVIDER` | 模型网关配置，默认连接 DeepSeek 兼容接口 |
| `PV_SANDBOX_DOMAIN`、`PV_SANDBOX_KEY`、`PV_SANDBOX_IMAGE`、`PV_SANDBOX_TIMEOUT` | OpenSandbox 临时 Python 分析配置，未配置域时不启用 |
| `PV_LANGFUSE_PUBLIC_KEY`、`PV_LANGFUSE_SECRET_KEY`、`PV_LANGFUSE_HOST`、`PV_OTEL_ENABLED` | 可选的可观测性配置 |

`compose.yaml` 用于可选的本地部署。默认 profile 只启动 `mysql`、`redis`、`mongodb` 和 `minio` 四项基础设施，`api` 与 `worker` 位于可选的 `backend` profile。后端从宿主机源码启动时使用 Compose 发布到本机的地址，容器内后端使用 Compose 服务名：

| 后端运行位置 | MySQL | Redis | MongoDB | MinIO |
|---|---|---|---|---|
| 宿主机源码 | `127.0.0.1:3306` | `127.0.0.1:6379` | `127.0.0.1:27017` | `127.0.0.1:9000` |
| Compose `backend` profile | `mysql:3306` | `redis:6379` | `mongodb:27017` | `minio:9000` |

宿主机地址对应 Compose 默认的 `127.0.0.1` 绑定和端口映射。修改 `PV_BIND_ADDRESS`、端口变量或 `PV_*` 连接配置时同步调整连接串，具体默认值以 `compose.yaml`、`pv_service/settings.py`、`pv_agent/settings.py` 为准。

启用 OpenSandbox 前应先预拉取 `python:3.12-slim`、`opensandbox/execd:release-1.3.0` 和 `opensandbox/egress:release-1.3.0`，避免首次创建沙箱时因镜像拉取超过默认 30 秒请求超时。

### 启动与接口

在仓库根目录分别启动 FastAPI 和 Celery Worker：

```bash
.venv/bin/python -B -m uvicorn pv_service.api:app --host 0.0.0.0 --port 8000
.venv/bin/python -B -m celery -A pv_service.worker:celery_app worker --loglevel=INFO --concurrency=2
```

这两个模块命令直接加载仓库源码，依赖由上面的 `uv sync` 准备。服务运行时由 Gateway 在任务工作目录启动专业 MCP 子进程；镜像通过 `PYTHONPATH=/app` 暴露源码，使用 `--no-install-project` 的本地环境需让项目根目录位于子进程的 `PYTHONPATH`，或以可编辑方式安装项目包。需要容器化后端时，可通过 Docker Compose 显式启用 `backend` profile。

接口使用 `PV_API_TOKENS` 中配置的 Bearer token 鉴权，任务和结果只允许所属用户访问。当前权限边界仅按任务 `owner` 隔离；`projects` 和 `project_permissions` 表只记录创建者元数据，尚未实现项目共享授权接口或鉴权查询。

上传文件或参考图数量超过限制返回 `413`，结果查询 `page_size` 超过上限返回 `422`。输入登记后若任务创建失败，已写入的输入对象会被清理。

| 接口 | 用途 |
|---|---|
| `POST /jobs` | 上传 `project`、主文件 `source`、可选重复字段 `references` 和可选 `expected`，返回 `202` 与任务标识及 `Location` |
| `GET /jobs/{job_id}` | 查询任务状态、进度和发布索引 |
| `POST /jobs/{job_id}/cancel` | 取消尚未发布的任务，后续执行写入会被拒绝 |
| `GET /jobs/{job_id}/results?page=1&page_size=50` | 分页读取已发布版本的组串、连接和原图证据 |
| `GET /jobs/{job_id}/download` | 下载已发布版本对应的完整 Delivery JSON |

上传文件在服务端命名为 `main.<ext>` 和 `refN.<ext>`，任务记录保存文件名到 SHA-256 的映射。任务未发布时结果和下载接口返回 `409`。任务完成状态为 `completed` 或 `completed_with_unresolved` 时版本可查询。无法满足交付条件时任务保留为 `incomplete`，不会发布部分结果。

### 源码技能位置

MCP 的 `read_artifact(role="skill")` 在源码运行时读取仓库根目录的 [SKILL.md](SKILL.md)，`pv_agent` 从 `pv_agent/skills/pv-booklet/SKILL.md` 加载内置的 `pv-booklet` 技能。`tests/test_minimal_mcp.py` 验证 `role="skill"` 返回根目录 `SKILL.md` 的完整正文。

## 智能体专业工具库

智能体通过 `pv_topology.tools` 调用 Python 函数，或用下面的命令启动专业模式。专业模式提供 5 个整册工具和 12 个专业工具。默认启动方式继续提供 5 个整册工具。两个入口都使用同一套区域提取、接入匹配、编译和校验逻辑。

```bash
.venv/bin/python -B -m pv_topology.interfaces.mcp_server --professional
```

| 目的 | MCP 工具 | Python 对应函数 |
|---|---|---|
| 从原图读取文字、路径、图层，测量接线参数 | `query_primitives`、`calibrate_region` | 同名 |
| 预览范围，独立试提取接线或接入表 | `plan_regions`、`trial_regions` | 同名 |
| 检查参数评分、组件、线路、表行和描边字形 | `read_trial`、`trial_glyphs` | 同名 |
| 选择各区域的试验，合并接线及匹配设备 | `merge_regions`、`match_access` | `merge_regions`、`match_candidate` |
| 编译串联边，核查整册覆盖、数量和冲突 | `compile_topology`、`validate_topology` | `compile_candidate`、`validate_candidate` |
| 查看候选，提交经复核的整站拓扑 | `read_candidate`、`commit_candidate` | 同名 |

### Python 调用

用 `TaskStore` 显式指定工作区，`runs` 可单独指定。以下示例接续已通过 `discover`、`view_unit` 和 `classify_units` 完成原图判读的任务。调用方可随时读取原图或试验记录，分别尝试不同区域参数，并在 `selections` 中选择与最终 `config` 匹配的试验。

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

主智能体通过 `tools.read_candidate(store, task_id, candidate, section="issues")` 和 `section="topology", string_id=...` 复核疑点。改动仅涉及串标、路线、接入行或电气字段时，可以带上 `config.corrections` 再次合并已有区域。改变测量参数、区域范围或字形映射时，重新试提取受影响的区域。复核后调用 `tools.commit_candidate(store, task_id, candidate)`。直接运行整册用 `tools.extract(store, task_id, config)`。

临时 Python 分析代码也可用 `prepare_plan(store, task_id, config)` 得到 `ExtractionPlan`，调用 `measure_regions(plan)` 取得内存中的 `RegionObservations`，包括 `manifests`、`tables`、`results`、`problems`、`references`。随后按需调用 `merge_wiring(plan, observations)`、`match_access(plan, merged)`、`compile_topology(connected["manifest"])` 和 `validate_station(plan, connected, topology)`。临时测量目录在测量返回时清理。

### 任务与证据

- 试验保存在 `runs/<task_id>/trials/<trial_id>/`，候选保存在 `candidates/<candidate_id>/`。多个候选可以共存。按区域选择试验时，服务检查任务归属、原图摘要、区域身份、参数和试验文件，按图册顺序合并。
- 提交候选要求全部单元完成分类。服务重建已选试验的拓扑并与已校验版本比较。原图更换、分类或工作结果变化时，旧候选会被拒绝。补看原图裁片可以继续复核当前候选。`extract` 和 `commit_candidate` 都可保存状态为 `needs_correction` 的工作结果。
- 主智能体负责写入共享工作结果。独立核查者可只获得原图、`query_primitives` 和 `calibrate_region`。现有工具分配由调用方控制。每个任务的试验和候选会随任务保留。

## 无人值守运行

`pv_topology.automation.runner`（自动运行器）复用同一套任务台账和提取核心，由程序驱动分诊、提取与问题修正；多模态模型只回答受限的看图问题：

```bash
export PV_VLM_API_KEY=...
export PV_VLM_MODEL=deepseek-flash
# 可选：PV_VLM_BASE_URL，默认 https://api.deepseek.com；也可覆盖模型名

.venv/bin/python -B -m pv_topology.automation.runner 图纸.pdf \
  --reference 接入图=连接表.dxf \
  --budget-seconds 900
```

首次部署可先验证视觉 API 连通性：

```bash
.venv/bin/python -B -m pv_topology.model.probe
```

该脚本生成一张写着 `PV-OK` 的小图，调用配置好的 `DeepSeekVisionClient` 并打印模型返回的 JSON；需要有效的 `PV_VLM_API_KEY`。

当前自动闭环覆盖：整页/布局分诊与归一化区域划分、PDF 接入表解析、自动试提取、`missing_label` 问题的看图补标、`missing_*/inferred_*` 设备字段的接入表复核，以及仅对已尝试且证据查完的受支持问题自动登记 `unresolved`。PDF 接入表优先尝试原生文字解析，原生解析无行时才调用模型转录；串标和模型转录的接入表会独立读取两次，结果不一致时最多再读一次并按多数确认；仍不一致时不提交修正（接入表回退原生解析或标记未决）。接入表已核读后仍无法与图面标识唯一对应的行/计数冲突、以及已做局部串标核读仍无标注的 `no_labels`，也会以 `unresolved` 收尾。未被自动处理、但 `can_defer=true` 且能定位到已实看单元的问题，同样以带整页 `checked_refs` 的 `unresolved` 收尾；不可延后或无法定位的问题保留为 open。全部状态记录在 `runs/<task_id>/auto_report.json`；报告包含阶段耗时、模型调用次数、修正/未决尝试、最终状态和问题计数，并记录模型名、提示词任务版本、管线版本和与交互路径同结构的 `issue_groups` 根因分组摘要。
分诊提示会明确区分组件布置图、桥架/电缆敷设图、总平面图与真正的组串接线图，避免把布置图中的组件阵列重复计入接线拓扑。
原生接入表或模型转录表若同一串号出现不同的 MPPT/端子分配（多列或合并表头被误拆），均视为不可靠；原生表回退模型分片转录，模型结果持续冲突时不提交该表。模型提示会明确要求多逆变器分区、多 MPPT 列和合并表头按行对齐，不能把同一串号复制到多个 MPPT。
自动提取产生的、无法定位到唯一对象的通用 `unresolved` 问题，在对应单元已留存实看视图且允许延后时，也会自动登记为未决。
当程序检测到至少三张全页接线图存在总图/分图轮廓重叠时，会让模型对比整页缩略图、轮廓数量和串标统计，重新给出 `extract`/`reference`/`duplicate_of` 决策并重新分类；重叠决策独立读取两次，不一致时最多再读一次并按多数确认。响应缺页、无提取页、重复目标非法或未形成多数时保留原决策并记录 `triage_errors`。
对缺少可计算组件轮廓的扫描接线页，会让模型判定是否为完整组件阵列；仅系统示意、局部示意或无关页自动改为 `reference`/`system` 或 `ignore`，避免把示意图当成待提取扫描阵列。完整扫描阵列仍需要 `raster_wiring` 参数才能提取。
矢量 PDF 的描边字形串标会先生成字形图集（`glyph-atlas.png`）；自动运行器让模型按图集顺序识别字形字符，独立读取两次，不一致时最多第三次按多数确认，再把 `glyph_map` 写回提取重算。这样可把 `"1-1(13)"`、`"N201"` 等未编码字形标签恢复为可匹配的串号，而不需要逐条截图识读。
页面分诊的多个批次、同一批次内多个单元的接入表转录、同一轮中多个缺失串标的补读，以及多个串的设备字段接入表查询，会并行调用模型；默认 4 并发，可用 `--concurrency` 调整。视图记录与分类提交保持加锁/串行，避免任务文件并发写入。

验收范围只包含逆变器、MPPT、端子、组串、组件成员及组件之间的串联关系（相邻边按无向边比较）；正负极方向不作为验收项，自动运行器不处理 `inferred_polarity`。模型输出始终是待校验输入，坐标、证据绑定和整站重算由程序完成。当前限制：扫描 PDF 的 `raster_wiring` 参数和部分 CAD 接入表图层选择仍需后续自动推导。

模型客户端按 DeepSeek 官方文档（2026-12-15 核对）的 OpenAI 兼容 `/chat/completions` 接口实现：默认模型 `deepseek-flash`（官方最新多模态模型 V4.1-Flash-1214），默认 JSON 输出模式与 `max_tokens=8192`，`base_url` 默认 `https://api.deepseek.com`；模型名、JSON 模式、输出 token 上限、超时与重试均可用构造参数或 `PV_VLM_*` 环境变量覆盖。官方支持 PNG/JPEG/GIF/WebP 图片、最多 600 张/请求、单图 32 MiB 与请求体 48 MiB 上限；图片会在推理前缩放到约 1300×1300，详细读取密集表格时应传入清晰裁片或分块。

当响应 `finish_reason` 为 `length`（输出被 token 上限截断）时，客户端会自动把 `max_tokens` 翻倍后重试，默认最多 3 次、上限 65536；仍截断时抛出明确错误，避免静默返回不完整 JSON。

自动运行器会把接入表区域以更高分辨率渲染（`--access-image-max-px`，默认 3200），当图像像素超过阈值时切成带重叠的纵向分片，并在同一次请求中按从上到下的顺序交给模型合并转录；提示要求模型只输出每行一次并保持原表顺序，以免放大后的表被整体缩小后文字不可读。模型返回后，程序会再次删除相邻且完全相同的非空数据行（重叠区残留重复），空行/备用行不折叠。

重复的 PDF 页面详细解析结果、CAD 文档解析和源文件 SHA-256 按文件路径、修改时间与大小缓存，供盘点、候选校准、区域提取和接入表解析复用；文件变化后缓存自动失效。

## 准确率评测

`pv_topology.evaluation.topology_eval` 用独立基准 JSON 对比预测的 `topology.json`：

```bash
.venv/bin/python -B -m pv_topology.evaluation.topology_eval predicted.json truth.json --tolerance 5
```

基准包含组件（中心/bbox/多边形）与组串（成员顺序、可选设备字段）；组件按几何就近一对一匹配，组串按成员重叠匹配，相邻边按无向边集合比较（整串反向等价），输出组件、串成员集合、无向相邻边及逆变器/MPPT/端子字段的准确率和预测未决计数。完整输入格式和统计口径见 [topology_eval.py](pv_topology/evaluation/topology_eval.py) 的模块说明。

### 整册批量基准

`pv_topology.evaluation.benchmark` 按清单逐册运行无人值守流程并汇总状态、耗时、模型调用次数和准确率指标：

```bash
.venv/bin/python -B -m pv_topology.evaluation.benchmark manifest.json --output results.json --tolerance 5
```

清单格式为 JSON 数组或 `{"booklets": [...]}`，每项至少包含 `source`，可选 `name`、`references`、`truth`、`label_pattern`：

```json
{"booklets": [
  {"name": "南岭学校二期", "source": "../pdf/南岭学校二期.pdf", "truth": "truth/南岭学校二期.json"}
]}
```

清单中的相对路径相对清单文件解析。CLI 使用 `DeepSeekVisionClient`（环境变量配置同上），将每册结果写入 `runs/<task_id>/auto_report.json`，并在汇总中记录 `completed`/`completed_with_unresolved`/失败数、总耗时、模型调用数和逐册 `topology_eval` 指标。存在真值的册会在顶层 `metrics` 中按计数合并，给出组件匹配、串成员、无向相邻边和设备字段的批次级微平均指标。

## 一册图纸的处理过程

| 工具 | 输入与用途 |
|---|---|
| `discover(source, reference_sources, label_pattern)` | 绑定原图、可选的具名参考图和 CAD 串标提示正则，返回 `task_id`、精简盘点与 `units[]`（`unit_id` 与精简 `signals`）用于安排查看；完整单元或原始页/布局用 `read_artifact` 按需读 |
| `view_unit(task_id, unit_id, bbox, scale, overlay)` | 返回原图 PNG。`unit_id` 可传最多 8 个整页 ID，批量查看各幅独立原图；省略 `bbox` 查看整页或布局，提取后可设 `overlay=true` 查看原始几何。只有成功返回图片的页记为已看 |
| `classify_units(task_id, units)` | 增量保存每页、布局及区域的用途和范围，返回分类数量 |
| `extract(task_id, config)` | 无参数时按图元测量并试提取。可补充参数组或局部修正。每次重新融合并检查整站 |
| `read_artifact(task_id, role, region_id, string_id, page, group, unit_id)` | 读取 `task`、`discovery`、`units`、`corrections`、`manifest`、`labels`、`issues`、`topology`、`result`、`glyphs` 或 `skill`。`discovery`/`units` 传 `unit_id` 或 `page` 读一个原始页/布局或完整单元；`manifest`/`topology` 可传 `string_id` 按串过滤，`topology` 传 `page` 分页列出全部串；`issues` 可传 `group` 从 `extract.issue_groups` 读一个根因组、传 `page` 分页；`glyphs` 用 `region_id` 和可选 `page` 读取图集；`skill` 返回本 Skill 正文 |

`discover` 的 `reference_sources` 形如 `{"接入图":"连接表.dxf"}`。主图 `source_id` 为 `main`，参考图使用指定名称。页和布局的 `unit_id` 形如 `P1`、`L1`、`ref1-L1`，以返回值为准。以下编号与坐标均为示例。

### 坐标契约

模块 `polygon`、`bbox`、`center` 使用所属清单或最终 topology 的 `source.coordinate_frame`；PDF 提取结果统一为 `drawing_xy`，不是原页面显示坐标。证据位置使用 `source_ref.coordinate_frame`：PDF 为 `pdf_display_pt`，CAD 为 `drawing_xy`。

- `pdf_display_pt`：PDF 页面旋转后的显示坐标，原点在左上，x 向右，y 向下，单位为 pt。
- `drawing_xy`：下游统一绘图坐标，x 向右，y 向上。PDF 的多页画布按页拼接，换算为 `x = x_display + x_offset`、`y = page_height_pt - y_display`；`x_offset` 取该页 `source.regions[].offset_x_pt`，不是区域裁剪偏移。
- PDF 线路的 `source_polyline_pt` 在 `pdf_display_pt`，`source_polyline_xy` 在 `drawing_xy`；叠到 PDF 原图用 `source_polyline_pt`，叠到 `drawing_xy` 画布用 `source_polyline_xy`。扫描路径可能只有 `source_polyline_pt`；CAD 只有 `source_polyline_xy`。优先调用 `view_unit(..., overlay=true)`，由它按来源选择坐标。
- `source_ref.bbox` 已在其 `coordinate_frame` 中，直接复用，不要再加 `x_offset` 或翻转 y。
- `source.bounds`（以及合并后的 `source.regions[].bounds`）是区域裁剪框，PDF 为 `pdf_display_pt`、CAD 为 `drawing_xy`；它不遵循模块几何的 `source.coordinate_frame`，不要对其加 `x_offset` 或翻转 y。

### 划定范围

从 PDF 整页 PNG 放大局部时，使用当前页原始预览像素，按 `x = bbox[0] + px / scale`、`y = bbox[1] + py / scale` 换算两角，再把 `[x0,y0,x1,y1]` 作为 `view_unit` 的 `bbox`。公式中的 `bbox` 和 `scale` 来自当前整页预览的返回值。换页时重新选框，即便同为竖版，图幅也可能不同。证据位置直接复用 `view_unit` 返回的 `source_ref`，不要按显示像素改写 `bbox` 或坐标。

大册可用相近尺寸的整页批量快速定位，再用局部 `bbox` 核对细节。每页或布局都要有整页、非叠加原图作为分类证据，批量中未返回的页要单独补看。`discover` 候选只用于安排查看顺序。每批看图后即可提交该批，或把已看多批一次提交 `classify_units`；每页 `reason` 只记一处可见用途或区分事实。整页 `wiring` 写串线穿行、折返或端点特征，`access` 写表头或分组。串标、圆形端点和线槽不能证明接入设备，建筑名称、设备编号和出线去向留到核对实体时另附原图，不从相邻页沿用。`read_artifact(role="units")` 的 `views` 只反映成功返回图片的实看记录，最终用 `classified`、`units` 和 `pending_review` 核对覆盖。

若 PDF 页的 `signals.word_count` 和 `signals.label_count` 均为零，且拟提取整页或区域的 `wiring`，分类前逐页放大阵列和折返线路旁的串标。核读局部原图，整页预览和路径叠图不能代替。分类理由只描述线路特征，描边串标的精确拼写留到字形图集核读。

`classify_units` 每次返回当前整册已分类的接线单元 `wiring_units`、接入单元 `access_units` 和重复项到保留项的映射 `duplicate_of`。混合页可同时进入两份清单。整页接线去重前分别放大总图和分图对应区域，确认完整覆盖后只保留一套接线。`reason` 记两侧页码、局部原图位置和对应的阵列缺口、折返或端点。精确串标、块数及端口在提取后按原图核读。仅局部重复时按区域处理，不能整页排除。核实清单后单独调用 `extract`。

分类完成后，主 PDF 有至少三张按整页提取的接线页时，程序复用组件轮廓测量。恰好选中两张整页接线图时，若另有唯一一张盘点建议接线、分类为参考且未标重复的主图整页，也将它纳入复核，提取清单保持不变。如果其中一页的候选数等于其余页之和，返回 `overlap_review`，其中 `overview` 为疑似总图，`outline_counts` 为各页组件轮廓数。采用三横线串标的页面另返回 `label_counts`，为完整串标候选数。`label_count=0` 仍可能存在描边串标。放大所有提示页核对实物范围；覆盖等价且某页串标更完整时，从该页提取并保留其余页为参考，不能据数量删页、补写缺失字形或把总图文字写成分图原文。数量吻合的独立屋面仍全部保留，未触发提示的页面也可能局部重叠。

PDF 接入区域缺少规格时，`access_review` 按区域列出原因。按表内行距和列间隔补交完整的 `access` 对象，包括 `row_tolerance_pt` 和 `column_tolerance_pt`。也可通过 `config.calibration.access_tables` 补齐。提取会先核对合并后的规格，再开始处理各区域。

以下对象是 `classify_units` 的 `units` 参数。

```json
{
  "P1": {"decision": "reference", "roles": ["notes"], "reason": "P1 图纸目录"},
  "P2": {"decision": "extract", "reason": "左侧串线穿过阵列，右侧为直流配置表", "regions": [
    {"region_id": "roof-A", "role": "wiring", "bounds": [10, 10, 610, 510]},
    {"region_id": "table-A", "role": "access", "bounds": [630, 10, 810, 510],
     "access": {"row_tolerance_pt": 1, "column_tolerance_pt": 3}}
  ]},
  "P3": {"decision": "reference", "roles": ["wiring"], "duplicate_of": "P2", "reason": "P3 detail 与 P2 overview 折返位置对应"},
  "P4": {"decision": "ignore", "roles": [], "reason": "空白页"},
  "ref1-L1": {"decision": "reference", "roles": ["access"], "reason": "表格列出 Q1 的端子和组串",
              "access": {"access_table_layer": "表格", "access_text_layer": ["文字"],
                         "inverter_group": ["Q1=INV-A"]}}
}
```

- 非重复的整页 `reference/notes` 只记录页码和原图可见用途，如封面、图纸目录、材料表或设计说明。区分实体需要的图号另附同页放大原图。
- 整页接线图使用 `{"decision":"extract","roles":["wiring"],"reason":"P1 串线在阵列内折返"}`。默认区域编号为 `P1-R1`。同页多图框用 `regions`，每个区域提供独立的 `region_id`、`role`、`bounds`。移除单个区域用 `{"region_id":"roof-A","remove":true}`。
- `wiring` 提取路径，`access` 解析表格，`system`、`drawing`、`notes` 供智能体核对。`reference` 下的接入表参与整册关联。重复单元或区域用 `duplicate_of` 指向保留对象。
- PDF `access.title` 精确匹配表内每个逆变器分区的标题，默认“逆变器接入表格”。只在原文不同时覆盖，不能用概括图名代替。空表返回 `needs_correction`，检查区域边界、实际标题和行标签后重新分类。
- 标准 PDF 接入表从每个分区的“逆变器编号”列读取唯一原生文字，省略 `inverter_id_pattern`。无此列的非标准表可按原文指定该正则。编号缺失、多值或与显式规则冲突时，查看对应分区和候选原文。`data_x_bounds_pt` 默认使用区域横向范围，需包含完整 MPPT 单元格及其两侧分隔线。
- PDF 接入表没有原生正文时，由模型看原图核读、不依赖其他工具，可在该区域的 `access.rows` 提交转录行；只接受 PDF 页面，不用于布局。长表按真实表块分块，区域可给一个非叠加 `access.source_ref` 由所有行共用，单行 `source_ref` 覆盖它，每个 bbox 都要落在区域 `bounds` 内。用 `access.columns` 给列名、`access.rows` 写等长二维行按列对齐（字典行仍兼容），按原行顺序整表逐行核读，备用位保留、合并单元格逐列对齐，一路 MPPT 可含多串。必填 `group_id`、`mppt`、`terminal`，可选 `string_id`、`inverter_id`、`count`；`string_id` 省略或置空表示备用位，`count` 省略或给 0，工具自动标 `reserved`。每完成一块及时 `extract` 保存，避免逐行重提或长篇摘要。工具保留 `candidates`、`claims` 并暴露 `candidate_group_ids` 作备用证据；串标原文不改写，只在关联时忽略空白，字段冲突保留双方原值并标 `unresolved`，不按区域名或行序覆盖。同一页不同 `region_id` 分块共存，同一 `region_id` 重提整块替换，改表时重发该区域完整行块。
- `scope.regions` 也写入这份台账。例如在已看图分类的两页上应用 `{"scope":{"regions":[{"pages":[1,2],"role":"wiring"}]}}`。CAD 使用 `layout` 和 `bounds`。范围参数不能替代原图核对。未决定的单元仍列在 `pending_units` 中。
- 系统对同一实体以及视觉和几何均相符的 PDF 副本去重。智能体确认不同视图代表同一物理区域时，可给相关区域指定相同 `physical_id`。`transform` 是把该区域的组件多边形映射到共同坐标系的六个数 `[a,b,c,d,e,f]`，对应 `(a*x+c*y+e, b*x+d*y+f)`。相同串号本身不足以证明重复或续接。

```python
png, view = view_unit(task_id, "P13", bbox=[110, 45, 570, 320])
config = {"calibration": {"access_tables": [{"page": 13, "rows": [
    {"string_id": "N201 ZC01", "group_id": "N201", "mppt": "MPPT1",
     "terminal": "PV02", "count": 16, "source_ref": view["source_ref"]}
]}]}}
```

### 参数与证据

新任务默认调用 `extract(task_id)`。程序根据当前区域的组件轮廓、线色、宽度、图层及文字选择候选。小字用 `view_unit` 从原图重渲染。若有覆盖提取范围的材料表或设计汇总，取完整一行使材料名、单位和数量同框，或取包含总量的完整说明句。`config.declared_totals.source_ref` 使用该行或说明句的真实非叠加原图视图（整页或局部均可），直接复用 `view_unit` 返回值。同一任务后续自动沿用。需调整范围时重新调用 `view_unit`，不要按显示像素另算出处。缺少依据的字段省略。

```python
config = {"declared_totals": {"module_count": 2, "source_ref": view["source_ref"]}}
```

合并后 `module_check` 对照设计量 `design`、组件数 `inventory`、唯一归属数 `assigned` 和逐串声明块数合计 `string_total`。任一串缺少块数时合计为 `null`。`consistent` 为 `false` 时按 `issues` 的原图位置回查，包括逐串差异相互抵消的情况。范围未完成或缺证且未发现矛盾时为 `null`。`true` 仅说明数量一致，仍需核实线路与设备。

候选不唯一时先检查 `issues` 和原图，需要指定画法时再提供具名参数组。单组配置自动选用该组，示例中的 `view` 是自定义名称。

```json
{
  "mode": "pdf",
  "parameters": {"view": {
    "module": {"stroke": [0.4, 0.4, 0.4], "size_pt": [20, 10], "size_tolerance_pt": 0.05},
    "cable": {"encoding": "stroked-polylines", "stroke": [[0, 0.5, 0]],
              "width_range": [0.62, 0.67], "min_span": 15, "join_tolerance": 0.05},
    "label": {"style": "native_text", "id_pattern": "(Q1-\\d+)\\((\\d+)\\)",
              "match_distance_pt": 12, "match_margin_pt": 2}
  }}
}
```

区域 `parameters`、`unit_parameters`、`by_role.wiring` 按此顺序选择 `config.parameters` 中已定义的组。显式指定 `unit_parameters` 后，单组参数不再自动套用到未指定的其他页。规划时若选中未知组名，本次提取会在写入台账和更新结果之前停止。同一任务会沿用上次配置，旧任务已保存的错误角色选择可用 `{"by_role":{}}` 清除。

`classify_units` 的 `scan_review` 提示检查缺少组件轮廓的扫描接线页。若用首尾几个符号示意整串，按 `decision=reference`、`roles=["system"]` 登记。纯系统页 `reason` 只记同页已核读的局部视图名或取景框及图形特征，如简化组件串接至输入端、开关柜一次接线。串号、设备号和端口编号留到放大完整设备框后逐串反查。确有完整阵列的整页扫描接线图，选用含 `raster_wiring` 的参数组。整页栅格且未发现组件轮廓时，无扫描参数的整页 `wiring` 保留在 `pending_units`，其余有效区域仍可计算。

实体路径确定后，核对设备号与屋面图注，从每串的串标和末块沿线读到 MPPT，再从该输入端逐条反查，保留跳号及同端多串。用 `electrical` 引用图注和系统图的真实非叠加原图视图补充设备关系，可跨页、跨参考图。

PDF 支持 `stroked-polylines`、`filled-triangles`、`filled-stroked-ribbons`。自动校准会归并同色、大小相近的组件轮廓，按当前尺寸组确定串标匹配距离。原生文字可识别 `Q1-01(2)` 和 `S01(14)` 等标注。短串号只表示局部编号，重号时需结合区域或逆变器核实归属。描边字形可提供 `calibration.glyph_distance` 和 `glyph_map`。扫描件使用 `raster_wiring` 及 `label.raster_outline_bounds_pt`，需根据原图指定参数。扫描 PDF 与单独的位图文件有不同的输入格式，服务只接受 PDF、DXF 和 DWG。

PDF 串标中心附近没有候选线路、且能读出串号和块数时，按原距离从文字框边缘补查。只有唯一近线、组件穿越无歧义、块数相符且无其他标注占用或竞争时，才保留这条推断关联。`match_evidence.method` 为 `unique_bbox_declared_count`，候选距离从文字框量起。

自动校准比较完整轮廓及按同色边段闭合的矩形数量，优先试算穿过多个组件的线路。有原生串标的带状线会比较拼接前后结果。若只找到轮廓，区域返回 `needs_correction`，保留区域证据，不计入有效拓扑。

若 `region_results` 出现 `outline_review`，逐处核对原图后，向 `extract` 提交 `config`，例如 `{"outline_reviews":{"P1-R1":[{"seqnos":[81,109],"reason":"原图斜线填充的屋面开口"}]}}`。按实际区域号列出确认的非组件，每个轮廓照录 `source_ref.seqnos` 全部图元号，全部保留时提交该区域的空列表。程序复用本任务该区域的实测参数，只更新 `module.exclude_outlines`。无需抄写参数，不要按设计总量删减轮廓。

`parameters.label.style` 为 `dash` 或 `fragmented_three_dashes` 时，先不传 `page` 调用 `read_artifact(task_id, role="glyphs", region_id="P1-R1")` 读取图集页和 `pages[].glyph_ids`，再从 `page=1` 起逐页调用 `read_artifact(task_id, role="glyphs", region_id="P1-R1", page=1)` 获取该页 PNG 和 `glyphs` ID（`page` 从 1 开始）。每行六格，末行按实际格数，对照图集和原图逐行核读，同形横线也要逐格保留。将各区域已确认的字形 ID 到单字符的映射合并为一份 `config.glyph_map`，在同一任务重新调用 `extract`。没有认出的字符保留待核。按串调用 `read_artifact(task_id, role="topology", string_id="...")` 和 `read_artifact(task_id, role="manifest", string_id="...")` 核对 `label_text`、`access_rows`。图集 ID 只用于映射，不能代替串标；图面串标不能消除表内重号或缺号。

CAD 自动试算完整多段线和分段线。可显式选择 `cad_polyline` 或 `cad_segmented`。前者可设置 `terminal_blocks`，后者包含 `module_size`、`size_tolerance`、`wire_color`、`label_pattern`、`join_tolerance`、`min_intersection`、`max_center_offset`、`match_distance`、`match_margin` 等参数。两者都在区域合并后统一匹配接入表。

```json
{"mode":"cad_polyline","parameters":{"roof":{"module_layer":"组件","wire_layer":"直流线","label_layer":["串标"]}}}
```

显式参数组整组替换：补 `terminal_blocks` 时一并保留已用的 `label_layer`、`wire_layer` 等字段，重算后对照拓扑变化。

已有原图清单可用 `mode=manual_pdf` 和 `manifest` 提交。清单含 `source`、`inventory`、`labels`、`routes`、`unresolved`。`inventory.type=explicit` 时用 `modules`，每块组件有 `module_id` 和 `bbox` 或 `polygon`。`grid` 使用 `row_bounds`、`column_bounds` 和 `occupied_runs`，路径可用 `row_runs`。只知道组串时保留 `labels`，缺失路径会生成问题。

### 根据问题修正

从 `issues.issues` 读取原图位置和目标 ID。`view_unit` 使用其中的 `source_ref.unit_id` 与 `bbox`。回到同一任务，只提交发生变化的 `config.corrections`。

先处理只接一台逆变器的屋面。同批取完整图注和系统图设备框，核读逐串接入段直至末行，逐端反查串号和末块。每核完一台就提交，`inverter_id` 引用屋面说明，`mppt` 引用系统图。重号用路径区分，`candidate_group_ids` 与串标前缀相悖时记录两种依据，缺少直接接入证据就留空。整页或布局的非叠加视图是分类前提；`checked_refs` 复用实际看过的相关非叠加原图 `source_ref`，整页或局部均可，但须与问题位置同页且取景相交，不改写定位。同一证据可供多个问题引用。缺表附目录及系统页，重号或数量冲突附完整线路、设备名称和表内行列。截断的行、单个串标框不足以支持这些判断。

```json
{
  "corrections": [
    {"type":"label","region_id":"roof-A","route_id":"R-07","string_id":"Q1-03","count":2,"bbox":[95,90,145,105]},
    {"type":"electrical","region_id":"roof-A","route_id":"R-07","inverter_id":"Q1",
     "status":"inferred","basis":"串标前缀与相邻逆变器框编号一致",
     "source_ref":{"source_id":"main","unit_id":"P1","page":1,"coordinate_frame":"pdf_display_pt","bbox":[70,60,145,105]}},
    {"type":"electrical","region_id":"roof-A","route_id":"R-07","mppt":"MPPT2","terminal":"PV3",
     "status":"confirmed","basis":"接入表第三列与线路标注一致",
     "source_ref":{"source_id":"main","unit_id":"P2","page":2,"coordinate_frame":"pdf_display_pt","bbox":[712,20,740,105]}}
  ]
}
```

| `type` | 定位与提交内容 |
|---|---|
| `label` | `region_id`、`route_id`、`string_id`、`bbox`，可带 `count`、`group_id`、`label_text` |
| `route` | `region_id`、`route_id`、`basis`，提供区域原始 `ordered_module_ids` 或无序 `member_ids` 之一 |
| `access_row` | `region_id`、`row_id`、`basis` 及改正的 `string_id`、`count`、`inverter_id`、`mppt`、`terminal` 字段 |
| `continuation` | 两条路径的 `from_route_id`、`to_route_id`，前段末组件 `from_module_id`、后段首组件 `to_module_id`、原图续接标记 `marker` 和依据 `basis` |
| `electrical` | `region_id`、`route_id`、`basis` 及 `inverter_id`、`mppt`、`terminal` 至少一项。`source_ref` 取实际核读的非叠加原图视图，可跨页、跨参考图；`confirmed` 必须提供，推断值单独提交并标注 `status=inferred` |
| `unresolved` | `issue_id`、`reason`、非空 `checked_refs`，例如 `[{"source_id":"main","unit_id":"P2","page":2,"coordinate_frame":"pdf_display_pt","bbox":[60,30,160,110]}]`。仅适用于 `can_defer=true` 的问题 |

同类型、同目标的新修正更新旧决定。使用原定位键和 `remove=true` 可撤销。路径变化后找不到原对象会产生 `stale_correction`，需要重新定位。重算期间保留其他区域的有效几何。同一任务按顺序调用，原图替换后重新 `discover`。

### 提取引擎的工作状态

下表描述本地任务 `result.json` 的状态。服务层另行校验交付版本并维护发布索引，详见[自主智能体架构与交付边界](docs/自主智能体架构与交付边界.md)。

| `status` | 含义 |
|---|---|
| `needs_classification` | 无失败且仍有 `pending_units`，先看整页并提交分类 |
| `needs_correction` | 无待分类或失败，但 `open_issues > 0`，按 `issues` 回查 |
| `completed` | 无待分类、无失败，`open_issues` 和 `unresolved_issues` 均为 0 |
| `completed_with_unresolved` | 无待分类或失败，所有可推迟问题已提交 `type=unresolved`，`open_issues=0` |
| `failed` | 原图变更或区域计算失败；优先于待分类和问题状态，其他区域结果保留 |

任务产物通过 `read_artifact` 读取：`units` 保存范围与查看记录，`corrections` 保存修正，`manifest` 保存原始候选与来源，`topology` 保存组件、组串和电气连接，`issues`/`labels` 提供回查位置，`result` 汇总覆盖、缓存复用、问题数量和逐字段证据状态。`manifest` 和 `topology` 可按 `string_id` 过滤；过滤后的 `topology.selection` 标明范围，`summary` 仍为整站汇总。

`canonical` 仅表示几何顺序。`membership_only` 保留成员且无串联边。`electrical_topology.string_connections` 分别记录逆变器、MPPT 和端子的 `confirmed`、`inferred`、`unresolved` 及依据。通过内部检查不等于真实图册的独立准确率。

## 开发验证

```bash
uv sync --frozen --extra service --no-install-project
uv lock --check
.venv/bin/python -B -m ruff check pv_topology pv_agent pv_service tests
.venv/bin/python -B -m pytest -q -p no:cacheprovider
```

上述依赖与工具命令显式使用 `uv` 和 `.venv`，项目代码由仓库源码加载。CI 的 `test` 任务在两套环境使用 `--no-install-project`，只安装依赖并从源码运行测试：Python 3.10 使用 `mcp` 额外依赖，Python 3.13 使用 `service` 额外依赖。`lint` 任务检查锁文件并运行 Ruff。`tests/test_service_integration.py` 依赖 service 额外依赖，在 Docker 守护进程或隔离镜像不可用时自动跳过。

当前自动化验证覆盖：

- 持久化与恢复：隔离真实 MongoDB 8.0、MinIO、Redis 和 MySQL 8.0 的分项验证，以及非 eager 独立 Celery Worker smoke，覆盖输入保存、工作区恢复、`MongoDBSaver` 检查点、发布幂等、逐串证据分页、下载完整性、锁和缓存行为。
- 正常入口跨层链路：`tests/test_service_integration.py` 从 `POST /jobs` 出发，经 Celery `extract_booklet`、Worker 执行器、真实 Deep Agents/LangGraph 图（脚本化模型）、专业 MCP 工具和确定性 `inspect_delivery`，完成发布、`/results` 分页与 `/download`。覆盖已确认交付与 `completed_with_unresolved` 正整数未决计数。该用例使用 SQLite 关系库隔离替代和 Celery eager 执行。
- 真实统一 VLM 链路：一张合成图经 `run_booklet` 使用真实多模态模型，配合 `MongoDBSaver`、Redis、MinIO 和 SQLite 关系库，完成 `request_delivery`、`Storage.publish`、`Repository.finish`，并通过 FastAPI 状态、分页和下载验证，版本与 SHA-256 一致。该验证限定于合成链路，不代表真实图册的语义准确率。
- 隔离执行与可选容器部署：OpenSandbox 1.3.1 已真实执行合成 Python，kill 和 close 均成功。当前仅核对 Docker Compose 配置，默认只启动 MySQL、Redis、MongoDB 和 MinIO，`api` 与 `worker` 位于可选的 `backend` profile；未对当前版本重新构建或实测容器镜像。
- 专项回归：结构化委派范围、工作区版本一致性和重试耗尽三项审查问题已修复；API 鉴权与任务归属、取消竞争、发布完整性、Redis 锁与缓存、网关角色隔离和专业 MCP 工具均有专项测试覆盖。

尚未在本环境验证的范围：

- 真实图册的语义准确率、真实生产规模图册的并发吞吐、超时和故障注入压力。
- `compose.yaml` 的 `backend` profile 多容器全栈联调，以及 Langfuse 和外部 OpenTelemetry 导出链路。
- 真实 VLM 合成链路使用 SQLite 关系库，不等同于真实 MySQL 8.0 与全部服务同时接入的端到端部署验证。
