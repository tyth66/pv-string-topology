# 真实 Storage 后端故障闭环

真实 MinIO 镜像可通过 [verification/minio/Dockerfile](../../verification/minio/Dockerfile) 在 Docker 内从源码构建，不依赖宿主机 Go，也不依赖不可用的 `minio/minio` registry 镜像：

```bash
./verification/minio/build.sh
# 等价于 docker build --pull=false -f verification/minio/Dockerfile -t minio/minio:latest verification/minio
```

Dockerfile 使用本地已有的 `alpine:3.19` 作为 builder/runtime 基础镜像，在构建阶段从 `dl.google.com` 下载 Go 1.27.5、从 GitHub codeload 下载 MinIO `RELEASE.2025-10-15T17-29-55Z` 源码，校验 SHA-256 后在容器内编译，再生成运行时镜像。已实测构建成功：`minio/minio:latest`（镜像 ID `92b81bf9a1ef...`），`minio --version` 显示 `go1.27.5`。

离线或镜像源不可用场景仍保留 [test_real_storage_faults.py](../../tests/test_real_storage_faults.py) 与 [s3_stub.py](../../tests/s3_stub.py) 的替代路径：用本机 S3 兼容 HTTP 端点配合 Docker `mongo:8.0` 和 `redis:7-alpine`，驱动真实 `pv_service.storage.Storage`。

运行：

```bash
.venv/bin/python -B -m pytest -q tests/test_real_storage_faults.py
# 设置 PV_REAL_BACKEND_EVIDENCE=real-backend-evidence.json 可产出 JSON 证据
```

测试覆盖：真实 MinIO Python 客户端的 bucket/object HTTP 请求、真实 Mongo 的 `service_inputs` 登记与 `cleanup_pending` 标记、真实 Redis 的 compare-delete lease、对象删除失败后的持久化补偿标记，以及重试清扫后的对象/登记归零。

构建真实镜像后，本机已运行真实 MinIO 隔离套件：`tests/test_service_storage.py`、`tests/test_service_integration.py`、`tests/test_contract_v2.py` 共 15 passed。`test_service_integration.py` 的脚本模型已补齐 `confirm_booklet` 确认批次（先读取 topology artifact 的 relations UID 构造 decisions，再申请交付）。CI `integration` 任务现在先运行 `./verification/minio/build.sh` 构建真实镜像，并上传 `real-backend-evidence.json` 与 `service-lifecycle-evidence`。
