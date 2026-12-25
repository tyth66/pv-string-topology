# 光伏电气拓扑提取

`pv-string-topology` 从 PDF、DXF 或 DWG 图纸中提取组件、组串、逆变器、MPPT 和直流端子关系。

[图纸拓扑与真实设备关联契约](ARCHITECTURE.md)

## 从源码运行

```bash
uv sync --frozen --extra service --no-install-project
.venv/bin/python -B -m uvicorn pv_service.api:app --host 0.0.0.0 --port 8000
```

Worker 需配置 Pi、沙箱与 `PV_DEVICE_DIR`（设备 JSON 目录）。配置字段见 [pv_service/settings.py](pv_service/settings.py) 与 [pv_agent/settings.py](pv_agent/settings.py)，HTTP 路由见 [pv_service/api.py](pv_service/api.py)。

`POST /plants/{plant_id}/associations` 自动绑定电站。通过 `POST /jobs` 或 `POST /station-jobs` 上传时，后续要关联设备才需提供 `plant_id`。

## 开发校验

```bash
.venv/bin/python -B -m pytest -q
.venv/bin/ruff check pv_topology pv_agent pv_service tests
.venv/bin/python -m mypy
```

## 图纸回归

每个文件独立提取一册。使用新目录，无需模型和设备 JSON。

```bash
.venv/bin/python -m pv_agent.drawing_regression --output /tmp/pv-run drawing.pdf plan.dwg
```

`matrix.json` 记录输入摘要、任务 ID、未分类页和提取状态。`relation_blockers` 非空时，工作稿中的成员反查结果仍可统计，正式关系尚未编译。`confirmed_series_orders` 统计串内组件顺序，`confirmed_connection_orders` 统计逆变器接入顺序。正式验收和设备映射通过 [HTTP 接口](ARCHITECTURE.md) 单独验证。

## Pi 调查与整册验收

使用 Node.js 24、服务依赖和已启用网络隔离的 OpenSandbox。配置 `PV_VLM_BASE_URL`、`PV_VLM_MODEL`、`PV_VLM_API_KEY`（支持图片与工具调用的 OpenAI Chat Completions 接口），以及 `PV_SANDBOX_DOMAIN`、`PV_SANDBOX_KEY`、`PV_SANDBOX_IMAGE`。以下镜像支持 PDF 和 DXF。读取 DWG 另需在沙箱内安装 LibreDWG 的 `dwg2dxf`。

```bash
docker build -t pv-pi-lab:tools - <<'DOCKER'
FROM python:3.12-slim
RUN pip install --no-cache-dir PyMuPDF==2.2 ezdxf==1.4.5 Pillow==13.0.0 shapely==2.2.0 opencv-python-headless==5.1.0.95
DOCKER
export PV_SANDBOX_IMAGE=pv-pi-lab:tools
npm install --prefix .local/pi --no-audit --no-fund --ignore-scripts @earendil-works/pi-coding-agent@1.11.0
export PATH="$PWD/.local/pi/node_modules/.bin:$PATH"
.venv/bin/python -m pv_agent.pi_runtime drawing.pdf --output /tmp/pv-investigation \
  --prompt '调查第 13 页重复的组串标注，给出原图坐标和局部截图'
```

新目录可用 `--resume-from /tmp/pv-investigation` 恢复。该命令是单次实验；整站由 `pv-topology-runner` 或服务 Worker 运行主 Pi，提交[图纸事实](ENGINEERING_FACTS.md)或按需调用 [run_engine](ARCHITECTURE.md#pi-工作区与图元提交)。

只读 Pi 模拟 HTTP 回归见 `tests/test_model_failure.py`，无需沙箱。

整站 HTTP 回归使用真实 Pi、OpenSandbox 和模拟模型，覆盖跨册取证、引擎按需调用、双 Worker 并发、故障恢复和设备差异修订。

```bash
PV_TEST_PI_SANDBOX_DOMAIN="$PV_SANDBOX_DOMAIN" .venv/bin/python -m pytest -q tests/test_pi_http.py
```

本地比对已验收图纸与设备的 MPPT 接入数量，仅供调查。

```bash
python -m pv_topology compare_mppts '{"bundle":"bundle.json","devices":"devices.json","plant_id":"1"}'
```

## 整站冷启动评估

沿用 Pi 配置，需本地 MongoDB、Redis 和 MinIO 镜像。测试通过 HTTP 调用真实模型，验收后才注入设备数据。电站目录放施工图和至多一个设备 JSON，多张图按独立图册上传。

```bash
PV_COLD_STATION=/path/to/station PV_COLD_OUTPUT=/tmp/pv-cold-001 \
  .venv/bin/python -m pytest -q tests/test_station_cold_start.py::test_cold_start
```

新输出目录中的 `report.json` 记录图纸复核、设备覆盖、模型调用和评分。对照 `initial_findings.json` 与 `findings.json` 查看调查前后的差异，程序和截图见 `experiment/`。

用 `PV_COLD_TRUTH` 指定目录外的[独立标注](ARCHITECTURE.md#整站冷启动评估标注)。无标注时 `metrics=null`，只验证一致性。
