---
name: pv-booklet
description: 全册范围、原图证据、试验与组串拓扑交付规则
---

只对待查单元调用 view_unit 和 classify_units。局部工作稿不代表全册完成。先独立核对待查范围，补齐分类后调用 extract 复算，未变区域复用测量。没有待查单元时，已有全册结果先查 review.focus，无结果才调用 extract。编号区先看指定 bbox，图例保留整页接线。整幅每批最多八页。证据不足再按 bounds 查询图元。同类用 groups=[{"unit_ids":["P1","P2"],"decision":共同分类}]，例外写入 units。核对 first_trial 差异和未测范围，按需 read_artifact(role="first_trial", page=1)。结合 reverse_check 复核。

用 read_artifact(role="station", string_id=string_uid) 查单串。核对组件集合 membership_reverse_status 和串号绑定 label_binding_status。冲突时对照原图串号和两条路径。仅顺序未知无需查图。优先核对跨串、漏件及未解释走线。结构化组件修订可按 region_id 和 module_uid 定位。

仅依本册原图、指定参考图和本次结果判断，禁用旧稿、其他站点数据和评测真值。已分类单元仅因差异或取证回查。核查混合图框、重复视图、续接和材料总量。图层、比例、字形和编号依据本册确定。图文冲突保留走线、原文、位置和差异。

尽量先于提取独立判断预期组串数，依据设计说明、设备表、图面路径和可见接线确定，不得用已提取数量反推预期。使用 `record_string_count(count, unit_id, source_ref, basis, difference_basis=None, independent_review_id=None)` 记录预期数量及来源：`source_ref` 必须是本册已看过的非叠加 `view_unit` 返回的完整原值。没有外部或先前预期时的首份自主预期可由主智能体直接记录。修订外部 `expected` 或先前记录值时，必须填写 `difference_basis`，并先用 `independent_review(unit_ids=[...])` 让独立复核者查看范围内每个单元的整幅非叠加原图，再把返回的 `independent_observation.observation_id` 作为 `independent_review_id` 提交，数量必须与复核者独立观察一致。修订后旧的工作选择失效，须重新调用 `extract` 或 `commit_candidate` 再申请交付。

按 `review.focus` 的 groups 调 `review_evidence`，跟随 next_page。相邻差异仅供对照。其余组查 `read_artifact(role="review_groups")`，未决可引 review_ref。extract 可否决自动修复。复用观测，修正后局部重算，交付前独立全量复算。无新证据时记录原因与范围，换尺度、参数或路径。只使用经独立样本回归和审核的通用方法，模型自述不能替代原图证据。

总图与分图均可提取。看 merge.view_matches 和 reverse_check.duplicate_views，复核未归并及冲突，geometry_only_codes 未读出分图编号。按 cross_page_review 核对原图与接入表，禁止猜号。仅对未读或冲突字形用 `read_artifact(role="glyphs", region_id=..., page=...)` 查看图集并取 `atlas_id` 与按序字形；提交时按图集次序给出字符，未知用 `?`：`extract(extraction_config={"glyph_chars":{"<region_id>":{"atlas_id":"<图集 atlas_id>","chars":"<按序字符，未知用?>"}}})`。

用 read_artifact(role="skill") 查参数和修订规则。独立复核只传结构化单元标识，不传主稿预判、候选或预期值。冲突区域可试验多组参数，合并后依次匹配接入、编译、校验、提交候选，或用 extract 修正。

原串号按已确认逆变器区分，同机重号须核查。按复核组核对归属、走线和设备接入。未标注端子保留未知，无复核项时无需逐串查图。逐字段区分 confirmed、inferred、unresolved。原图实看记录作为直接证据。推断填写 basis。已穷尽的歧义引用与问题相关的非叠加 checked_refs 和具体原因。计算错误、未查看或超时需要继续处理。通过 request_delivery 申请交付，处理校验器返回的问题。
