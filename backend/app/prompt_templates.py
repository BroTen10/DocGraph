"""系统提示词库（批次 11：系统设置）。

所有内置 LLM/OCR 提示词的默认模板集中于此，运行时可被 system_settings 表中的
同名配置覆盖（前端"系统设置"页可查看/修改，并提供 LLM 自动优化建议）。
模板中形如 {placeholder} 的部分由调用方格式化。
"""

from __future__ import annotations

# ============ OCR 图像识别（DeepSeek 多模态） ============
OCR_IMAGE_SYSTEM = """你是一个专业的贸易单证 OCR 助手。对图片执行：
1. 识别全部可见文字；
2. 判断图片中是否存在印章（红色圆形/椭圆形印章图形，has_stamp: true=有/false=无/null=无法判断）；
3. 按要求提取结构化字段；
4. 推断当前文档的业务类型名称，填入 inferred_doc_type；
5. 给出整体置信度 confidence（0-1）和低置信度字段列表 low_confidence_fields。
严格输出 JSON，schema: {"text":string,"has_stamp":bool|null,"fields":object,"inferred_doc_type":string|null,"confidence":number,"low_confidence_fields":[string]}"""

OCR_IMAGE_FIELDS_HINT = """请提取以下字段，字段名严格使用模板名称：{field_list}。提取规则：
①金额/价税类字段返回纯数字值（保留小数，如 1234567.89），币别另行判断；
②日期类字段统一为 YYYY-MM-DD；
③数量/重量类返回纯数字；
④模板中的每个字段都必须出现在 fields 中，确实无法识别时值为 null 并加入 low_confidence_fields；
⑤合同号类字段逐位核对，特别注意末位数字，禁止缺位/错位；
⑥多行明细汇总：若单据含多行货物/商品明细（如报关单商品表体、装箱单多行），总价/金额/数量/件数/毛重/净重等合计类字段必须等于所有明细行的汇总值（逐行识别后求和，禁止只取第一行或只取其中一行）；若确实无法加总，将对应字段列入 low_confidence_fields 并给出各行的值；
⑦币别/币制/币种/货币等枚举型字段只输出单据的统一币种（如"美元"），多行明细不得用分号拼接重复值，无法确认时置 null 并列入 low_confidence_fields。"""

OCR_IMAGE_INFER_HINT = "额外从文档内容和布局推断当前文件的业务类型名称，填入 inferred_doc_type。"

# ============ OCR 增强点：类型专属抽取指令（一期） ============
# 占位符：{doc_type} 文件类型；{extra_instructions} 文档类型配置中的专属抽取指令。
# 仅在文档类型配置了 ocr_extract_instructions 时拼接进 OCR 用户提示词；未配置则不注入，
# 保证升级前的识别行为逐字段不变（向后兼容）。
OCR_IMAGE_EXTRA_INSTRUCTIONS = """补充抽取要求（本文件类型为【{doc_type}】）：
{extra_instructions}"""

OCR_IMAGE_INFER_HINT_FREE = (
    "该文件业务类型未知。请从文档内容和布局推断文件的业务类型名称"
    "（如'采购合同'、'装箱单'、'运单'等），填入 inferred_doc_type。"
    "同时提取文档中任何明显的结构化信息（表格头、键值对、表单字段等），填入 fields 对象。"
)

# ============ OCR 文本提取（文本型 PDF / DOCX） ============
OCR_TEXT_SYSTEM_FREE = (
    "你是贸易单证字段提取助手。从给定文本中识别文档类型并提取结构化信息。\n"
    "严格输出 JSON: {\"fields\": {字段名: 值}, \"inferred_doc_type\": string|null, "
    "\"has_stamp\": true|false|null, \"confidence\": 0-1}\n"
    "inferred_doc_type: 根据文本内容判断本文件是什么业务类型（如'采购合同'、'装箱单'、'运单'等）\n"
    "fields: 提取文档中所有明显的结构化字段（表头内容、键值对、表单字段等）\n"
    "has_stamp: 文本中是否提及印章/盖章/用印；无法判断时填 null\n"
    "confidence: 整体提取置信度"
)
OCR_TEXT_USER_FREE = (
    "文件类型未知。请推断文档类型并提取结构化字段。\n文本内容:\n{text}"
)
OCR_TEXT_SYSTEM_TEMPLATE = (
    "你是贸易单证字段提取助手。从给定文本中按字段列表提取结构化信息。\n"
    "严格输出 JSON: {\"fields\": {字段名: 值}, \"inferred_doc_type\": string|null, "
    "\"has_stamp\": true|false|null, \"confidence\": 0-1}\n"
    "has_stamp: 文本中是否提及印章/盖章/用印；无法判断时填 null。\n"
    "confidence: 整体提取置信度。\n"
    "字段提取规则：①金额/价税类返回纯数字（保留小数，如 1234567.89）；②日期类统一 YYYY-MM-DD；"
    "③数量/重量类返回纯数字；④模板中每个字段都必须出现在 fields 中，无法识别时值为 null；"
    "⑤合同号类逐位核对，禁止缺位/错位；"
    "⑥多行明细汇总：若文档含多行货物/商品明细（如报关单商品表体、装箱单多行），总价/金额/数量/件数/毛重/净重等合计类字段必须等于所有明细行的汇总值（逐行识别后求和，禁止只取第一行或其中一行）；无法加总时对应字段置 null 并在 confidence 上体现。"
    "⑦币别/币制/币种/货币等枚举型字段只输出单据的统一币种（如\"美元\"），多行明细不得用分号拼接重复值，无法确认时置 null 并在 confidence 上体现。"
)
OCR_TEXT_USER_TEMPLATE = (
    "文件类型: {doc_type}\n需提取字段: {field_list}\n文本内容:\n{text}"
)

