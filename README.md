# 光伏电气拓扑提取（pv-string-topology）

从整册光伏施工图（PDF 图册、DXF/DWG、位图）中还原 **逆变器 → MPPT → 组串 → 组件** 四级电气关系，交付带原图定位证据的拓扑、逐串复核索引和可复算的发布结果。

项目由三部分组成：

- **技能文档**：`SKILL.md` 与 `references/`，定义智能体工作流、任务字段与画法指南；
- **本地 MCP 服务**：`scripts/topology_mcp.py`，暴露 7 个工具，按整册任务保存配置与产物；
- **确定性引擎**：`scripts/*.py`，完成几何提取、清单生成、拓扑编译、门禁判定与发布审计。

核心原则：**只交付原图能证实的关系**。无法唯一确定时保留候选与未决，不虚构连线。

## 能力范围

| 输入 | 画法 |
|---|---|
| 矢量 PDF | 四角组件轮廓；`stroked-polylines`、`filled-triangles`、`filled-stroked-ribbons` 三种线迹编码；原生文字或描边字形串标；原生接入表 |
| 扫描 PDF | 组件符号与走线的栅格轮廓提取；串标与 MPPT 括线共用字形图谱复核 |
| DXF / DWG | `cad_polyline`（按颜色多段线）与 `cad_segmented`（分段直线 + 块/多段线轮廓）两种画法；DXF 接入表；DWG 经 `dwg2dxf` 转换 |
| 位图 | `manual_image` 清单模式，人工判读后按契约录入 |

各画法的识别结果都落到统一的提取清单（manifest）再编译，因此校验、证据与审计逻辑保持一致。

## 仓库结构

```
SKILL.md                    参考导航（流程由 MCP 工具描述与阶段响应给出，此处只指向领域手册）
references/                 领域判断手册与契约：画法与校准、复核规则、清单语义、任务字段、MCP 调用示例、JSON Schema
  vector-workflow.md        role=calibration
  agent-review.md           role=review_rules
  manifest-format.md        role=manifest_rules
  task-contract.md          role=fields
  mcp-workflow.md           role=workflow
  io-schema.json            role=io_schema
scripts/topology_mcp.py     MCP 服务（discover / advance / extract / finalize / read_artifact / view_evidence）
scripts/run_topology.py     任务编排与发布审计引擎（execute / outcome，由 MCP 调用）
scripts/extract_*.py        PDF / CAD 提取器（引擎按进程内调用执行；各自保留独立命令行供调试）
scripts/compile_topology.py 清单 → 拓扑 + 校验报告 + SVG 预览（纯函数）
scripts/review_*.py         范围、留样、覆盖与证据复核
scripts/render_*.py         原图叠加、电气总览与区域渲染
scripts/test_*.py           提取、编译和发布回归测试
agents/openai.yaml          技能界面元数据
```

## 环境要求

- Python **3.10+**（使用 `itertools.pairwise`、`zip(strict=True)`、`X | Y` 类型标注）
- Linux 或 macOS：任务锁使用 `fcntl` 与 `O_DIRECTORY`，留样冻结与取证裁片使用硬链接；**Windows 未支持**
- DWG 输入需要 LibreDWG 的 `dwg2dxf` 可执行文件；DXF/PDF/位图不需要外部二进制
- 依赖：`ezdxf`、`PyMuPDF`、`Pillow`、`shapely`（GEOS ≥ 3.10）、`opencv-python-headless`（扫描件）、`matplotlib`（CAD 视图）；MCP 服务另需 `mcp>=1.30,<2`

## 安装

```bash
python3 -m pip install -r requirements.txt       # 提取、编译与渲染
python3 -m pip install -r requirements-mcp.txt   # 额外安装 MCP 服务端
```

本项目以源码方式运行，`pyproject.toml` 只承载元数据与 pytest/ruff 配置；依赖以 `requirements*.txt` 为准。

## 使用方式一：MCP（智能体）

### 注册服务

```toml
[mcp_servers.pv_topology]
command = "python3"
args = ["scripts/topology_mcp.py"]
cwd = "/path/to/pv-string-topology"
env = { PYTHONDONTWRITEBYTECODE = "1" }
startup_timeout_sec = 60
tool_timeout_sec = 600
```

确认 `python3` 指向已安装 `requirements-mcp.txt` 的解释器。

