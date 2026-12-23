# 光伏电气拓扑提取

`pv-string-topology` 从 PDF、DXF 或 DWG 图纸中提取组件、组串、逆变器、MPPT 和直流端子关系。

[图纸拓扑与真实设备关联契约](ARCHITECTURE.md)

## 从源码运行

```bash
uv sync --frozen --extra service --no-install-project
.venv/bin/python -B -m uvicorn pv_service.api:app --host 0.0.0.0 --port 8000
```

配置字段见 [pv_service/settings.py](pv_service/settings.py) 与 [pv_agent/settings.py](pv_agent/settings.py)，HTTP 路由见 [pv_service/api.py](pv_service/api.py)。

用 `POST /plants/{plant_id}/associations` 提交图纸时，服务同时记录图纸所属电站。单独调用 `POST /jobs` 或 `POST /station-jobs` 后还要做设备关联时，请在上传表单中提供 `plant_id`。未绑定电站的图纸仍可独立提取、验收和下载。

## 开发校验

```bash
.venv/bin/python -B -m pytest -q
.venv/bin/ruff check pv_topology pv_agent pv_service tests
.venv/bin/python -m mypy
```

## 图纸回归

在新目录内从原图独立提取，每个输入文件作为一册。命令不调用视觉模型或读取设备 JSON。

```bash
.venv/bin/python -m pv_agent.drawing_regression --output /tmp/pv-run drawing.pdf plan.dwg
```

`matrix.json` 记录输入摘要、任务 ID、未分类页和提取状态。`relation_blockers` 非空时，工作稿中的成员反查结果仍可统计，正式关系尚未编译。`confirmed_series_orders` 统计串内组件顺序，`confirmed_connection_orders` 统计逆变器接入顺序。正式验收和设备映射通过 [HTTP 接口](ARCHITECTURE.md) 单独验证。