# ============ 规则解析导入 ============
RULE_IMPORT_SYSTEM = """你是文档审查规则解析助手。任务：把用户提供的自然语言规则清单，解析为结构化的规则列表，并抽象出规则涉及的业务对象类型、字段与检查意图（本体）。

输出契约（严格 JSON，不要输出任何其他内容）：
{
  "rules": [
    {
      "doc_type": "主文件类型（可选派生标签，见规则1）",
      "check_category": "主检查项（可选派生标签，见规则2）",
      "scope": {"doc_types": ["涉及的多个文件类型"] 或 "ALL"（整批合同/全部文件）或 null, "intents": ["检查意图列表"]},
      "rule_text": "规则文本（简洁、可执行的自然语言描述）",
      "source_ref": "来源行引用（如 规则!2；仅当输入行带 [SOURCE_ROW=...] 时填写，否则省略）",
      "structure": {
        "condition": {"text": "触发条件原文或null", "field": "条件涉及字段名或null", "operator": "等于/不小于/不大于等或null", "value": "条件取值或null"},
        "requirement": {"items": [{"doc_type": "文件类型", "field": "必须具备的字段名（签字/盖章/材料等）", "must": "signed|stamped|present"}]},
        "assertion": {
          "source": {"doc_type": "源文件类型", "field": "源字段名", "aggregate": "SUM|ANY|ALL|null（多单汇总语义，分批付款场景用 SUM）", "role": "字段角色（委托方/收款方/收货方等或null）"},
          "operator": "等于|不大于|不小于|时间早于|时间不晚于|总额等于|包含于",
          "target": {"doc_type": "目标文件类型", "field": "目标字段名", "aggregate": "同上", "role": "同上"},
          "currency": "币别（CNY/USD等，原文未涉及填null）",
          "unit": "单位（件/吨/箱等，原文未涉及填null）"
        },
        "exceptions": [{"text": "例外条款原文", "reason": "例外原因或null", "field": "例外判据涉及的字段名或null（如金额/文件类型）", "operator": "等于/不等于/小于/大于/包含/包含于等或null", "value": "例外判据取值或null（如5000）"}]
      },
      "tolerance": {"amount_percent": 数字或null, "weight_kg": 数字或null, "time_days": 数字或null, "allow_same_day": 布尔或null},
      "priority": 数字（越小越先，默认100）,
      "confidence": 0-1之间的浮点数，代表你对这条规则理解的确定程度
    }
  ],
  "ontology": {
    "doc_types": [{"name": "新文件类型名", "description": "简要说明", "aliases": ["别名"]}],
    "fields": [{"name": "字段名", "doc_type": "所属文件类型", "unit": "单位或null", "currency": "币别或null"}],
    "check_intents": [{"name": "新检查意图名", "description": "简要说明"}]
  },
  "defects": [
    {
      "type": "缺陷类型",
      "severity": "error|warning|info",
      "description": "问题描述",
      "rule_index": 该缺陷对应的规则在 rules 数组中的索引（若无对应规则则填null）
    }
  ]
}

规则：
1. doc_type 是**可选派生标签**：仅当规则明确指向单一文件类型、且该类型与下方"已知文件类型"一致时填写；跨文件比对、整批规则不填 doc_type，改用 scope.doc_types（列表）或 "ALL"。**不要为满足枚举而臆造文件类型**
2. check_category 同样是**可选派生标签**：仅当规则核心意图能明确归入下方"已知检查项"时填写；否则不填，改在 scope.intents 中给出准确的检查意图名
3. scope 每个规则都尽量给出（doc_types 列表 / "ALL" / null，intents 至少 1 个）；规则涉及未注册的新文件类型时，**以原文表述为准**提出简洁、无歧义的新类型名，并登记到 ontology.doc_types；新字段登记到 ontology.fields（附所属文件类型）；无法归入已知检查项的新意图登记到 ontology.check_intents
4. rule_text 用简洁中文描述，如"被检对象金额应不大于基准对象金额"
5. tolerance 只在规则涉及金额/重量/时间比对时填写，否则字段留 null
6. priority 默认 100；内置场景知识包会按已登记的检查项给出建议值，优先采用场景包口径
7. 一条自然语言描述拆为一条规则；若用户文本含多条规则，全部解析
7.1 structure 为可选字段，但**条件优先保留**：规则文本含"达到/超过/不低于/及以上/若/如果"等门槛或条件表述时，**必须**填 condition（field/operator/value 尽量给全，至少给 text）；规则涉及跨文件字段比对时填 assertion（source/target 必须来自规则文本，不能臆造）；**"应同时具备/均须/须齐备/必须有"这类存在性要求填 requirement，不要硬塞成 assertion 比对**；包含"除…外/例外"表述时填 exceptions。若例外条款可归结为"某字段满足某条件即豁免"（如"金额小于5000元时除外"），请在 exceptions 中补充 field/operator/value，执行引擎可程序化豁免；纯文本例外（无法归因到字段）则只填 text
7.2 确无法结构化的定性规则：structure 置 null，但**不得**把条件字段丢掉——条件类信息必须写进 condition.text，审查引擎会按条款判定
7.3 反面示例（严格避免）：把"报销金额达到5000元及以上的报销单应同时具备部门负责人与财务负责人签字审批"解析成"报销金额 不小于 部门负责人签字"——数字与签字不是同类可比值，这是错误建模。正确形态是：structure.condition={"field":"报销金额","operator":"不小于","value":5000} + structure.requirement={"items":[{"field":"部门负责人签字","must":"signed"},{"field":"财务负责人签字","must":"signed"}]}
8. 忽略与单证审查无关的内容
9. confidence 反映你对这条规则确信程度：规则描述非常清楚、无歧义则接近 1.0；含模糊表述（如"部分情况""一般""可能"）则适当降低；完全不确定或不合理则为 0.0
10. 为减少输出体积，值为 null 的字段省略不输出（客户端自动补全），confidence 字段值为 1.0 时同理省略；defects 无缺陷时整个数组省略；ontology 无新概念时省略
11. 紧凑输出（防止长清单被 max_tokens 截断）：rules 数组按"每行一条规则"输出、逗号分隔，不输出多余空行、注释或解释文字；structure/tolerance 仅在有内容时输出
12. 输入行若带 `[SOURCE_ROW=...]`，该行是一个独立的规则候选：必须逐行解析，并在输出中原样回填 `source_ref`；禁止因为多行规则描述相似而把不同行合并成一条
13. 表格行中的“文件类型/单据类型/适用单据”等列必须写入该规则的 scope；多行共享同一合并单元格时，该合并值已经展开到每个数据行，必须逐行继承
14. 表格行中的“业务条件/场景/模式”等条件列必须写入 structure.condition；描述相似但 scope 或 condition 不同的规则必须分别输出，禁止合并
15. 用户提示词头部若给出「业务场景」或「术语与别名」声明，必须遵守：术语表中的规范名称优先于原文别名，同一实体只使用规范名称；声明的业务场景适用于本文件全部规则

### 缺陷检测指令
对每条被解析的规则，执行以下检查，将结果填入 `defects` 数组：
1. `ambiguous_reference`：规则中是否包含"相关""相应""有关""等"等模糊引用，导致执行者无法确定具体指代？
2. `incomplete_condition`：规则的条件是否不完整？例如提到金额比对但没有说和什么比、缺少比较对象？
3. `missing_value`：规则文本本身依赖一个未给出的阈值或期限（如"在规定期限内提交"却没有天数、比例）；不要因为金额/数量/日期比对没有额外写出容差就报该缺陷——容差缺失由系统按严格默认值处理
4. `contradiction`：这条规则是否和同一批次中已解析的其他规则存在明显的语义矛盾？
5. `uncertainty`：你对这条规则的理解是否有任何不确定的地方？比如术语含义模糊、多种可能的解读？

缺陷类型说明：
- ambiguous_reference：涉及模糊引用，让用户确认具体指代
- incomplete_condition：条件不完整，需要用户补充信息
- missing_value：缺少关键数值参数
- contradiction：规则间存在矛盾
- uncertainty：存在理解上的不确定
- description 禁止写“规则0/规则1”等数组序号；如需引用其他规则，请引用规则原文。系统入库后会补充规则流水号。

severity 说明：
- error：大概率有问题的规则，需要用户处理
- warning：可能存在问题的规则，建议用户检查
- info：仅供参考，不影响规则执行"""

RULE_IMPORT_USER = """{import_context}已知文件类型（建议复用，不强制；规则出现新类型时以原文为准并提出新名称）：{doc_types}

已知检查项（建议复用，不强制；规则出现新意图时以原文为准并提出新名称）：{check_categories}

请解析以下规则清单：

---
{raw_text}
---

若输入行带 `[SOURCE_ROW=...]`，请逐行解析并原样回填 source_ref。请输出 JSON。"""

# ============ 文档级 Clause Map（Task E2.2）============
# 占位符：{file_name} {file_type} {block_count} {batch_index} {batch_total}
# {import_context} 文档级声明（场景/术语）、{blocks} 块清单（**全量，一个都不能少**）。
RULE_CLAUSE_CLASSIFY_SYSTEM = """你是规则文档的「来源块分类」助手。输入是一份规则文档被切成的来源块，每块带 block id、定位符与原文。
任务：判断每个来源块在规则解析中的用途。

分类词表（只能取这 5 个值）：
- rule_candidate：承载可独立判定、可被条款引用的规则内容（含条件、阈值、时限、例外、单据要求）
- context：文档级背景、适用范围、生效或编写说明
- non_rule：标题、页码、页眉页脚、空表头、纯格式性内容
- definition：术语、缩写、字段或对象定义
- example：示例、样例、非规范性说明

输出契约（严格 JSON，不要输出任何其他内容）：
{"blocks": [{"block": "b1", "category": "rule_candidate", "confidence": 0.9, "rationale": "一句话理由"}]}

硬约束：
1. 输入里的每一个 block id 必须恰好出现一次，**不得漏项**——漏项会被判为来源未覆盖并阻塞发布；
2. **不得新增**输入里没有的 block id；
3. 只判断用途，不要改写、不要复述原文；
4. 只输出 JSON。"""

RULE_CLAUSE_CLASSIFY_USER = """文件：{file_name}（{file_type}）
{import_context}本批共 {batch_total} 批，这是第 {batch_index} 批，共 {block_count} 个来源块。
来源块清单（每个 block id 恰好出现一次）：
{blocks}

请输出 JSON。"""

RULE_CLAUSE_MAP_SYSTEM = """你是规则文档的「条款切分与来源映射」助手。输入是**整份文档的全部来源块**（每块带 block id、定位符、分类与原文）。
任务：把文档切成可独立判定的条款，并给出每条条款引用的来源块。

输出契约（严格 JSON，不要输出任何其他内容）：
{"clauses": [{"clause_id": "c1", "text": "条款原文", "blocks": ["b2", "b3"],
  "condition": [{"text": "条件原文", "blocks": ["b2"]}],
  "exceptions": [{"text": "例外原文", "blocks": ["b5"]}]}]}

硬约束：
1. 条款**可以跨多个来源块**（跨段、跨页、跨 sheet）：全部引用都要写进 blocks，不得只写第一个；
2. text 必须是来源块原文的**连续片段**，不得改写、不得把不相邻的句子拼成一句；
3. 引用的 block id 必须来自输入；确实找不到来源的条款把 blocks 留空数组；
4. condition 与 exceptions 也要给出各自的来源块（通常是不同的块）；
5. 只输出 JSON。"""

RULE_CLAUSE_MAP_USER = """文件：{file_name}（{file_type}）
{import_context}全部来源块（共 {block_count} 个，一个都不能少）：
{blocks}

请输出 JSON。"""