也可以脱离全局环境，用 `uv` 离线拉起（需事先缓存依赖）：

```toml
[mcp_servers.pv_topology]
command = "/root/.local/bin/uv"
args = ["run", "--offline", "--quiet", "--no-project", "--python", "python3", "--with-requirements", "requirements-mcp.txt", "python", "scripts/topology_mcp.py"]
cwd = "/path/to/pv-string-topology"
startup_timeout_sec = 60
tool_timeout_sec = 600
```

**`cwd` 是隐式契约**：任务数据写入 `$cwd/runs/mcp/<task_id>/`（仓库根下的 `runs/` 已加入 `.gitignore`）。

### 工具与推进方式

| 工具 | 用途 |
|---|---|
| `discover(source, reference_sources)` | 绑定原件与参考件，返回 `task_id`、页/布局盘点、范围模板 |
| `extract(task_id, config)` | 提交 `scope`、`holdouts`、`extraction`、`review`；缺项时按 `next_action.fields` 补齐 |
| `advance(task_id, config)` | 自动执行可确定的检查与重跑，直到需要图纸判断或完成发布 |
| `finalize(task_id, config)` | 批量写回复核结论，审计并发布 |
| `read_artifact(role, ...)` | 读参考手册或任务产物；手册 role 为 `calibration` / `review_rules` / `manifest_rules` / `fields` / `workflow` / `io_schema` / `skill`，诊断的 `guide` 字段会指名该读哪个；`role="audit"` + `publication_id` 复算历史发布 |
| `view_evidence(request)` | 返回原图裁片、PDF 对象/几何、表格网格、CAD 视图、草稿叠加 |
| `view_evidence_batch(requests)` | 一次提交 1–4 个取证请求 |

工具边界是强类型的：四个任务工具返回 `TaskResult`，`read_artifact` 返回 `ArtifactResult`，取证工具返回 `EvidenceResult`，`config` 与 `request` 按模型校验、未知字段直接拒绝（详见 `references/task-contract.md`）。

典型流程：`discover` → `advance` →（需要图纸判断时）`view_evidence_batch` →（交付）`read_artifact`，`advance` 会自动推进提取、复核与发布，终态为 `completed` 或 `completed_with_unresolved`。`extract` 与 `finalize` 保留为兼容与调试入口，调用方无需自己编排它们的顺序。每次返回带 `stage` 与 `task_revision`；`review_work` 给出该工作项的 `reason_code`/`why`/`requests`/`submission`/`completion`/`recovery` 与稳定的 `work_id`。整册复核是发布的必要条件，且新任务默认就是最强的 **source-first** 级别（`whole_book = {guided: true, source_first: true}`）；没有整册复核的任务发布时会被 `whole_book_required` 拦回，不会产出交付物。

## 引擎入口与回归

`run_topology.py` 只作为引擎与库存在，没有命令行入口；调用面只有 MCP 服务，回归与批处理测试直接调用它的 Python API：

```python
from run_topology import execute, outcome

result = outcome("discover")                       # 结果字典，与 MCP 返回同构
execute("discover", Path("task.json"), result)      # 或 "extract" / "finalize"
execute("audit", Path("task.json"), outcome("audit"), publication_id)   # 复算历史发布
```

- 任务文件的 `source` 与 `output_dir` 相对任务文件所在目录解析；输出目录必须为新目录或已绑定同一原件。
- 任务字段：`reference_sources`（独立接入表/系统图）、`extraction`、`holdouts`、`review`、`whole_book`，完整定义见 `references/task-contract.md`。
- 质量级别由 MCP 在 `discover` 时就写进任务，默认 `whole_book = {guided: true, source_first: true, observation_first: true, policy_version: 2, pages: [], page_checks: [], string_checks: []}`：

| 级别 | 配置 | 用途 |
|---|---|---|
| source-first | `guided: true, source_first: true` | 正式业务提取（默认）：逐页二读 + 逐串用原图独立读取的顺序（`ordered_module_refs`/`ordered_module_points`）|
| guided | `guided: true, source_first: false` | 整册复核，逐串沿用草稿成员（`module_ids`） |
| whole_book | `guided: false, source_first: false` | 旧任务与人工调试，使用页登记和 `census`/`access_checks`/`verified` |

