# 中间产物缓存与裁剪验证

[ArtifactCache](../../pv_topology/workspace/artifacts.py) 按节点名、显式版本和依赖内容摘要记忆 JSON 结果，并由子节点构建帧记录直接引用。
随机依赖更新、缓存命中、引用闭包和 `prune` 保留行为由 [test_artifact_cache_properties.py](../../tests/test_artifact_cache_properties.py) 检查：
每次 `parent` 构建都重新从缓存取得 `leaf`，随后验证相同参数可直接命中、`selection()` 包含父节点引用、
`prune(selection)` 只保留该闭包且文件集合与选择完全一致。

## 依赖与裁剪图

```mermaid
flowchart LR
    deps["输入与版本"] --> key["cache_key = hash(name, version, dependencies_sha256)"]
    key --> hit{"缓存文件存在且摘要有效？"}
    hit -- 是 --> selected["记入 selection；递归收录 references"]
    hit -- 否 --> build["执行 build，记录子节点引用"]
    build --> entry["写入 JSON：result + references + dependency digests"]
    entry --> selected
    selected --> prune["prune(selection)：保留选中节点及其引用闭包"]
    prune --> keep["保留命中文件"]
    prune --> remove["删除旧版本与未引用节点"]
```

失败时可直接用测试的 seed 与 step 重现最小操作序列；随机源固定、不依赖外部服务。


`test_hypothesis_artifact_cache_sequence` 使用 Hypothesis 生成随机操作序列，验证同一属性并支持失败序列最小化；固定随机种子测试与 Hypothesis 测试共同覆盖依赖命中、引用闭包和裁剪。


`test_candidate_versions.py::test_hypothesis_freezing_any_selected_candidate_keeps_only_it` 用 Hypothesis 生成候选选择顺序，验证任意胜出候选冻结后只保留该候选、再次冻结幂等且 `selection_digest` 稳定。