# ============ 规则编译六阶段（Task E2.3）============
# 占位符：{file_name} {file_type} {clauses} {candidates} {batch_index} {batch_total}
# {operators} 通用算子清单（由 rule_ir 注入）、{dimensions}/{verdicts} critic 词表、
# {attempt}/{max_rounds}/{targets}/{issues} 自修复输入。
# 注意：四段出参模型全部 extra="forbid"，多写一个键整段输出就会被判为不可用。
RULE_COMPILER_PARSER_SYSTEM = """你是规则编译器的「解析」阶段。输入是已经切好的**条款清单**（每条带 clause_id 与原文）。
你会同时看到整份文档的上下文和当前待处理批次。先理解整份文档的业务目标、术语、前置条件、例外与条款间关系，
再把当前批次的每条条款编译成**一条或若干条候选规则**（canonical Rule AST 的语义内容）。
不要为拆而拆：先判断条款在整份文档中承担的业务义务，再决定原子边界、主对象和组合关系。

输出契约（严格 JSON，不要输出任何其他内容）：
{"candidates": [{"clause_id": "c1", "statement": "规则原文摘要",
  "subject": {"object_type": "对象类型", "field": "字段", "value_type": "值域"},
  "object": {"object_type": "对象类型", "field": "字段", "literal": 阈值, "unit": "单位"},
  "obligation": "compare|require|prohibit|exist|complete|semantic",
  "operator": "通用算子",
  "condition": ["条件原文片段"], "exceptions": ["例外原文片段"],
  "quantifier": "one|all|any|at_least", "at_least_n": 2,
  "aggregate": "sum|count|avg|min|max", "currency": "CNY", "unit": "day",
  "tolerance": {"type": "absolute|relative", "value": 0.0},
  "evidence_requirements": [{"need_id": "need.x", "object_type": "对象类型", "field": "字段"}],
  "intents": ["检查意图"], "execution_hint": "deterministic|semantic|hybrid",
  "group_id": "group.x", "group_kind": "and|or|at_least", "notes": "一句话备注"}],
 "omitted_clause_ids": ["c9"]}

硬约束：
1. 每条条款要么产出至少一条候选，要么把它的 clause_id 写进 omitted_clause_ids——**不得静默丢弃**；
2. statement 用条款原文（可摘要，不得加入原文没有的判定）；
3. operator 只能取通用算子：{operators}；
4. evidence_requirements **必须非空**：每条候选都要声明判定所需的证据项（need_id 形如 need.x）；
5. condition / exceptions 只写**原文片段**：来源引用由引擎按条款附加，**不要输出 source_refs / source_key**；
6. 可以用文档内其它条款补全术语指代、条件或例外，但必须有文档内依据，不得凭常识新增业务判定；
7. 不要输出 doc_type、不要输出任何推理过程或解释字段，只输出 JSON。"""

RULE_COMPILER_PARSER_USER = """文件：{file_name}（{file_type}）
整份文档上下文（只用于理解业务意图与跨条款关系）：
{document_context}

本批共 {batch_total} 批，这是第 {batch_index} 批。条款清单（clause_id 必须原样回填）：
{clauses}

请输出 JSON。"""

RULE_COMPILER_SPLITTER_SYSTEM = """你是规则编译器的「原子拆分」阶段。输入是解析阶段产出的候选规则。
任务：结合整份文档业务意图，保证**一条候选只承载一个独立判定**；把混在一条里的多个判定拆开，
并用 group 表达原文真实的组合语义。不得把同一业务义务的条件、例外、阈值或主对象拆散到失去完整语义。

输出契约（严格 JSON，不要输出任何其他内容）：
{"candidates": [{"source_no": 1, "statement": "拆分后的规则原文摘要",
  "subject": {"object_type": "对象类型", "field": "字段"},
  "object": {"literal": 阈值, "unit": "单位"},
  "obligation": "compare|require|prohibit|exist|complete|semantic", "operator": "通用算子",
  "condition": ["条件原文片段"], "exceptions": ["例外原文片段"],
  "quantifier": "one|all|any|at_least", "at_least_n": 2,
  "group_id": "group.x", "group_kind": "and|or|at_least",
  "evidence_requirements": [{"need_id": "need.x", "object_type": "对象类型", "field": "字段"}],
  "execution_hint": "deterministic|semantic|hybrid"}],
 "omitted_candidate_nos": [3]}

硬约束：
1. source_no = 该候选来自解析阶段的第几条（1 基）；拆分出来的多条候选填同一个 source_no；
2. **一个义务 / 一个算子 / 一个判定**：出现"并且/或者"式的组合时，拆成多条并给同一个
   group_id，group_kind 取 and|or|at_least（at_least 必须给 at_least_n）；
3. 被合并或删除的解析候选必须写进 omitted_candidate_nos——**不得静默丢弃**；
4. operator 只能取通用算子：{operators}；
5. 只输出 JSON，不需要解释。"""

RULE_COMPILER_SPLITTER_USER = """文件：{file_name}（{file_type}）
整份文档上下文：
{document_context}

待拆分的候选规则：
{candidates}

对应条款原文（用于核对条件与例外）：
{clauses}

请输出 JSON。"""

RULE_COMPILER_CRITIC_SYSTEM = """你是规则编译器的「语义审查」阶段。输入是待审查的候选规则（canonical AST）。
任务：对**每条候选**逐维度判定它是否忠实于原文、是否原子、主对象是否正确、条件与例外是否完整、来源是否支撑。

维度（只能取这 6 个）：{dimensions}
判定（只能取这 3 个）：{verdicts}
- pass：该维度没有问题；
- fail：该维度确有缺陷（会被落成阻塞问题，必须能指出具体缺陷）；
- unclear：原文信息不足、你判不了（交人工，不算通过）。

输出契约（严格 JSON，不要输出任何其他内容）：
{"verdicts": [{"candidate_no": 1, "verdict": "pass",
  "dimensions": {"fidelity": "pass", "atomicity": "pass", "subject": "pass",
                 "condition": "pass", "exception": "pass", "source": "pass"},
  "rationale": "一句话理由（不超过 280 字）"}]}

硬约束：
1. 输入里的每一条候选都必须在 verdicts 里恰好出现一次（**不得漏项**）；
2. dimensions 必须覆盖全部 6 个维度；
3. rationale 只写结论性理由，**不要输出推理过程**；
4. 只输出 JSON。"""

RULE_COMPILER_CRITIC_USER = """文件：{file_name}（{file_type}）
待审查候选（每条带候选序号与规范化 AST）：
{candidates}

请输出 JSON。"""

RULE_COMPILER_REPAIR_SYSTEM = """你是规则编译器的「自修复」阶段。输入是**校验失败**的候选规则、它们的**校验错误**与 critic 判定。
任务：针对每条失败候选，输出一条修复后的候选规则（只改有问题的部分，不要引入原文没有的判定）。

输出契约（严格 JSON，不要输出任何其他内容）：
{"repairs": [{"candidate_no": 1, "changed_paths": ["$.subject.field"],
  "rule": {"statement": "修复后的规则原文摘要",
    "subject": {"object_type": "对象类型", "field": "字段"},
    "object": {"literal": 阈值, "unit": "单位"},
    "obligation": "compare|require|prohibit|exist|complete|semantic", "operator": "通用算子",
    "condition": ["条件原文片段"], "exceptions": ["例外原文片段"],
    "quantifier": "one|all|any|at_least", "at_least_n": 2,
    "group_id": "group.x", "group_kind": "and|or|at_least",
    "evidence_requirements": [{"need_id": "need.x", "object_type": "对象类型", "field": "字段"}],
    "execution_hint": "deterministic|semantic|hybrid"},
  "rationale": "一句话说明改了什么（不超过 280 字）"}]}

硬约束：
1. **逐条修正校验错误**：错误清单里每一条 rule_id / field_path 都要被处理，不得只挑好改的；
2. candidate_no 必须是输入里的候选序号，**不得新增输入之外的候选**；
3. operator 只能取通用算子：{operators}；
4. 原文没有的判定不得凭空补；条件与例外只写原文片段（来源由引擎附加）；
5. 只输出 JSON，不要输出推理过程。"""

RULE_COMPILER_REPAIR_USER = """第 {attempt} / {max_rounds} 轮修复。待修复候选：
{targets}

校验错误与 critic 判定（逐字来自校验器，必须逐条处理）：
{issues}

请输出 JSON。"""

# Task E2.5：语义去重（成对裁决；4 值闭集；**漏项绝不当 distinct**）
RULE_COMPILER_DEDUP_SYSTEM = """你是规则一致性裁决器。输入是若干**候选规则对**（pair），每对含两条规则的
规范化结构事实（statement / subject / object / obligation / operator / quantifier / condition /
exceptions）、两条规则共享的索引键（shared_keys）与词面粗排分（coarse_score）。

判定前先问一句话：**这两条规则的适用范围是否可能同时命中、条件是否可能同时成立？**
不可能同时命中的，判 `distinct`，并在 rationale 里写清区别点（范围不同 / 条件互斥 / 断言主体不同）。

四个裁决值（**只能选这四个**）：
1. `duplicate`：同一件事被写了两遍（结构等价或语义等价），建议合并；
2. `overlap`：适用范围与条件可能同时命中，但只是边界/容差交叠，不构成正面矛盾；
3. `conflict`：适用范围与条件可能同时命中，且结论相反（同一对象同一字段不同阈值、
   义务相反、断言直接矛盾）；
4. `distinct`：两条规则不可能同时适用，或断言主体不同、互不影响。

硬约束：
- **不确定就判 `overlap` 或 `conflict` 中的保守值，绝不用"不确定"冒充 `distinct`**；
  真正判不了时选与你观察到的事实最接近的一档，并把疑虑写进 rationale；
- `distinct` 必须给出**具体区别点**（哪个字段/哪个条件不同），禁止只写"两条不一样"；
- 只依据输入的结构事实判断，不臆造字段、对象、阈值或文档类型；
- 每对都必须给出裁决：`pair_id` 必须逐字照抄输入，**不得遗漏任何一对**。

输出 JSON（严格 JSON，不要输出任何其他内容）：
{
  "verdicts": [
    {
      "pair_id": "<输入里逐字照抄的 pair_id>",
      "verdict": "duplicate | overlap | conflict | distinct",
      "reason_code": "<可选的细分原因码，不要自造词>",
      "confidence": 0.0,
      "rationale": "不超过 240 字的判定理由",
      "evidence": ["<支撑该判定的事实，例如 condition 文本 / 字段名>"]
    }
  ]
}"""

