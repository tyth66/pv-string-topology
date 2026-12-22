# 提示词规则消融

[rule_ablation.py](../../pv_agent/rule_ablation.py) 为 `runtime.LEAD_PROMPT` 中的高成本规则提供可复现的基线/去规则对照实验，固定同一本册、预算和参考图，只移除目标规则句子。

当前候选：

| 规则 | 源码位置 | 被移除文本长度 | 主要指标 |
|---|---|---:|---|
| `count-reextract` | `pv_agent/runtime.py` 第 98 行 | 56 字符（3201 → 3145 字符） | 无效选择/交付次数、恢复调用、Token、交付成功率 |
| `bounded-output` | `pv_agent/runtime.py` 第 102 行 | 46 字符（3201 → 3155 字符） | 续行次数、截断率、总 Token、耗时、交付成功率 |

```bash
.venv/bin/python -B -m pv_agent.rule_ablation list
.venv/bin/python -B -m pv_agent.rule_ablation plan
.venv/bin/python -B -m pv_agent.rule_ablation run book.pdf --rule count-reextract --repeat 3 \
  --workspace runs/rule-ablation --output runs/rule-ablation/report.json
```

`run` 会依次执行 baseline 与每个去规则变体，复用 `pv_agent.cli.run_local`，记录每次的 `status`、`elapsed_seconds`、`vlm_calls`、`tool_calls`、`bundle_path` 和 `run_dir`，并在 `finally` 中恢复原提示词。固定无模型计划见 [rule-ablation-plan.json](rule-ablation-plan.json)，并由测试校验不漂移。真实模型首轮运行已于 2026-12-22 使用 `.env` 中本地网关配置（`PV_VLM_MODEL=opencode-go/deepseek-v4.1-flash`，基址来自本地 `.env`）完成，结果与逐事件统计见 [rule-ablation-real-2026-12-22.json](rule-ablation-real-2026-12-22.json)。

| 变体 | 状态 | 耗时(s) | VLM calls | Tool calls | 输入/输出 Token |
|---|---|---:|---:|---:|---:|
| baseline | incomplete | 97.538 | 24 | 26 | 473344 / 10753 |
| count-reextract | completed_with_unresolved | 33.394 | 10 | 11 | 162118 / 3407 |
| bounded-output | completed_with_unresolved | 49.615 | 14 | 25 | 231545 / 4847 |

首轮仅为单次重复、单个合成图册，且 baseline 以 `incomplete` 结束，因此不能据此宣布规则有负收益或删除任何规则；需要更多重复和代表性图册后，再结合无效调用、续行、Token 与交付成功率决定删除或调整。无模型变体/基线恢复/报告结构仍由 `tests/test_rule_ablation.py` 验证。


`test_rule_ablation.py` 还检查 `runtime.LEAD_PROMPT`、`SKILL.md`、`pv-booklet` 与 `experience.METHOD_LIBRARY` 中组串计数/独立复核关键要求同时存在，防止某一表面漂移。
