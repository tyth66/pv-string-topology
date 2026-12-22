# 任务与资源清理状态机

本验证资产约束 `pv_service.api`、`database`、`worker` 与 `storage` 之间的任务生命周期。
可执行检查见 [test_job_lifecycle_state_machine.py](../../tests/test_job_lifecycle_state_machine.py) 与 [test_job_lifecycle_hypothesis.py](../../tests/test_job_lifecycle_hypothesis.py)，
抽象模型与 [JobLifecycle.tla](JobLifecycle.tla) 对应，租约过期与旧 attempt 发布围栏另见 [AttemptFence.tla](AttemptFence.tla)；TLC 状态图见 [JobLifecycle.dot](JobLifecycle.dot) 与 [AttemptFence.dot](AttemptFence.dot)。运行证据 CLI 可复现具体故障：

```bash
.venv/bin/python -B -m pv_service.lab list
.venv/bin/python -B -m pv_service.lab reproduce backup-remove-denied --output evidence.json
.venv/bin/python -B -m pv_service.lab suite --output-dir evidence
.venv/bin/python -B -m pytest -q tests/test_job_lifecycle_state_machine.py tests/test_job_lifecycle_hypothesis.py
./verification/check-tla.sh
```

`check-tla.sh` 使用 TLA+ 1.7.1（`java` + `tla2tools.jar`）依次运行 TLC。`JobLifecycle.tla` 通过全部 4 条安全不变量与 `WF_vars(SweepClean)` 公平性下的 `TerminalCleanupEventually` 活性性质（21 个去重状态）；`AttemptFence.tla` 通过发布 attempt 为当前 attempt、已发布即终态和运行中必有 attempt 三条不变量（7 个去重状态）。Hypothesis 测试生成操作序列并绑定真实 `Repository`、`Worker` 清扫和可故障注入存储，CI 在 service 环境按 `uv.lock` 安装开发依赖后执行。

## 用户视角状态图

```mermaid
stateDiagram-v2
    [*] --> 新建
    新建 --> 排队: create + 输入登记/对象写入
    排队 --> 运行中: lease.acquire + claim(attempt)
    排队 --> 失败: 入队失败且 abort_enqueue 确认未领取
    排队 --> 失败: 领取重试耗尽 abort_unclaimed
    排队 --> 取消: 取消且未领取
    失败 --> 待清理: cleanup_pending=true
    取消 --> 待清理: cleanup_pending=true
    运行中 --> 完成: finish(completed / incomplete / failed)
    运行中 --> 取消: 已领取取消
    完成 --> 待清理: cleanup_pending=true
    运行中 --> 运行中: 入队回执丢失：abort 返回 false，输入保留
    待清理 --> 待清理: 清扫失败：保留输入/对象与标记，更新排序时间
    待清理 --> 已清理: 清扫成功：删除输入登记/对象，cleanup_pending=false
    已清理 --> [*]
```

## 不变量

1. `running` 任务始终保留输入登记和对象，且没有 `cleanup_pending`。
2. 输入登记删除前必须先持久化 `cleanup_pending` 标记；删除失败后标记和登记保留。
3. 对象存在时输入登记必须存在；登记删除只在对象删除成功后发生。
4. 任何终态任务在 `cleanup_pending=false` 时不得保留输入对象或登记。
5. 入队异常时只有 `abort_enqueue` 返回 true（确认未领取并转失败）才允许删除输入；Worker 已领取时必须保留输入。
6. 失败清扫候选更新排序时间并轮转，避免固定前一批永久阻塞后续任务。
7. 领取重试耗尽只终结 `status=queued` 且 `attempt IS NULL` 的任务，并进入持久清理队列。

`verification/check-tla.sh` 同时用 TLC `-dump dot,actionlabels` 重新生成状态图并由 `verification/check-tla-dot.py` 按节点标签与迁移标签归一化后与仓库中的 `.dot` 比较；模型或迁移变化而未更新状态图时脚本失败。