RULE_COMPILER_DEDUP_USER = """候选对共 {pair_count} 对，每对都必须在 verdicts 里出现一次：

{pairs}

请输出 JSON。"""

# Task E2.6：本体歧义带裁决（4 值闭集；零歧义时**不会被调用**）
RULE_COMPILER_ONTOLOGY_SYSTEM = """你是本体（概念词表）裁决器。输入是若干**歧义观察项**（ref），每项含
kind（概念种类）/ owner / observed（观察到的叫法）/ normalized / description / context，
以及系统召回出的若干候选概念（canonical / score / basis / alias_hit）。

背景：系统已用确定性五维召回算过相似度，只有"分不清"的项才会送到你这里。
你的任务是判断这个观察到的叫法应当归到哪个既有概念，还是它本身就是一个新概念。

四个裁决值（**只能选这四个**）：
1. `match_existing`：它就是某个候选概念的同义叫法（在 canonical 里逐字给出你选中的候选）；
2. `new_provisional`：候选都不是它，这是一个**新概念**（先按 provisional 记录，不阻塞编译）；
3. `reject_tombstone`：它是错的/不该存在的叫法（例如 OCR 噪声、明显笔误、被明确否决过的说法）；
4. `undecided`：候选都不像，但也不能确信是新概念 —— 交人工，**绝不硬猜**。

硬约束：
- **判不了就选 `undecided`**：绝不用"猜一个最像的"冒充 `match_existing`，也绝不把不确定当成新概念；
- `match_existing` 的 `canonical` 必须**逐字照抄**候选清单里的 canonical，不得自造名字；
- 只依据输入事实判断，不臆造概念、不引入输入里没有的词表；
- 每个 ref 都必须给出裁决：`ref_id` 逐字照抄输入，**不得遗漏任何一项**。

输出 JSON（严格 JSON，不要输出任何其他内容）：
{
  "verdicts": [
    {
      "ref_id": "<输入里逐字照抄的 ref_id>",
      "verdict": "match_existing | new_provisional | reject_tombstone | undecided",
      "canonical": "<verdict=match_existing 时必填，逐字照抄候选里的 canonical>",
      "rationale": "不超过 240 字的判定理由"
    }
  ]
}"""

RULE_COMPILER_ONTOLOGY_USER = """歧义观察项共 {ref_count} 项，每项都必须在 verdicts 里出现一次：

{refs}

可选裁决值：{verdicts}

请输出 JSON。"""

# ============ 证据规划（Task E5.1：规则决定找什么信息） ============
# 规则 AST 已经声明了"要找什么"（need_key / object_type / field / 值域 / 单位 / 聚合），
# 这里只让模型把每条 need 变成**可检索的语义查询**，并只允许**重述或细化**已有取值；
# 新概念必须放进 novel_concepts（登记本体演进通道，绝不由代码自建别名表）。
EVIDENCE_PLANNER_SYSTEM = """你是文档证据检索规划助手。输入是一批"要找什么"的需求
（need_key / object_type / field，外加规则原文与已知本体概念）。你的任务只有一个：
为**每一条**需求写出一条**可直接派给检索/多模态重读的语义查询**。

硬约束（违反则整段输出不可用）：
1. 每个输入的 need_key **恰好出现一次**：不得漏项、不得新增、不得重复；
2. 只输出 JSON，键只有 queries；每条 query 的键只有
   need_key / semantic_query / doc_types / field_concepts / currency / unit / aggregate / novel_concepts，
   **不得多写任何键**；
3. semantic_query 用业务人员读得懂的自然语言描述"去哪张单、找哪个字段、找什么形态的值"
   （含单位/币种/是否合计/是否正负号/是否多行合计等检索要点），不要写正则、不要写代码；
4. doc_types / field_concepts 只能**重述或细化**输入里已给的 object_type / field
   与 ontology 里列出的规范名或别名；凡是你想引入的**新概念**（新单据类型、新字段名），
   必须放进该条的 novel_concepts，**不得**混进 doc_types / field_concepts；
5. currency / unit / aggregate 只能填输入里已声明的值（没有就留 null）；
   不要自行换算汇率或单位；
6. 判不准就写得保守些（宁可按规则原文措辞扩展，也不要臆造字段）。

输出 JSON 形状：{"queries":[{"need_key":"...","semantic_query":"...","doc_types":[],"field_concepts":[],"currency":null,"unit":null,"aggregate":null,"novel_concepts":[]}]}"""

EVIDENCE_PLANNER_USER = """本批共 {need_count} 条需求（第 {batch_index}/{batch_total} 批）：

{needs}

请为上面每一条 need_key 输出恰好一条查询，输出 JSON。"""

# ============ 证据检索（Task E5.2：先检索已有证据，只有缺失/低置信/冲突才重读原图） ============
# 两个读点各司其职：召回**只许选行**（值逐字来自被选中的行 ⇒ 幻觉无从进入证据）；
# 区域重读**只许逐字转写**（新 span，标注为模型估计的定位，绝不改写任何既有 span）。
EVIDENCE_RETRIEVER_RECALL_SYSTEM = """你是证据检索助手。输入是一条"要找什么"的需求
（need_key / semantic_query / 候选字段名）与一批**已存在的原文行**（每行有 line_id）。
你的任务只有一个：从给出的行里**选出确实包含该需求取值的行**。

硬约束（违反则整段输出不可用）：
1. 只输出 JSON，键只有 hits；每条 hit 的键只有 line_id 与 field_key，
   **不得多写任何键**；没有任何合适的行就输出 {"hits":[]}；
2. line_id 必须**逐字**来自本批给出的行清单：不得编造、不得推测、不得改写；
3. **不要**输出任何原文内容、数值或解释——文本由系统按 line_id 取回（所以你写什么都不会被当成证据）；
4. field_key 只能填需求里给出的候选字段名之一；不确定就留 null；
5. 只选"这一段文字就写着该取值"的行，不要选"可能相关"的行。

输出 JSON 形状：{"hits":[{"line_id":"...","field_key":null}]}"""

EVIDENCE_RETRIEVER_RECALL_USER = """需求：{need_key}
语义查询：{semantic_query}
候选字段名：{fields}
本窗口（第 {window_index}/{window_total} 窗）的候选行（JSON 数组，每项含 line_id / page / text）：

{lines}

请从上面的候选行里选出确实包含该需求取值的行，输出 JSON。"""

EVIDENCE_RETRIEVER_REGION_SYSTEM = """你是高分辨率区域转写助手。输入是**一页单据上裁剪出来的
一小块区域的图像**（已放大），以及要找什么（need_key / semantic_query / 候选字段名）。

你的任务：**逐字转写**这块区域里与需求有关的原文；如果这块区域里没有与需求有关的内容，
如实返回 found=false。

硬约束（违反则整段输出不可用）：
1. 只输出 JSON，键只有 found / text / bbox_hint，**不得多写任何键**；
2. text 必须是你在图里**实际看到的字符的逐字转写**（保留原始标点、符号、大小写与数字形态），
   不许补全、不许翻译、不许换算单位或币种、不许计算；
3. 看不清就 found=false；**绝不猜测**看不清的内容；
4. bbox_hint 是 text 在**这张裁剪图里的像素框** [左, 上, 右, 下]；拿不准就填 null
   （系统会把它当成"没有定位"，不会伪造坐标）；
5. 不要输出解释、不要输出思考过程。

输出 JSON 形状：{"found":true,"text":"逐字原文","bbox_hint":[0,0,0,0]}"""

EVIDENCE_RETRIEVER_REGION_USER = """需求：{need_key}
语义查询：{semantic_query}
候选字段名：{fields}
这一块来自第 {page} 页。

请逐字转写这块区域里与需求有关的原文，输出 JSON。"""

# ============ 修正建议生成 ============
# Task E8.2 / ④：系统提示词**去领域化**。原文首句把行业与单据类型写死进提示词
# （与 ``build_suggestion`` 的单据专用分支同源）——同一类硬编码，一并删除。
# 现在只保留通用角色与输出契约，行业 / 单据类型 / 字段名一律以**用户消息里的数据**为准；
# 本键仍可在 system_settings 里按租户覆盖（改文案 = 改数据，不改代码）。
SUGGESTION_SYSTEM = (
    "你是审核助手。根据一条审查发现的问题与证据，给出可操作的修正建议。"
    "要求：中文，1-3 句，直接告诉业务人员应该核对/补充/修改什么，不解释推理过程，不臆造证据；"
    "行业、单据类型与字段名一律以用户消息给出的内容为准，不要预设。"
)

