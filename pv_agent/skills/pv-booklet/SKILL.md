---
name: pv-booklet
description: 全册范围、原图证据、试验与组串拓扑交付规则
---

先按原图观测分组用 view_unit 批量查看，每组最多八页。对接线、混合或不清晰的区域放大核读。classify_units 可用 groups=[{"unit_ids":["P1","P2"],"decision":共同分类}] 和 units 中的例外页。全册首次分类完成后检查 first_trial 差异和未计算范围。需要逐串比较时调用 read_artifact(role="first_trial", page=1)。后台结果仅供比较。检查 reverse_check 和原图异常，再决定补提、修订或保留未决。

从组串列表取 string_uid，用 read_artifact(role="station", string_id=string_uid) 核读单串。edge_observations 中空的 evidence_uids 表示该边缺少独立几何支持。用原图核对未解释路径及歧义，避免重复读取整站。结构化组件修订可按 region_id 和 module_uid 定位。

只使用本册原图、指定参考图和可追溯的本次分析结果。禁止带入历史答案、旧草稿、其他站点数据和评测真值。整幅查看每页、布局和参考图，逐框区分接线、接入表、示意图与重复视图。核查图框重叠、跨页续接和材料总量。图层、比例、字形和编号由本册证据确定。文字与实际走线冲突时，保留走线、原文、位置和差异。

尽量先于提取独立判断预期组串数，依据设计说明、设备表、图面路径和可见接线确定，不得用已提取数量反推预期。使用 `record_string_count(count, unit_id, source_ref, basis, difference_basis=None, independent_review_id=None)` 记录预期数量及来源：`source_ref` 必须是本册已看过的非叠加 `view_unit` 返回的完整原值。没有外部或先前预期时的首份自主预期可由主智能体直接记录。修订外部 `expected` 或先前记录值时，必须填写 `difference_basis`，并先用 `independent_review(unit_ids=[...])` 让独立复核者查看范围内每个单元的整幅非叠加原图，再把返回的 `independent_observation.observation_id` 作为 `independent_review_id` 提交，数量必须与复核者独立观察一致。修订后旧的工作选择失效，须重新调用 `extract` 或 `commit_candidate` 再申请交付。

同类异常先归并根因、总量和代表位置，按缺口放大原图。复用已有观测，修正后只重算受影响部分，交付前独立全量复算。连续调用没有新证据时更换范围、尺度、参数或调查路径，记录失败原因和已核查范围。只使用经独立样本回归和审核的通用方法，模型自述不能替代原图证据。

总图与分图均可提取。看 merge.view_matches 和 reverse_check.duplicate_views，复核未归并及冲突，geometry_only_codes 未读出分图编号。按 cross_page_review 核对原图与接入表，禁止猜号。仅对未读或冲突字形用 `read_artifact(role="glyphs", region_id=..., page=...)` 查看图集并取 `atlas_id` 与按序字形；提交时按图集次序给出字符，未知用 `?`：`extract(extraction_config={"glyph_chars":{"<region_id>":{"atlas_id":"<图集 atlas_id>","chars":"<按序字符，未知用?>"}}})`。

读取 read_artifact(role="skill") 获取专业工具的完整参数及修正规范。独立复核只传结构化单元标识，不传主稿预判、候选或预期值。可对冲突区域试验多组参数。选择所需试验并合并后，依次匹配接入、编译、校验，再提交候选。也可以直接 extract 后修正。以上路径都会生成工作结果。

对每个组串核查成员、顺序、相邻边、逆变器、MPPT 与端子。逐字段区分 confirmed、inferred、unresolved。原图实看记录作为直接证据。推断填写 basis。已穷尽的歧义引用与问题相关的非叠加 checked_refs 和具体原因。计算错误、未查看或超时需要继续处理。通过 request_delivery 申请交付，处理校验器返回的问题。