- 级别只能在任务开始前选择（`result/work/` 下还没有 `profile.json`/`prepared`/`draft.json`/`coverage.json`），开始后只能加强；调高 `source_first` 仍需在首个草稿之前。`policy_version` 由服务端登记：没有该字段的旧任务按版本 1（legacy）继续，不会因为升级引擎而静默切到原图先行。
- 缺 `pages` 时 `finalize` 以 `whole_book_scope` 拦回；任务完全没有 `whole_book`（如自行构造的 CLI 任务）时以 `whole_book_required` 拦回。
- `advance` 会在有草稿后返回 `review_work`（`kind` 为 `pages` / `page_checks` / `string_checks` …），也可以在任意时刻用 `read_artifact(role="review_work")` 读取，不依赖预先加载技能文档。
- `result.json` 给出本次交付的质量级别：`quality_level` 为 `source_first` / `guided` / `whole_book` / `engine_only`，`gates_not_checked` 列出未实际判定的门禁。

## 产物

以下路径均相对任务输出目录（MCP 为 `runs/mcp/<task_id>/result/`）。

| 文件 | 内容 |
|---|---|
| `result.json` | 状态、诊断、`next_action`、源身份、`publication_id` 与产物索引 |
| `work/topology.json`、`work/review-queue.json` | 草稿拓扑与复核队列 |
| `publications/<id>/topology.json` | 四级关系、原图证据、候选与未决（正式交付） |
| `publications/<id>/report.json` | 六道门禁的 `coverage`、`validation` 诊断与 `audit` 复算状态（正式交付） |
| `work/engine/extraction_manifest.json` | 统一提取清单（审计输入） |
| `work/engine/pv_string_topology.json` 等 | 编译中间件与 SVG 预览 |
| `publications/<id>/provenance/` | 可复算快照（配置、发现、清单、覆盖等） |

## 复核与门禁

发布前执行六道门禁：`scope`、`holdout`、`independent_holdout`、`dc`、`electrical`、`source_count`。门禁状态记 `pass`/`fail`/`not_checked`；`scope`、`holdout`、`dc`、`source_count` 不通过会阻止正式发布，`electrical` 与 `independent_holdout` 允许按带未决交付，并在报告中保留失败状态。

- **范围**：每个 PDF 页或 CAD 布局都要有 `extract` / `reference` / `exclude` 决定及原图依据；
- **留样**：正式提取前冻结独立样串（只能注册一次），分别验收全部抽查与事前预期；
- **直流**：每个清单组件唯一归属且顺序确定；
- **电气**：逐串逆变器、MPPT 已证实且端子无冲突，或明确记为未决；
- **计数**：`expected_counts`、接入表与编译结果一致。

未决项（重复串号、表图冲突、MPPT 多解、单串缺逆变器证据、裁框外导线等）进入 `topology.json.unresolved` 与复核队列，发布状态为 `completed_with_unresolved`；单串缺逆变器不会阻止其他已核实关系的交付，也不会把该串的逆变器或 MPPT 写成事实。

## 测试与质量

```bash
python3 -m pytest -q        # 在仓库根运行（pytest 配置已指向 scripts/）
ruff check scripts          # 只检查语法与 pyflakes 级问题（E9 + F）
```

- `test_topology_mcp.py` 与 `test_whole_book_mcp.py` 需要 `mcp` 包。安装 `requirements-mcp.txt` 后运行完整测试。
- CI 在 Python 3.10 / 3.13 上安装完整依赖并运行全部测试，另设 ruff 检查。

## 已知限制

- `validation` 只做结构与证据校验，不验证极性、世界坐标或现场接线；MPPT 推断仅限原图约束能唯一确定的场景。
- 扫描 PDF 的组件与走线依赖校准框与字形映射，复杂图例需要人工复核。
- 位图输入为手工清单模式，不做自动图像识别。
- 任务锁、硬链接与目录锁依赖 POSIX；Windows 需改用跨平台锁实现。
- `references/io-schema.json` 覆盖公开的 task/result/topology/report/coverage；`preflight_report`、`review_queue` 等内部产物以文档为准。

## 文档索引

- 主流程：`SKILL.md`
- 任务字段：`references/task-contract.md`
- MCP 调用与取证：`references/mcp-workflow.md`
- 复核规则：`references/agent-review.md`
- 画法与校准：`references/vector-workflow.md`
- 手工清单：`references/manifest-format.md`
- JSON Schema：`references/io-schema.json`