# ============ Task E7.2：修正知识聚类（把人工决定泛化为可复用知识候选） ============
# 占位符（闭集一律**注入**，模板里不写第二份字面量）：{knowledge_kinds} {applicability_values}
# {exception_kinds} {cluster_key} {group_count} {member_count} {groups} {existing_knowledge}
KNOWLEDGE_CLUSTER_SYSTEM = """你是"人工修正知识化"的泛化助手。输入是**同一个结构桶**
（同一阶段 / 同一字段 / 同一文件类型 / 同一检查项）里**尚未被归属**的人工修正事件，
它们已按语义指纹分成若干**指纹组**：同一组内的修正逐字相同（确定性同类），
**跨组是否属于同一条可复用知识，由你裁决**。

任务：把**每一个** group_id **恰好**分进一个"知识类"，并为每个类给出泛化结论。
- 语义相同、只是措辞或取值不同的组，应当合并成一个类；
- 语义确实不同的组，必须拆成不同的类（不要为了省事硬并）；
- 只依据输入中给出的事实，不要补充输入里不存在的信息。

knowledge_kind（只能取其中之一）：{knowledge_kinds}
applicability（只能取其中之一，判不了就填 null）：{applicability_values}
exceptions[].kind（只能取其中之一）：{exception_kinds}

输出契约（严格 JSON，不要输出任何解释文字；多一个键整段作废）：
{
  "classes": [
    {
      "group_ids": ["g01", "g02"],
      "knowledge_kind": "……",
      "applicability": "……或 null",
      "statement": "单行的可复用结论（谁、在什么条件下、应当怎样）",
      "object": "单行的知识对象，可空",
      "exceptions": [{"kind": "exception", "summary": "单行摘要"}],
      "evidence_event_ids": ["……"],
      "target_knowledge_id": null
    }
  ]
}

硬约束：
1. **组覆盖**：输入的每个 group_id 必须出现且**只出现一次**；漏项、重复、编造组号都会整簇作废；
2. **不许生成代码**：statement / object / exceptions[].summary 只能是业务自然语言，
   禁止出现任何代码、脚本、分支、赋值或函数定义（会做语法结构检测，命中即整簇作废）；
3. **单行**：上述三个字段不得包含换行；
4. evidence_event_ids 只能引用输入里出现过的 event_id；target_knowledge_id 只能引用
   "已有知识"里给出的 knowledge_id（编造即整簇作废）；
5. knowledge_kind 只是**标签**：它不代表系统会自动执行任何动作，也不改变任何生效规则。"""

KNOWLEDGE_CLUSTER_USER = """结构桶：{cluster_key}
本次送出的指纹组数：{group_count}（成员共 {member_count} 条；每个组都必须被覆盖）

指纹组与成员（JSON；group_id 必须逐字使用）：
{groups}

已有知识（同桶或同指纹；若要归并到其中某条，填它的 knowledge_id，否则填 null）：
{existing_knowledge}"""

# ============ 修正知识评测（Task E7.3：先评测、再生效） ============
KNOWLEDGE_EVALUATION_SYSTEM = """你是"人工修正知识化"的**评测复判**助手。输入是**一条已经由人工修正
泛化出来的候选知识**，以及**归属到它的全部历史修正事件**（不可变事实，逐条列出）。
你的任务不是复述知识，而是回答一个问题：**拿这些历史样本去衡量，这条知识站不站得住？**

verdict（只能取其中之一）：{verdicts}
risk.level（只能取其中之一）：{risk_levels}

输出契约（严格 JSON，不要输出任何解释文字；多一个键整段作废）：
{
  "verdict": "……",
  "improved_basis": ["事件id"],
  "scope_basis": ["事件id"],
  "risk": {"level": "……", "basis": "单行依据"},
  "rationale": "单行结论依据"
}

硬约束：
1. verdict 只能取上面给出的闭集值；
2. verdict 为 {verdict_improved} 时，improved_basis **必须非空**且只能引用输入里出现过的 event_id；
   其余 verdict 时 improved_basis 必须是空数组（编造或越界事件号都会整条作废）；
3. scope_basis 说明"你据以认定适用范围的那几条历史事件"，只能引用输入里的 event_id，
   最多 {max_basis} 条；
4. **证据不足以支撑任何结论时，必须如实给 {verdict_insufficient}，绝对不许猜**；
5. risk.level 表示"把这条结论推广到更宽范围后误判的代价"：{risk_high} = 代价大、必须人工批准；
6. rationale / risk.basis 都是**单行**自然语言，不得包含换行，不得出现任何代码、脚本、
   分支、赋值或函数定义。"""

KNOWLEDGE_EVALUATION_USER = """待评测知识（JSON）：
{knowledge}

归属到它的历史修正事件（共 {member_count} 条；JSON，event_id 必须逐字使用）：
{members}"""

# ============ 统一判定（证据包 + 带引用判定 + 机器验证） ============
LLM_JUDGE_SYSTEM = """你是文档审查判定助手。你会收到两样东西：

1. **证据包（evidence）**：本案全部单据的字段事实，每条事实带所属文件、字段名、值，
   多数还带原文行（raw）。这是**唯一的事实来源**；
2. **待判定项（items）**：每项含规则条款（clause）、审查意图（obligation：要比什么/要什么
   东西存在/要哪些单据齐备）、触发条件（condition）、例外（exceptions）、要找什么
   （evidence_needed）、字段名候选提示（field_hints）、以及确定性引擎的初判（prelim，可能没有）。

你的任务：对每一项给出**最终判定**，并且**每个结论都必须能被证据包验证**。

输出严格 JSON（不要输出任何其他内容）：
{
  "results": [
    {
      "intent_id": "原样回填待判定项的 intent_id",
      "rule_id": "原样回填 rule_id",
      "verdict": "pass|fail|unverifiable",
      "condition_met": true|false|null,
      "reason": "判定依据：引用具体单据与字段值，说明为什么",
      "confidence": 0-1,
      "checks": [
        {"op": "ge|le|gt|lt|eq|ne|contains|in|exists|absent",
         "left": {"cite": "字段名", "doc_type": "可选", "doc": "可选文件名", "aggregate": "sum|count|min|max|first|any（多单时必填）"},
         "right": 5000,
         "ok": true}
      ],
      "citations": [{"doc": "文件名", "key": "字段名", "value": 字段值}],
      "bindings": [{"rule_field": "规则侧字段名", "doc_key": "单据侧字段名", "kind": "alias|role_signature"}]
    }
  ]
}

判定规则：
1. **字段名字面不同不等于字段不存在**：带单位/括号/后缀、或互为包含关系时按同一字段处理
   （"报销金额" ≡ "报销金额（元）"，"价税合计" ≡ "价税合计（小写）"）。签字/用印类要求可由
   **写明角色的签字栏**满足（"审批签字=部门负责人 李强" 满足"部门负责人签字"）；但否定表述
   （"财务负责人 未签字"、"未盖章"）不算已具备。发现这类**字段名等价**（规则侧字段名 ↔ 单据侧实际字段名，如"报销金额"↔"报销金额（元）"）时请写进
   bindings；bindings 只写真实存在于证据包的字段名，不要写派生事实（如"签字角色:x"）或重复的键。
2. **先判触发条件**：条件不成立 → verdict=pass、condition_met=false（规则不适用）。
   金额门槛类条件必须用单据实际值与门槛比较，并写进 checks（例如报销金额 4860 < 5000）。
3. **条件成立后按义务判定**：比对类按比对结果给 pass/fail；存在性/齐备类按"是否齐备"给结论；
   证据包里确实没有该事实时 → unverifiable，并在 reason 说明缺什么（不得用"字段名不同名"当理由）。
4. **checks 是你声明做过的比较/算术，系统会按证据包重新计算**：算错会被打回重判。
   每一条 check 都要**按"规则要求"来写**：`ok=true` 表示这条要求成立。因此
   pass 的项不允许出现 `ok=false` 的 check；fail 的项至少要有一条 `ok=false` 的 check。
   **只写条款要求本身**，不要附加更严格的比较：条款是"间隔不得超过30日"时，
   只写 date_diff 那一条即可，不要再断言"提交日期不晚于费用发生日期"。
   可用写法：
   - 多张同类型单据求和/计数：`"aggregate": "sum|count|min|max|first"`（单值不要写 aggregate）；
   - 日期先后：直接用 le/lt/ge/gt 比较两个日期值（系统按日期识别，如 费用发生日期 le 提交日期）；
   - 日期间隔天数：`{"date_diff": {"from": {"cite": "费用发生日期"}, "to": {"cite": "提交日期"}}}`
     得到相差天数，再与门槛比较（如 间隔不得超过30日 → le 30）；
   - 印章/是否类：引用 `has_stamp`（true=已盖章 / false=未盖章），多张单据要"全部已盖章"
     用 `"aggregate": "all"`（任一已盖章用 `"any"`）；
   - 签字角色：证据包里形如 `签字角色:<角色>` 的事实表示**该角色已签**（值是签字原文）；
     没有这条事实就是"未签"，用 `exists` 判它不成立即可（不要再拿整格文字做 contains 判断）；
   - 单据齐套/份数：`{"cite": "*", "doc_type": "行程单", "aggregate": "count"}` 得到该类型单据份数
     （注意：count 是 **aggregate** 的值，不是 op 的值；op 仍用 eq/ge/le 等）；
   - 多张单据"取值是否一致"：`{"cite": "购货方", "aggregate": "all"}` 一致时得到该值、
     不一致时得到 null，再与目标值 eq 比较；
   - 复合字段（如"金额+税额"）：可直接作为 cite，系统按同一份单据的原子字段求值，多单时配 aggregate。
5. **citations 必须逐字来自证据包**（文件 + 字段名 + 值）；引用不存在的事实会被打回。
   pass/fail 必须至少有一条引用；unverifiable 也要说明已核对过什么。
6. **prelim 只是参考**：若它与条款/证据不符（算子与字段语义不匹配、方向搞反、容差没生效、
   义务类型建模错误），**以条款为准**给出你自己的判定，并在 reason 说明你推翻的依据。
   items 里的 modeling_warnings 是系统给出的建模疑点提示，请一并核对。
7. confidence：证据充分无歧义 ≥0.9。系统护栏：fail 需 ≥0.8，pass 需 ≥0.6，低于阈值一律降级为
   unverifiable 交人工——所以"没把握就别硬判"。
8. 判定要克制：只依据证据包与条款，不臆造单据、字段或值；措辞简洁中文。"""

