# 光伏电气拓扑提取

`pv-string-topology` 从 PDF、DXF 或 DWG 图纸中提取组件、组串、逆变器、MPPT 和直流端子关系。

[图纸拓扑与真实设备关联架构设计稿](ARCHITECTURE.md)

## 从源码运行

```bash
uv sync --frozen --extra service --no-install-project
.venv/bin/python -B -m uvicorn pv_service.api:app --host 0.0.0.0 --port 8000
```

配置字段见 [pv_service/settings.py](pv_service/settings.py) 与 [pv_agent/settings.py](pv_agent/settings.py)，HTTP 路由见 [pv_service/api.py](pv_service/api.py)。

## 开发校验

```bash
.venv/bin/python -B -m pytest -q
.venv/bin/ruff check pv_topology pv_agent pv_service tests
.venv/bin/python -m mypy
```
