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
SKILL.md                    技能主流程（智能体入口）
references/                 任务契约、MCP 工作流、复核规则、画法、清单格式、JSON Schema
  task-contract.md
  mcp-workflow.md
  agent-review.md
  vector-workflow.md
  manifest-format.md
  io-schema.json
scripts/topology_mcp.py     MCP 服务（discover / advance / extract / finalize / read_artifact / view_evidence）
scripts/run_topology.py     任务编排与发布审计（CLI 入口）
scripts/extract_*.py        PDF / CAD 提取器
scripts/compile_topology.py 清单 → 拓扑 + 校验报告 + SVG 预览（纯函数）
scripts/review_*.py         范围、留样、覆盖与证据复核
scripts/render_*.py         原图叠加、电气总览与区域渲染
scripts/test_*.py           测试（164 项）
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
| `read_artifact(role, ...)` | 读文档或任务产物；`role="audit"` + `publication_id` 复算历史发布 |
| `view_evidence(request)` | 返回原图裁片、PDF 对象/几何、表格网格、CAD 视图、草稿叠加 |
| `view_evidence_batch(requests)` | 一次提交 1–4 个取证请求 |

典型流程：`discover` → `advance`（或 `extract`）→ 处理 `needs_input` / `needs_review` → `advance` / `finalize`，终态为 `completed` 或 `completed_with_unresolved`。

## 使用方式二：命令行

`run_topology.py` 与 MCP 共用同一引擎，适合本地批处理与回归：

```bash
cat > task.json <<'JSON'
{"schema_version": "2.0", "source": {"path": "pdfs/example.pdf"}, "output_dir": "result"}
JSON

python3 scripts/run_topology.py discover task.json
# 按 next_action.fields 补充 scope / holdouts / extraction 后：
python3 scripts/run_topology.py extract  task.json
python3 scripts/run_topology.py finalize task.json

# 复算历史发布（不改动当前结果）：
python3 scripts/run_topology.py audit task.json --publication <sha256>
```

- `source` 与 `output_dir` 相对 `task.json` 所在目录解析；输出目录必须为新目录或已绑定同一原件。
- 退出码：`0` 成功或待复核，`2` 需要补充输入，`1` 失败；结果同时写入 `<output_dir>/result.json`。
- 可选字段：`reference_sources`（独立接入表/系统图）、`extraction`、`holdouts`、`review`、`whole_book`，完整定义见 `references/task-contract.md`。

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

发布前执行六道门禁：`scope`、`holdout`、`independent_holdout`、`dc`、`electrical`、`source_count`。

- **范围**：每个 PDF 页或 CAD 布局都要有 `extract` / `reference` / `exclude` 决定及原图依据；
- **留样**：正式提取前冻结独立样串（只能注册一次），分别验收全部抽查与事前预期；
- **直流**：每个清单组件唯一归属且顺序确定；
- **电气**：逐串逆变器、MPPT 已证实且端子无冲突，或明确记为未决；
- **计数**：`expected_counts`、接入表与编译结果一致。

未决项（重复串号、表图冲突、MPPT 多解、裁框外导线等）进入 `topology.json.unresolved` 与复核队列，发布状态为 `completed_with_unresolved`。

## 测试与质量

```bash
python3 -m pytest -q        # 在仓库根运行（pytest 配置已指向 scripts/）
ruff check scripts          # 只检查语法与 pyflakes 级问题（E9 + F）
```

- 默认 147 项通过；`test_topology_mcp.py` 与 `test_whole_book_mcp.py` 需要 `mcp` 包，安装 `requirements-mcp.txt` 后共 164 项全部通过。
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

## 许可证

MIT，见 [LICENSE](LICENSE)。