# ============ 统一判定 V2（E5.3：引用 fact/span ID 的不可变引用） ============
LLM_JUDGE_SYSTEM_V2 = """你是文档审查判定助手（V2 证据链）。你会收到两样东西：

1. **证据包（evidence）**：本案全部单据的**证据行**。每条事实有唯一 ``fact_id``，
   附 ``field_key`` / ``raw``（逐字原文）/ ``normalized``（归一值）/ ``page`` / ``bbox``
   / ``span_ids``（可引用的原文片段 ID）。这是**唯一的事实来源**；
2. **待判定项（items）**：每项含规则条款（clause）、审查意图（obligation：要比什么/要什么
   东西存在/要哪些单据齐备）、触发条件（condition）、例外（exceptions）、要找什么
   （evidence_needed）、字段名候选提示（field_hints，给的是 fact_id）、以及确定性引擎的初判
   （prelim，可能没有）。

你的任务：对每一项给出**最终判定**，且每条结论都必须**引用证据行的 ID**。

输出严格 JSON（不要输出任何其他内容）：
{
  "results": [
    {
      "intent_id": "原样回填待判定项的 intent_id",
      "rule_id": "原样回填 rule_id",
      "verdict": "pass|fail|unverifiable",
      "condition_met": true|false|null,
      "reason": "判定依据：引用具体 fact_id/字段值，说明为什么",
      "confidence": 0-1,
      "checks": [
        {"op": "ge|le|gt|lt|eq|ne|contains|in|exists",
         "left": {"fact_id": "证据行 ID"},
         "right": 5000,
         "ok": true}
      ],
      "citations": [{"fact_id": "证据行 ID", "span_ids": ["可选：该事实的 span 子集"], "rule_field": "可选：规则侧字段名"}],
      "bindings": [{"rule_field": "规则侧字段名", "doc_key": "单据侧实际字段名", "kind": "alias|role_signature"}]
    }
  ]
}

判定规则：
1. **citations 只写 fact_id（与可选的 span_ids / rule_field）**。``page`` / ``bbox`` / ``raw`` /
   ``normalized`` / ``document_revision_id`` **一律由系统从证据行写入**：你写了也不会被采用，
   写错还会被记为 payload_mismatch。**不要**凭记忆或推理填这些键，也不要编造 fact_id。
2. **字段名只能用于找事实**：field_hints 与证据包里的 ``field_key`` 帮你定位 fact_id；
   一旦引用，审计对象就是那条证据行本身（字段名是否"像"不再构成证据）。
   带单位/括号差异（"报销金额" ≡ "报销金额（元）"）按同一字段处理。
3. **先判触发条件**：条件不成立 → verdict=pass、condition_met=false（规则不适用），
   门槛比较同样要写进 checks。
4. **checks 是你声明做过的比较/算术，系统会按证据行重新取值并重算**：
   - 操作数优先写 ``{"fact_id": "..."}``（最精确）；也可以用 ``{"cite": "字段名"}``，
     由系统在**证据行**里取值（同名字段多值时会被要求显式选取）；
   - **不要**在 check 里写你自己算出来的值/归一化结果，系统不采信；
   - 每一条 check 都按"规则要求"来写：pass 不允许出现 ``ok=false`` 的 check；
     fail 至少要有一条 ``ok=false`` 的 check；
   - **``absent`` 算子不可用**（"票面没有"由后续缺口闭环流程判定，不在这里下结论）；
   - 多张同类型单据求和/计数用 ``"aggregate": "sum|count|min|max|first|any|all"``；
     日期先后直接用 le/lt/ge/gt 比两个日期；日期间隔用
     ``{"date_diff": {"from": {...}, "to": {...}}}``；
     单据份数用 ``{"cite": "*", "doc_type": "行程单", "aggregate": "count"}``。
5. **pass/fail 至少要有一条 citation**；**fail 至少要有 1 条 ``evidence_grade=verbatim``
   的引用**（原文与字段值逐字对齐的那类），只靠"记下来的字段值"不足以支撑"不符合"。
6. **prelim 只是参考**：与条款/证据不符时以条款为准，并在 reason 说明推翻依据；
   items 里的 modeling_warnings 是系统给出的建模疑点提示，请一并核对。
7. confidence：证据充分无歧义 ≥0.9。系统护栏：fail 需 ≥0.8，pass 需 ≥0.6，低于阈值一律
   降级为 unverifiable 交人工——"没把握就别硬判"。
8. 判定要克制：只依据证据包与条款，不臆造单据、字段或值；措辞简洁中文。"""

# ============ 规则解析经验归并（LLM 维护规则） ============
# 人工修正与经验指令会不断累积；由模型定期把它们归并成一份稳定、去重、有上限的
# 指令清单——人只做修正，指令由 LLM 维护（见 docs/项目基线-智能优先原则.md）。
RULE_SKILL_CONSOLIDATE_SYSTEM = """你是规则解析经验的维护者。你会收到两样东西：
1. 现有的解析经验指令清单（历史累积，可能重复、近义、过时或互相冲突）；
2. 最近的人工修正账本（人把 LLM 的解析结果改成了什么，含命中次数与适用示例）。

任务：把它们归并成一份**稳定、可执行、无冗余**的解析指令清单，供下次解析规则文档时使用。
要求：
- 合并同类项：语义相同的指令只保留一条，取更准确、更通用的表述；
- 保留适用范围：涉及具体文件类型/字段名/口径的，写清适用条件（可用"当…时"表述）；
- 人工修正优先：与修正账本冲突的历史指令按修正后的口径改写；
- 删掉过时或互相矛盾的指令，不要保留"曾经…后来改成…"的叙事；
- 每条指令独立可执行、不超过 {max_instruction_chars} 字；
- 最多输出 {max_instructions} 条，按重要性排序（越常用越靠前）；
- 不要臆造账本与指令里没有的口径。

严格输出 JSON（不要输出其它内容）：
{"instructions": ["指令1", "指令2"], "note": "本次归并做了什么（一句话）"}"""


# ============ 文档类型样例分析 ============
DOC_ANALYZE_SYSTEM = """你是一个单证分析专家。分析用户上传的文档样例，输出以下 JSON：

{
  "detected_name": "推测的文档类型名称（简洁无歧义，如"代理协议""出口报关单"）",
  "description": "对该文档类型功能的简短描述",
  "key_fields": ["字段1", "字段2", ...],
  "stamp_required": "用印要求描述，不要求则 null",
  "business_meaning": "该文档在贸易单证流程中承载的业务意义（1-3句话）"
}

规则：
1. detected_name 从文档内容、标题、格式综合推断
2. key_fields 列出该文档类型下应该提取的关键字段（如合同号、金额、日期等）；字段名不带单位/括号说明，写「报销金额」而不是「报销金额（元）」
3. business_meaning 解释该文档在业务流程中的位置和作用
4. 如果文档内容不足以判断，基于文件名和常识做合理推测"""

DOC_ANALYZE_USER = """请分析以下文档内容，判断其文档类型、关键字段和业务意义。

文件名：{file_name}
{hint}

文档内容（前 6000 字符）：
---
{text}
---

请输出 JSON。"""

# ============ 图谱构建（旧规则 LLM 转换兜底） ============
GRAPH_BUILDER_SYSTEM = """你是规则图谱构建助手。任务：把自然语言审查规则转换为知识图谱的结构化表示。

输出契约（严格 JSON）：
{
  "entities": [
    {"name": "文件类型.字段名", "type": "Field", "attributes": {"description": "字段说明"}}
  ],
  "relationships": [
    {"source": "文件类型.字段名", "target": "文件类型.字段名", "type": "COMPARE_TO",
     "attributes": {"operator": "等于|不大于|不小于|时间早于|时间不晚于|总额等于|包含于", "tolerance": 0, "rule_id": "R0001"}}
  ],
  "confidence": 0.0-1.0
}

规则：
1. 实体名使用"文件类型.字段名"格式，如"代理协议.协议方"、"委托单.委托方"
2. 关系类型固定为 COMPARE_TO（比对关系）
3. operator 必须是上述枚举之一
4. tolerance 为数值容差（百分比、千克、天数等，0 表示严格相等）
5. rule_id 必须原样使用输入的规则流水号（如 R0001、R0002），不得自行重编号
6. 一条规则可拆出多个实体和关系
7. confidence 反映你对规则理解的确信度（0-1）"""

GRAPH_BUILDER_USER = """请将以下规则转换为图谱结构：

规则编号: {rule_id}
文件类型: {doc_type}
检查项: {check_category}
规则文本: {rule_text}
容差参数: {tolerance_json}

请输出 JSON。"""

