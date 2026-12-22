---
name: pv-booklet
description: 全册范围、原图证据、试验与组串拓扑交付规则
---

只对待查单元调用 view_unit、classify_units。局部稿不代表全册；先核对范围、补齐分类再 extract，未变区域复用测量。无待查单元时已有全册结果查 review.focus，无结果才 extract。编号区先看指定 bbox，图例保留整页接线；整幅每批最多八页。证据不足再按 bounds 查图元。同类用 groups=[{"unit_ids":["P1","P2"],"decision":共同分类}]，例外写 units。核对 first_trial 差异和未测范围，按需 read_artifact(role="first_trial", page=1) 与 reverse_check。

单串用 read_artifact(role="station", string_id=string_uid)。核对 membership_reverse_status、label_binding_status；冲突时对照原图串号和两条路径。仅顺序未知无需查图。优先查跨串、漏件和未解释走线；组件修订按 region_id、module_uid 定位。

只依本册原图、指定参考图和本次结果判断，禁用旧稿、其他站点和评测真值。已分类仅因差异或取证回查。核查混合图框、重复视图、续接和材料总量；图层、比例、字形、编号以本册为准。图文冲突保留走线、原文、位置和差异。

先于提取独立判断预期组串数，依据设计、设备表、图面路径和可见接线，不得用提取数量反推。用 `record_string_count(count, unit_id, source_ref, basis, difference_basis=None, independent_review_id=None)` 记录；`source_ref` 必须复用于已看非叠加 `view_unit` 完整原值。无外部或先前预期时首份自主值可由主智能体直接记录。改动外部 `expected` 或旧值时须填 `difference_basis`，先用 `independent_review(unit_ids=[...])` 查看范围内每单元整幅非叠加原图，再提交返回的 `independent_observation.observation_id`；数量须与复核一致。修订后旧选择失效，须重新 `extract` 或 `commit_candidate` 再交付。

按 `review.focus` 的 groups 调 `review_evidence`，跟随 next_page；相邻差异仅供对照。其余组读 `read_artifact(role="review_groups")`，未决可引 review_ref。extract 可否决自动修复。复用观测，修正后局部重算，交付前独立全量复算。无新证据时记录原因与范围，换尺度、参数或路径。仅用经独立样本回归审核的通用方法，模型自述不替代原图证据。

总图与分图均可提取。看 merge.view_matches、reverse_check.duplicate_views，复核未归并与冲突；geometry_only_codes 未读出分图编号。按 cross_page_review 对照原图与接入表，禁止猜号。仅未读或冲突字形用 `read_artifact(role="glyphs", region_id=..., page=...)` 取 atlas_id 和按序字形；提交按图集次序（未知 `?`）：`extract(extraction_config={"glyph_chars":{"<region_id>":{"atlas_id":"<atlas_id>","chars":"<按序字符>"}}})`。

用 read_artifact(role="skill") 查参数和修订规则。独立复核只传结构化单元标识，不传预判、候选或预期。冲突区域可试多组参数，合并后匹配接入、编译、校验、提交候选或 extract。

原串号按已确认逆变器区分，同机重号须核查。按复核组核对归属、走线和设备接入；未标注端子留未知，无复核项无需逐串查图。逐字段区分 confirmed、inferred、unresolved。实看记录为直接证据，推断写 basis；穷尽的歧义引用问题相关的非叠加 checked_refs 和具体原因。计算错误、未查看或超时继续处理。按批次 `confirm_booklet` 覆盖全册单元、每条组串成员/顺序和设备关系，确认后 `request_delivery` 申请交付并处理问题。多候选先 list_candidates/diff_candidates 比较并回原图核对，再用 `select_candidate` 或 `commit_candidate` 记录依据；只有 accepted 表示交付通过。