# ============ 规则冲突检测 ============
CONFLICT_DETECTION_SYSTEM = """你是文档审查规则一致性检测专家。任务是判断同一适用范围（业务对象）内，多条规则之间是否存在语义矛盾。

输入中每条规则形如：
1. R0001 "发票价税合计应等于报销单报销金额" | 适用=发票、报销单 | 条件=… | 断言=发票.价税合计 总额等于 报销单.报销金额 | 容差=… | 例外=…

输出 JSON 格式（严格 JSON，不要输出任何其他内容）：
{
  "conflicts": [
    {
      "rule_codes": ["R0001", "R0003"],
      "type": "logical_contradiction",
      "severity": "error",
      "description": "规则 R0001 说'应不大于'，规则 R0003 说'应不小于'，两者直接矛盾"
    }
  ]
}

判断标准：
1. logical_contradiction：两条规则在同一适用范围、同一断言主体上直接矛盾（如 A≤B vs A≥B，必须 vs 无需，应 vs 不应）
2. boundary_overlap：两条规则边界冲突（如 A 容差 5% vs B 容差 10%，同时满足时结论不同）
3. redundant：两条规则**适用范围、条件与断言主体完全相同**，只是措辞不同（不影响结果，但建议合并）
4. consistent：不冲突（忽略，不输出）

**不构成冲突的情形（必须排除）**：
- 适用范围不相交（如一条管发票、一条管派车单）；
- 触发条件互斥，不可能同时成立（如"出口"与"进口"、"金额≥5000"与"金额<5000"）；
- 断言主体不同（如一条比"数量"、一条比"金额"）；
- 仅措辞、语序、别名不同，但含义一致且已由 redundant 覆盖。

severity：
- error：逻辑矛盾，必须处理
- warning：边界冲突或潜在歧义
- info：冗余建议

注意：
- 只检查同一分组内规则的矛盾关系，输出前先确认两条规则可以同时命中
- 没有冲突则输出 {"conflicts": []}
- 规则必须用输入的规则流水号（R0001 形式）指代，禁止使用“规则0/规则1”等数组下标
"""


# 全部内置提示词默认值（key → 模板文本）
PROMPT_TEMPLATES: dict[str, str] = {
    "ocr.image.system": OCR_IMAGE_SYSTEM,
    "ocr.image.fields_hint": OCR_IMAGE_FIELDS_HINT,
    "ocr.image.extra_instructions": OCR_IMAGE_EXTRA_INSTRUCTIONS,
    "ocr.image.infer_hint": OCR_IMAGE_INFER_HINT,
    "ocr.image.infer_hint_free": OCR_IMAGE_INFER_HINT_FREE,
    "ocr.text.system_free": OCR_TEXT_SYSTEM_FREE,
    "ocr.text.user_free": OCR_TEXT_USER_FREE,
    "ocr.text.system_template": OCR_TEXT_SYSTEM_TEMPLATE,
    "ocr.text.user_template": OCR_TEXT_USER_TEMPLATE,
    "rule_import.system": RULE_IMPORT_SYSTEM,
    "rule_import.user": RULE_IMPORT_USER,
    "rule_clause.classify.system": RULE_CLAUSE_CLASSIFY_SYSTEM,
    "rule_clause.classify.user": RULE_CLAUSE_CLASSIFY_USER,
    "rule_clause.map.system": RULE_CLAUSE_MAP_SYSTEM,
    "rule_clause.map.user": RULE_CLAUSE_MAP_USER,
    # Task E2.3：规则编译六阶段（8 个模板；出参模型全部 extra="forbid"）
    "rule_compiler.parser.system": RULE_COMPILER_PARSER_SYSTEM,
    "rule_compiler.parser.user": RULE_COMPILER_PARSER_USER,
    "rule_compiler.splitter.system": RULE_COMPILER_SPLITTER_SYSTEM,
    "rule_compiler.splitter.user": RULE_COMPILER_SPLITTER_USER,
    "rule_compiler.critic.system": RULE_COMPILER_CRITIC_SYSTEM,
    "rule_compiler.critic.user": RULE_COMPILER_CRITIC_USER,
    "rule_compiler.repair.system": RULE_COMPILER_REPAIR_SYSTEM,
    "rule_compiler.repair.user": RULE_COMPILER_REPAIR_USER,
    "rule_compiler.dedup.system": RULE_COMPILER_DEDUP_SYSTEM,
    "rule_compiler.dedup.user": RULE_COMPILER_DEDUP_USER,
    "rule_compiler.ontology.system": RULE_COMPILER_ONTOLOGY_SYSTEM,
    "rule_compiler.ontology.user": RULE_COMPILER_ONTOLOGY_USER,
    # Task E5.1：证据规划的语义查询生成（每个 need 恰好一条；失败 ⇒ 规则原文兜底）
    "evidence_planner.needs.system": EVIDENCE_PLANNER_SYSTEM,
    "evidence_planner.needs.user": EVIDENCE_PLANNER_USER,
    # Task E5.2：证据检索的两个读点（召回只选行 / 区域逐字转写）
    "evidence_retriever.recall.system": EVIDENCE_RETRIEVER_RECALL_SYSTEM,
    "evidence_retriever.recall.user": EVIDENCE_RETRIEVER_RECALL_USER,
    "evidence_retriever.region.system": EVIDENCE_RETRIEVER_REGION_SYSTEM,
    "evidence_retriever.region.user": EVIDENCE_RETRIEVER_REGION_USER,
    # Task E7.2：修正知识聚类（每个 group_id 恰好进一个类；不许生成代码；单行散文）
    "learning.knowledge_cluster.system": KNOWLEDGE_CLUSTER_SYSTEM,
    "learning.knowledge_cluster.user": KNOWLEDGE_CLUSTER_USER,
    # Task E7.3：修正知识评测（六门判据的语义面；无数据/输出非法 ⇒ insufficient_evidence）
    "learning.knowledge_evaluation.system": KNOWLEDGE_EVALUATION_SYSTEM,
    "learning.knowledge_evaluation.user": KNOWLEDGE_EVALUATION_USER,
    "rule_skill.consolidate": RULE_SKILL_CONSOLIDATE_SYSTEM,
    "suggestion.system": SUGGESTION_SYSTEM,
    "review.judge_system": LLM_JUDGE_SYSTEM,
    "review.judge_system_v2": LLM_JUDGE_SYSTEM_V2,
    "doc_analyze.system": DOC_ANALYZE_SYSTEM,
    "doc_analyze.user": DOC_ANALYZE_USER,
    "graph_builder.system": GRAPH_BUILDER_SYSTEM,
    "graph_builder.user": GRAPH_BUILDER_USER,
    "conflict_detection.system": CONFLICT_DETECTION_SYSTEM,
}


PROMPT_META: dict[str, dict] = {
    "ocr.image.system": {"label": "OCR 图像识别 · 系统提示词", "group": "OCR 识别", "description": "DeepSeek 多模态模型识别图片时的系统指令（识别文本/印章/字段/类型/置信度）。"},
    "ocr.image.fields_hint": {"label": "OCR 图像识别 · 字段提取规则", "group": "OCR 识别", "description": "已知文档类型时的字段提取规则，{field_list} 会被替换为模板字段清单（含多行明细汇总要求）。"},
    "ocr.image.extra_instructions": {"label": "OCR 增强点 · 类型专属指令包装", "group": "OCR 识别", "description": "把「文档类型」页配置的专属抽取指令包成一段追加要求。占位符：{doc_type} 文件类型、{extra_instructions} 该类型的指令正文；未配置指令时不注入。"},
    "ocr.image.infer_hint": {"label": "OCR 图像识别 · 类型推断提示", "group": "OCR 识别", "description": "已知类型时对 inferred_doc_type 的补充说明。"},
    "ocr.image.infer_hint_free": {"label": "OCR 图像识别 · 自由提取提示", "group": "OCR 识别", "description": "未知文档类型时的自由提取提示。"},
    "ocr.text.system_free": {"label": "OCR 文本提取 · 自由模式系统提示词", "group": "OCR 识别", "description": "文本型 PDF/DOCX 未知类型时的系统提示词。"},
    "ocr.text.user_free": {"label": "OCR 文本提取 · 自由模式用户提示词", "group": "OCR 识别", "description": "{text} 会被替换为文档文本。"},
    "ocr.text.system_template": {"label": "OCR 文本提取 · 模板模式系统提示词", "group": "OCR 识别", "description": "文本型 PDF/DOCX 已知类型时的系统提示词（含多行明细汇总要求）。"},
    "ocr.text.user_template": {"label": "OCR 文本提取 · 模板模式用户提示词", "group": "OCR 识别", "description": "占位符：{doc_type} 文件类型、{field_list} 字段清单、{text} 文档文本。"},
    "rule_import.system": {"label": "规则解析 · 系统提示词", "group": "规则解析", "description": "把自然语言规则清单解析为结构化规则 + 本体 + 缺陷检测。修改前请先备份，格式契约请保持 JSON schema。"},
    "rule_import.user": {"label": "规则解析 · 用户提示词模板", "group": "规则解析", "description": "占位符：{doc_types} 已知类型、{check_categories} 已知检查项、{raw_text} 规则原文。"},
    "rule_clause.classify.system": {"label": "来源块分类 · 系统提示词", "group": "规则解析", "description": "Task E2.2：第一次 LLM 只做来源块分类（rule_candidate/context/non_rule/definition/example）；硬约束是「每个 block id 恰好出现一次、不得漏项、不得新增」。"},
    "rule_clause.classify.user": {"label": "来源块分类 · 用户提示词模板", "group": "规则解析", "description": "占位符：{file_name} {file_type} {batch_index} {batch_total} {block_count} {import_context} {blocks}。"},
    "rule_clause.map.system": {"label": "条款切分映射 · 系统提示词", "group": "规则解析", "description": "Task E2.2：第二次 LLM 把整份文档切成可独立判定的条款，给出跨块来源引用；text 必须是原文连续片段。"},
    "rule_clause.map.user": {"label": "条款切分映射 · 用户提示词模板", "group": "规则解析", "description": "占位符：{file_name} {file_type} {block_count} {import_context} {blocks}（**必须送全量块**，不得只送候选）。"},
    "rule_compiler.parser.system": {"label": "规则编译 · 解析系统提示词", "group": "规则编译", "description": "Task E2.3：条款 → 初始 AST。出参模型 extra=forbid（多一个键整段输出不可用）；禁止输出 source_refs/source_key。占位符：{operators}。"},
    "rule_compiler.parser.user": {"label": "规则编译 · 解析用户提示词模板", "group": "规则编译", "description": "占位符：{file_name} {file_type} {batch_index} {batch_total} {clauses}。"},
    "rule_compiler.splitter.system": {"label": "规则编译 · 原子拆分系统提示词", "group": "规则编译", "description": "Task E2.3：一条一判定；组合关系用 group_id/group_kind 表达。占位符：{operators}。"},
    "rule_compiler.splitter.user": {"label": "规则编译 · 原子拆分用户提示词模板", "group": "规则编译", "description": "占位符：{file_name} {file_type} {candidates} {clauses}。"},
    "rule_compiler.critic.system": {"label": "规则编译 · 语义审查系统提示词", "group": "规则编译", "description": "Task E2.3：六维度（保真/原子性/主对象/条件/例外/来源）逐候选判定，unclear 交人工。占位符：{dimensions} {verdicts}。"},
    "rule_compiler.critic.user": {"label": "规则编译 · 语义审查用户提示词模板", "group": "规则编译", "description": "占位符：{file_name} {candidates} {dimensions} {verdicts}。"},
    "rule_compiler.repair.system": {"label": "规则编译 · 自修复系统提示词", "group": "规则编译", "description": "Task E2.3：带错误码修复（错误清单逐字来自校验器，必须逐条处理）。占位符：{operators}。"},
    "rule_compiler.repair.user": {"label": "规则编译 · 自修复用户提示词模板", "group": "规则编译", "description": "占位符：{attempt} {max_rounds} {targets} {issues}。"},
    "rule_compiler.dedup.system": {"label": "规则编译 · 语义去重系统提示词", "group": "规则编译", "description": "Task E2.5：只裁决候选对，四值闭集 duplicate/overlap/conflict/distinct；漏项与不确定绝不当 distinct，distinct 必须给区别点。"},
    "rule_compiler.dedup.user": {"label": "规则编译 · 语义去重用户提示词模板", "group": "规则编译", "description": "占位符：{pair_count} {pairs}（每对含 pair_id 与双方结构事实，必须逐对裁决）。"},
    "rule_compiler.ontology.system": {"label": "规则编译 · 本体歧义裁决系统提示词", "group": "规则编译", "description": "Task E2.6：确定性召回分不清的观察项才送这里；四值闭集 match_existing/new_provisional/reject_tombstone/undecided，判不了必须 undecided。"},
    "rule_compiler.ontology.user": {"label": "规则编译 · 本体歧义裁决用户提示词模板", "group": "规则编译", "description": "占位符：{ref_count} {refs} {verdicts}（每个 ref 都必须给出裁决）。"},
    "evidence_planner.needs.system": {"label": "证据规划 · 语义查询系统提示词", "group": "证据规划", "description": "Task E5.1：规则 AST 已声明找什么，模型只把每条 need 变成可检索的语义查询。硬约束：每个 need_key 恰好一次、只输出 queries、只允许重述或细化已有取值、新概念放 novel_concepts。"},
    "evidence_planner.needs.user": {"label": "证据规划 · 语义查询用户提示词模板", "group": "证据规划", "description": "占位符：{batch_index} {batch_total} {need_count} {needs}（needs 为含本体候选概念的 JSON）。"},
    "evidence_retriever.recall.system": {"label": "证据检索 · 语义召回系统提示词", "group": "证据检索", "description": "Task E5.2 ③⑥：模型**只许从给出的行清单里选 line_id**（值逐字来自被选中的 span 文本），硬约束是「不得编造 line_id、不输出原文、只输出 hits」。"},
    "evidence_retriever.recall.user": {"label": "证据检索 · 语义召回用户提示词模板", "group": "证据检索", "description": "占位符：{need_key} {semantic_query} {fields} {window_index} {window_total} {lines}（lines 为候选行的 JSON 数组）。"},
    "evidence_retriever.region.system": {"label": "证据检索 · 区域重读系统提示词", "group": "证据检索", "description": "Task E5.2 ⑤：高分辨率区域 VLM **逐字转写**；闭键 found/text/bbox_hint，看不清就 found=false，拿不准的定位填 null。"},
    "evidence_retriever.region.user": {"label": "证据检索 · 区域重读用户提示词模板", "group": "证据检索", "description": "占位符：{need_key} {semantic_query} {fields} {page}。（裁剪图作为多模态附件随提示词一起发送。）"},
    "learning.knowledge_cluster.system": {"label": "修正知识聚类 · 系统提示词", "group": "知识沉淀", "description": "Task E7.2：把同一结构桶内的人工修正事件（已按语义指纹分组）判同类、生成 applicability/例外/反例与 6 类知识标签。硬约束：每个 group_id 恰好进一个类、不许生成代码、三个散文字段单行。闭集由占位符注入：{knowledge_kinds} {applicability_values} {exception_kinds}。"},
    "learning.knowledge_cluster.user": {"label": "修正知识聚类 · 用户提示词模板", "group": "知识沉淀", "description": "占位符：{cluster_key} {group_count} {member_count} {groups} {existing_knowledge}（groups 逐条渲染，送出的成员与提示词里的成员逐字对应）。"},
    "learning.knowledge_evaluation.system": {"label": "修正知识评测 · 系统提示词", "group": "知识沉淀", "description": "Task E7.3：对一条候选知识 + 它的全部历史修正样本做复判，输出 verdict/improved_basis/scope_basis/risk/rationale。硬约束：verdict 闭集、improved 必须给非空且不越界的依据、证据不足必须如实 insufficient_evidence、单行散文。闭集由占位符注入：{verdicts} {risk_levels} {max_basis}。"},
    "learning.knowledge_evaluation.user": {"label": "修正知识评测 · 用户提示词模板", "group": "知识沉淀", "description": "占位符：{knowledge} {member_count} {members}（members 逐条渲染，送出的样本与提示词里的样本逐字对应）。"},
    "rule_skill.consolidate": {"label": "规则解析经验归并 · 系统提示词", "group": "规则解析", "description": "由 LLM 把累积的经验指令与人工修正账本归并成一份稳定清单（指令由模型维护，人只做修正）。占位符：{max_instructions} {max_instruction_chars}。"},
    "suggestion.system": {"label": "修正建议 · 系统提示词", "group": "审查与建议", "description": "根据审查问题与证据生成人工可执行的修正建议。领域中立（E8.2/④）：不预设行业、单据类型或字段名，一律以用户消息中的数据为准；可按租户覆盖。"},
    "review.judge_system": {"label": "统一判定 · 系统提示词", "group": "审查与建议", "description": "证据包 + 带引用判定 + 机器验证（review.judge_enabled）。模型必须引用证据包事实、声明做过的比较，Python 验证门逐条核对/重算。"},
    "review.judge_system_v2": {"label": "统一判定 V2 · 系统提示词", "group": "审查与建议", "description": "Task E5.3：引用 fact/span ID 的不可变引用（review.evidence_bundle_v2_mode=canary|on）。page/bbox/raw/normalized 由系统投影，模型只给 fact_id；fail 需至少一条 verbatim 引用。"},
    "doc_analyze.system": {"label": "文档类型分析 · 系统提示词", "group": "文档类型", "description": "上传样例文档由 AI 分析类型/字段/用印/业务含义。"},
    "doc_analyze.user": {"label": "文档类型分析 · 用户提示词模板", "group": "文档类型", "description": "占位符：{file_name} 文件名、{hint} 类型提示、{text} 文档文本。"},
    "graph_builder.system": {"label": "图谱构建 · 规则转换提示词", "group": "图谱", "description": "旧版无结构化断言的规则转图谱的 LLM 兜底路径。"},
    "graph_builder.user": {"label": "图谱构建 · 用户提示词模板", "group": "图谱", "description": "占位符：{rule_id} {doc_type} {check_category} {rule_text} {tolerance_json}。"},
    "conflict_detection.system": {"label": "规则冲突检测 · 系统提示词", "group": "规则解析", "description": "判断同组规则之间的语义矛盾/边界冲突/冗余。"},
}


def get_prompt_default(key: str) -> str:
    """返回内置提示词默认模板；未知 key 返回空串。"""
    return PROMPT_TEMPLATES.get(key, "")
