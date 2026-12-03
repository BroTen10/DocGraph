# DocGraph 系统执行全链路说明书

> 文档性质：当前代码实况（as-built）+ 目标架构差异 + 已知断点登记  
> 基准日期：2026-12-03  
> 适用范围：规则导入、规则确认、图谱构建、业务单据上传、OCR、证据组织、审查判定、结果展示、人工修正与知识回灌  
> 核心原则：本文描述“系统今天真实怎样运行”，不是仅描述“系统最终应当怎样运行”。

## 1. 这份说明书解决什么问题

DocGraph 目前不是一条完全替换完成的新流水线，而是两代执行链同时存在：

- legacy 链以可变 `rules`、`RuleSnapshot` 和 legacy Neo4j 图为主要事实；
- V2 链以不可变规则版本、执行计划、证据索引、版本图投影和可验证 Judge 为目标事实；
- 产品入口已经启用多项 V2 能力，但在没有完整 V2 发布版本时仍会显式进入 legacy 兼容模式；
- 部分“开关显示已开启”的能力，因快照数据结构不一致而在运行时实际关闭；
- 因此，同一份规则和单据在不同任务中可能走过不同证据路径，表面结论也可能不同。

本文给需求、测试、开发和运维提供同一张地图。阅读任何结果时，应依次回答：

1. 这次任务固定了哪个规则事实？
2. 使用的是哪张图？
3. 证据 V2、证据计划、检索和 Judge bundle 实际是什么档位？
4. 初判来自图谱还是旧检查器？
5. 最终结论是否被统一 Judge 改写？
6. 结果引用了哪些原件和 OCR 证据？
7. 是否发生 fallback；fallback 的原因是什么？
8. 人工修正是否已经沉淀，以及沉淀到了哪一层？

## 2. 一页结论

### 2.1 产品预期

理想主链应是：规则文档由 LLM 解析和编译，生成不可变规则版本与执行计划；图谱构建即发布该版本；业务单据形成无损证据；规则决定要找什么证据；检索与定向重读补足证据；LLM 做语义裁决；Python 验证引用和计算；人工只处理仍无法判定的事项，修正再沉淀为可泛化知识。

### 2.2 当前真实实现

当前最常见的真实主链是：

1. 规则导入同时写 legacy 规则，并尝试建立 V2 生命周期对象；
2. “构建图谱”读取 legacy 已确认且已启用规则，写 legacy Neo4j 图和 `RuleSnapshot`；
3. 构图完成在产品语义上即生效，不另设“发布”按钮；
4. 如果规则集没有 active published V2 version，审查任务进入显式 `legacy_version_mode`，固定最近一次 legacy `RuleSnapshot`；
5. OCR 处理合同下全部单据；
6. legacy 任务不会生成 V2 ExtractionPlan；证据计划、检索和缺口闭环通常不会成为权威路径；
7. 图谱引擎先给出初判，图谱为空时 legacy 任务还会运行旧四类检查；
8. 统一 Judge 读取规则、OCR 和已有字段，给出最终语义判定；Python 再验证引用、数值、日期、存在性和结论一致性；
9. 结果页只展示该条结果后端绑定的 `related_docs`，不是自动展示任务全部文件；
10. 人工改判会记录理由、证据和适用范围，并进入修正账本与知识生命周期，但“记录了”不等于“下一次必然直接照抄结论”。

### 2.3 当前最重要的理解

“图谱构建完成即发布”现在只完整成立于 legacy 发布语义；它还不等价于“生成了完整 V2 published version + execution plan + version projection”。这正是 legacy/V2 长期叠加的根因之一。

## 3. 端到端全景

```mermaid
flowchart TD
    A[规则文档] --> B[文本提取]
    B --> C[LLM 解析、拆分、结构化]
    C --> D[冲突与本体检查]
    D --> E1[legacy rules 可变事实]
    D --> E2[V2 artifact / run / candidate / revision / version 尝试]

    E1 --> F[构建图谱]
    F --> G[legacy Neo4j graph]
    F --> H[RuleSnapshot]

    E2 --> I{是否形成 active published V2 version}
    I -- 是 --> J[RuleSetVersion + ExecutionPlan + Version Projection]
    I -- 否 --> K[保留 legacy 发布语义]

    L[业务原件上传] --> M[文件分类]
    M --> N[OCR / 字段提取 / 页级材料]
    N --> O[Document + extracted_fields]
    N --> P[DocumentRevision / DocumentPage / EvidenceSpan 条件性写入]

    Q[启动审查] --> R{是否存在 published V2 version}
    R -- 是 --> S[固定版本、投影和流水线快照]
    R -- 否 --> T[legacy_version_mode + 固定最新 RuleSnapshot]

    S --> U[证据计划、检索、缺口闭环]
    T --> V[legacy 证据兼容路径]
    O --> U
    O --> V
    P --> U

    U --> W[图谱/执行计划初判]
    V --> W
    W --> X[统一 Judge 语义裁决]
    X --> Y[Python 验证门]
    Y -- 通过 --> Z[保存最终结果]
    Y -- 失败后重试仍失败 --> AA[unverifiable / escalated]
    Z --> AB[结果页与 OCR 对照]
    AA --> AB
    AB --> AC[人工改判或补证据]
    AC --> AD[不可变修正事件 + 知识候选/晋升]
    AD --> C
    AD --> X
```

## 4. 谁在每一步做决定

| 阶段 | 主要决定者 | 确定性约束 | 人工角色 |
|---|---|---|---|
| 规则文本解析 | LLM | 输出结构校验、租户/规则集作用域 | 只确认 LLM 判不了或低置信项 |
| 规则拆分与冲突检查 | LLM + 数据化检查器 | 唯一性、状态、Finding、发布门 | 处理冲突或歧义 |
| 图谱转换 | Python 确定性转换 + LLM | 已有结构化 assertion 优先确定性执行 | 不手写图关系 |
| 文件分类 | 当前仍含历史分类逻辑，部分依赖内容/LLM | 文档类型表与归一化 | 可修正文档类型 |
| OCR 与字段提取 | OCR/VLM/LLM + Python | 保存原文、字段、置信度、页信息 | 可修正 OCR/字段 |
| 证据计划 | 规则 AST/执行计划编译 | 仅 V2 非 legacy 且模式开启时生效 | 不手工配置逐条抽取规则 |
| 图谱初判 | Neo4j + Python 图引擎 | 文档类型、字段、操作符、容差 | 无 |
| 统一判定 | LLM | Python 验证 citations/checks/bindings | 只接管无法可靠判定的事项 |
| 结果展示 | 后端 `ReviewResult` + 前端 | `related_docs` 决定 OCR 对照范围 | 查看、解释、改判 |
| 修正回灌 | 人工事实 + LLM 泛化 | 事件不可变、聚类、晋升阈值 | 提供结论、理由、适用范围 |

## 5. 核心对象与事实源

| 对象 | 当前作用 | 是否不可变 | 当前权威程度 |
|---|---|---:|---|
| `RuleSet` | 规则隔离和业务场景边界 | 否 | 规则集作用域权威 |
| `Rule` / `rules` | legacy 当前规则、启用/确认状态 | 否 | legacy 审查和构图权威 |
| `RuleImportRun` | 一次规则导入及其快照 | 追加式 | 导入审计事实 |
| `RuleRevision` | V2 规则修订事实 | 是 | V2 编译输入 |
| `RuleSetVersion` | V2 不可变规则集合版本 | 是 | published 后为 V2 审查权威 |
| `RuleExecutionPlan` | V2 版本的可执行计划 | 是/版本化 | V2 证据规划与执行权威 |
| `RuleSnapshot` | 一次 legacy 构图使用的规则快照和 graph_id | 是 | legacy 构图发布物 |
| Neo4j `graph_id` | 规则关系和执行边 | 版本/快照隔离 | 图引擎读事实 |
| `Document` | 业务原件元数据、类型、OCR 和兼容字段 | 可修正 | 当前所有链路基础事实 |
| `DocumentRevision` / `DocumentPage` / `EvidenceSpan` | 无损证据、页、坐标和引用 | 追加/不可变 | V2 证据权威 |
| `ReviewTask` | 一次任务及启动快照 | 任务内固定 | 本次运行事实 |
| `ReviewResult` | 每条规则最终结论和证据元数据 | 可被人工留痕改判 | 用户可见结论 |
| `correction_events` | 每次人工修正的不可变事实 | 是 | 修正审计权威 |
| `correction_knowledge` | 聚类、泛化和晋升后的知识 | 生命周期状态化 | 后续模型上下文之一 |

不要把 `RuleSnapshot` 与 `RuleSetVersion` 当成同一个东西。前者是 legacy 构图快照，后者是 V2 不可变发布版本。

## 6. 规则生命周期

### 6.1 入口

产品入口为 `POST /api/rules/import-document`，实现主要位于：

- `backend/app/routers/graph.py`
- `backend/app/services/rule_import_task.py`
- `backend/app/services/rule_import_service.py`

支持 PDF、Excel、Word、Markdown 和 TXT。上传后文件先落临时位置，服务创建异步内存任务，前端轮询进度。

### 6.2 实际执行顺序

1. 校验规则集和文件类型；
2. 读取该规则集的流水线设置；
3. 产品入口强制把 `rules.parser_v2_mode` 设为最终启用档；
4. 提取文档文本并分块；
5. 将历史人工修正摘要作为模型上下文之一；
6. LLM 识别业务场景、规则边界、文件类型、检查意图、条件、义务、例外、字段和操作符；
7. 做重复、冲突和本体映射检查；
8. 写入 legacy `rules`，供当前页面、构图和兼容审查使用；
9. 同时尝试写入 V2 artifact/run/candidate/revision/version 生命周期；
10. 有阻断 Finding 的候选不会成为可发布成员；
11. 只有满足发布门的成员集合才能形成完整 published V2 version。

### 6.3 规则确认和启用

legacy 构图只读取“已确认且已启用”的规则。待确认检查项或规则不应越过规则集边界。检查项作用域已经按规则集隔离；业务场景相同不代表可以混入另一个规则集。

### 6.4 失败分支

| 失败点 | 当前行为 | 是否阻断后续 |
|---|---|---|
| 文件格式不支持 | 请求直接失败 | 是 |
| 文本提取失败 | 导入任务失败并记录错误 | 是 |
| LLM 解析局部失败 | 记录失败块/候选，可能继续其它块 | 局部 |
| 冲突或歧义 Finding | 候选禁用或待确认 | 阻断该候选发布 |
| legacy 写入成功、V2 编译不完整 | 页面仍可能看到规则，legacy 仍可构图 | 不阻断 legacy |

最后一种分支最容易造成误解：规则“导入成功”不保证 V2 版本已经可发布。

## 7. 图谱构建与“发布”语义

### 7.1 产品契约

当前产品没有额外“发布”按钮。用户点击构建图谱并成功完成后，该图谱即为 legacy 当前生效发布物。

入口为 `POST /api/rules/build-graph-async`，核心实现：

- `backend/app/services/graph_build_progress.py`
- `backend/app/services/graph_builder_service.py`

### 7.2 构图真实过程

1. 按租户和规则集读取已确认、已启用的 legacy 规则；
2. 没有可用规则则明确失败；
3. 为每条规则建立规则节点、文档类型、检查意图和字段关联；
4. 按结构分派：
   - 齐套性、印章：确定性转换；
   - 存在性要求：确定性转换为 `MUST_EXIST`；
   - 完整结构化 assertion：确定性转换；
   - 其它规则：LLM 转换为图实体和关系；
5. 低于置信阈值的转换仍写图，但标记 `low_confidence`；
6. 生成新的 `graph_id` 并写入 Neo4j；
7. 保存 `RuleSnapshot`，记录规则列表、图 ID、节点数、边数和操作者；
8. 保留历史图，不再因重建删除旧图；
9. 构建任务标记完成。

### 7.3 当前语义缺口

legacy 构图成功目前不会自动补齐：

- `RuleSetVersion` published 状态；
- 完整 `RuleExecutionPlan`；
- 对应的 V2 version graph projection 台账。

所以系统同时存在两句话：

- 面向用户：“构图成功即生效”；
- 面向 V2 内核：“没有 published version 时不能按 V2 pinned path 执行”。

当前通过显式 legacy 兼容模式把这两句话接起来，而不是增加发布按钮。

## 8. 业务原件上传、分类和 OCR

### 8.1 原件边界

原件归属于合同/业务案件。审查任务读取合同及其全部文档，不是只读取用户最后上传的一份文件。

### 8.2 文件分类

文档类型是后续证据匹配的关键键。图规则中 `source_doc_type` / `target_doc_type` 与 `Document.doc_type` 不一致时，图引擎可能认为“该类型文件不存在”，即使文件本身确实已上传。

当前分类层仍有历史硬编码和文件名弱证据。目标方向是：内容/LLM 提候选，本体 resolver 归一，文件名只作弱证据，不再扩充人工关键词表。

### 8.3 OCR 和字段事实

OCR 阶段产生两类事实：

- 兼容事实：`Document.ocr_text`、`Document.extracted_fields`、`ocr_status`、置信度等；
- V2 无损事实：文档修订、页材质、逐字行、坐标、EvidenceSpan 和规范化字段。

如果文档已是 `ocr_status=done` 且已有 `extracted_fields`，审查管线会跳过再次 OCR。这意味着“再次启动审查”不必然重新识别原件；只有缺失、失败或被明确触发重读时才会再次进入 OCR/定向重读。

### 8.4 OCR 的三种“有”和“没有”

必须区分：

1. 原件上有：肉眼可见；
2. OCR 原文有：`ocr_text` 中存在；
3. 结构化字段有：`extracted_fields` 或 V2 EvidenceSpan 中可被机器寻址。

图引擎通常依赖第 3 层；统一 Judge 能看到第 2 层，但 Python 验证也需要可寻址事实。仅“原件上有”不能保证机器判定成功。

## 9. 审查启动、版本固定与任务快照

入口为 `POST /api/reviews/start`，核心位于 `backend/app/services/review_service.py`。

```mermaid
flowchart TD
    A[启动审查] --> B[读取规则集流水线设置]
    B --> C[产品入口 finalized flags]
    C --> D[捕获 feature_flags_snapshot / pipeline_version]
    D --> E{有 active published V2 version?}
    E -- 是 --> F[固定 RuleSetVersion]
    F --> G[固定 GraphProjection]
    G --> H[pinned V2 任务]
    E -- 否 --> I{require_version=true?}
    I -- 是 --> J[HTTP 409 拒绝启动]
    I -- 否 --> K[legacy_version_mode=true]
    K --> L[固定最新成功 RuleSnapshot]
    L --> M[记录 legacy_reason=no_published_version]
    H --> N[创建 ReviewTask 后启动后台线程]
    M --> N
```

### 9.1 pinned V2 模式

任务固定：

- `rule_set_version_id`；
- `graph_projection_id`；
- `pipeline_snapshot`；
- `feature_flags_snapshot`；
- `pipeline_version`。

运行中即使又发布新版本，本任务也不漂移。

### 9.2 legacy 兼容模式

当无 published V2 version 且严格模式未开启时：

- `legacy_version_mode=true`；
- `legacy_reason=no_published_version`；
- 固定该规则集最近一次成功构建的 `RuleSnapshot`；
- 不把 legacy 快照伪装成 V2 version；
- 任务规则仍来自 legacy 当前启用规则。

这里仍存在一个残余不一致：图被固定在某个 `RuleSnapshot`，但 legacy 规则加载仍读 live enabled rules。因而构图后又修改规则但未重构图，理论上可能出现“旧图 + 新 live 规则”的组合。V2 pinned 路径的目标正是消除这种撕裂。

## 10. 审查运行阶段

核心函数为 `review_service._run_review_pipeline()`。

| 顺序 | 阶段 | 输入 | 输出/副作用 | 失败处理 |
|---:|---|---|---|---|
| 1 | 解析任务 pin | `ReviewTask.pipeline_snapshot` | pinned/legacy 执行身份 | 关键事实缺失则失败 |
| 2 | 证据计划 | 固定版本执行计划 | ExtractionPlan | off/legacy/异常时返回空，任务继续 |
| 3 | OCR 与字段提取 | 合同全部文档 | OCR、字段、页级事实 | 单文档可失败并留痕 |
| 4 | 证据检索与定向重读 | plan + 文档证据 | 候选证据、补读结果 | 失败降级，任务继续 |
| 5 | 缺口收敛 | evidence needs | ready / awaiting_evidence / escalated | 失败降级，任务继续 |
| 6 | 图谱初判 | 图 + 文档类型/字段 | prelim `ReviewResult` | legacy 可回退旧四类检查 |
| 7 | 统一 Judge | 规则 intent + 证据 + prelim | 语义 verdict | 验证失败重试，仍失败则升级 |
| 8 | 建议生成 | 最终失败/不可核验结果 | suggestion | 生成失败不应篡改结论 |
| 9 | 保存结果与摘要 | 全部结果和运行事实 | ReviewResult、summary、runtime snapshot | 数据库失败则任务失败 |

## 11. 图谱确定性审查

图引擎按规则图中的源文档类型、目标文档类型、字段、操作符、量词和容差执行。典型过程：

1. 找到规则执行边；
2. 按 `source_doc_type` 找源文档；
3. 按 `target_doc_type` 找目标文档；
4. 从结构化字段读取操作数；
5. 执行等于、大小、日期、存在性、汇总等确定性检查；
6. 生成 pass/fail/unverifiable 初判和 detail；
7. 记录 `source_doc_type`、`target_doc_type`、涉及文件和失败原因。

主要失败原因：

| 原因 | 含义 | 常见用户表现 |
|---|---|---|
| `no_docs_of_type` | 文档存在，但分类名与规则目标类型未对齐，或确实缺文档 | 认为缺单据，OCR 对照只出现一侧 |
| operand/field not found | OCR 原文可能有，但结构化字段无可寻址值 | 无法核验或被初判为失败 |
| low confidence | 转图或取值置信度不足 | 低置信标记、人工待确认 |
| graph unavailable | 图快照/投影不存在或不可用 | legacy 回退；pinned 路径明确失败或重建 |
| graph empty | 没有生成初判 | legacy 跑旧四类；pinned 交给统一 Judge |

## 12. legacy 旧四类检查

只有 legacy 档在图谱无结果时会运行：

1. 齐套性；
2. 印章；
3. 信息准确性；
4. 时间逻辑。

它们从当前启用的 legacy 规则按 `(doc_type, check_category)` 分组执行。它们是兼容层，不是新架构目标。根据“触即迁”原则，对这些模块的后续修改不能再新增业务场景或单据类型专用分支，应把规则迁为 LLM 产出、数据化执行的定义。

## 13. 统一 Judge 与验证门

```mermaid
sequenceDiagram
    participant G as 图谱/旧检查器
    participant I as Intent 编译器
    participant E as Evidence Bundle
    participant L as LLM Judge
    participant V as Python 验证门
    participant R as ReviewResult

    G->>I: prelim pass/fail/unverifiable
    I->>I: 条件、义务、例外、源/目标、evidence_needed
    I->>E: 请求本案证据
    E->>L: intent + 可引用事实
    L-->>V: verdict + checks + citations + bindings
    V->>V: 引用存在、数值/日期重算、结论自洽、置信度校验
    alt 校验通过
        V->>R: 保留或覆盖 prelim，并记录 judge_override
    else 校验失败
        V->>L: 带错误原因重试
        alt 重试通过
            L-->>R: 保存经验证结论
        else 仍失败
            V->>R: unverifiable / escalated + 失败原因
        end
    end
```

### 13.1 LLM 的职责

LLM 负责理解自然语言条件、义务、例外和跨单据语义，并输出：

- `verdict`；
- `condition_met`；
- `checks`；
- `citations`；
- `bindings`；
- `reason` 和 `confidence`。

### 13.2 Python 验证门的职责

模型说“通过”或“不通过”并不直接成为事实。验证门检查：

- verdict 是否在闭集内；
- 置信度是否满足护栏；
- citations 是否真实存在于本案证据包；
- pass/fail 是否有必要引用；
- 数值、日期、存在性等 checks 能否由机器重算；
- 条件未满足时结论是否自洽；
- bindings 是否只指向真实存在字段。

bindings 验证失败通常只丢弃绑定并留痕，不必推翻业务结论；引用或计算验证失败会打回重判。

### 13.3 初判与最终判定关系

当前默认允许统一 Judge 覆盖确定性初判，并在 `detail.judge_override` 中留痕：

- prelim 是 pass/fail，Judge 改写：`kind=override`；
- prelim 是 unverifiable 或没有结果，Judge 收敛出结论：`kind=resolved`。

因此结果页显示的是最终结果，不应仅凭结果标签推断“图引擎当时也是这样判断的”。

## 14. 证据计划、检索和缺口三态

### 14.1 目标流程

V2 规则执行计划先生成 evidence needs，检索按以下优先级寻找事实：已有规范化证据、已有 OCR/字段、语义召回、定向页/区域重读、VLM 重读，最后才进入人工。

### 14.2 三态

| 状态 | 含义 | 判定行为 |
|---|---|---|
| `ready` | 所需证据足够 | 进入 Judge |
| `awaiting_evidence` | 明确缺材料，补件可能解决 | 不送 LLM 硬猜，结果为 unverifiable，动作是补材料后重跑 |
| `escalated` | 有冲突、低置信或模型无法可靠解决 | 仍让 LLM 分析，但 pass/fail 不直接采信，进入人工决策 |

### 14.3 当前 legacy 限制

证据计划器明确拒绝 `legacy_version_mode=true` 或无 `RuleSetVersion` 的任务。因此 legacy 构图发布物不能直接获得完整 V2 ExtractionPlan。legacy 缺字段当前主要依赖兼容证据包、OCR 原文和统一 Judge 的通用补索引。

## 15. 结果页为什么显示某个结论和某些 OCR 文件

### 15.1 结论来源

结果标签来自最终 `ReviewResult.result`。`source` 可能标记 graph、llm、legacy 或 human；详细变更轨迹位于 `detail`，包括 prelim、judge、验证错误、版本来源和人工改判。

### 15.2 OCR 对照范围

结果页不是按 `target_doc_type` 动态扫描任务全部文档。它按这条结果的 `related_docs` 生成按钮和上一张/下一张范围；旧数据没有 `related_docs` 时只退回单一 `doc_id`。

所以要显示“报关单 vs 增值税发票”两个对象，后端必须在该条结果中绑定两个真实文档。若图引擎因类型不匹配没有找到目标文档，目标文档就不会进入 `related_docs`，结果页自然只显示报关单。

这不是纯前端展示问题。正确修复顺序是：

1. 文档分类/本体解析找到真实目标文档；
2. 证据包引用它；
3. ReviewResult 绑定它；
4. 前端按绑定范围展示。

不能通过“把任务全部文档都塞进对照”掩盖后端未建立比较关系的问题。

## 16. 人工改判、OCR 修正与知识回灌

### 16.1 人工改判保存什么

人工改判会保存：

- 新结论；
- 改判理由；
- 原判定和证据上下文；
- 适用范围（从人工决策队列改判时必填）；
- `detail.human_override` 留痕；
- 不可变 `correction_events`；
- 兼容修正账本聚合记录。

### 16.2 “下次不会再犯”实际是什么意思

当前正确表述应是：改判会进入后续规则解析和统一 Judge 的修正上下文，并可被聚类、泛化和晋升；但它不会无条件让下一次相似任务直接采用人工结论。

是否影响下一次取决于：

- 修正是否成功写入事件；
- 适用范围是否匹配；
- 知识模式是否启用；
- 是否完成聚类和晋升；
- 下一次任务是否读取对应修正摘要；
- 新证据是否与旧案例真正相同；
- Python 验证门是否允许该结论成立。

这样设计是为了防止一次局部改判变成全局硬编码。

### 16.3 OCR 人工修正

OCR/字段修正走独立的人类证据修正路径，产生 `human_correction` 运行和新证据事实。业务改判不能替代 OCR 修正：前者说明“结论错了”，后者说明“证据事实识别错了”。两者应分别留痕。

## 17. legacy 与 V2 执行矩阵

| 能力 | legacy RuleSnapshot 路径 | pinned V2 路径 |
|---|---|---|
| 规则来源 | live enabled `rules` | 固定 `RuleSetVersionItem` |
| 图来源 | 固定最近 `RuleSnapshot.graph_id` | 固定版本投影，必要时只为同版本重建一次 |
| 运行中防漂移 | 图部分固定；live 规则仍可能变化 | 版本、图和流水线均固定 |
| ExtractionPlan | 不生成 | 模式开启时生成 |
| V2 evidence retrieval | 通常不成为权威路径 | 可 live/shadow 执行 |
| 图为空 | 回退旧四类检查 | 不回退 live 规则，交统一 Judge |
| 统一 Judge | 使用兼容证据包 | 使用 V2 evidence bundle |
| 版本事实缺失 | 继续按显式 legacy 运行 | 明确失败，不静默使用当前 live 规则 |
| 历史重放 | snapshot + 当时兼容语义，仍有局限 | 按固定版本重放 |

## 18. 当前真实路径快照（2026-12-03）

对大多数“构图成功即生效、但没有 published V2 version”的规则集，实际路径是：

```mermaid
flowchart LR
    A[legacy rules] --> B[构建 legacy graph]
    B --> C[RuleSnapshot]
    C --> D[启动审查]
    D --> E[legacy_version_mode]
    E --> F[OCR / extracted_fields]
    F --> G[图谱初判]
    G --> H{图是否有结果}
    H -- 有 --> I[prelim]
    H -- 无 --> J[旧四类检查]
    J --> I
    I --> K[legacy evidence bundle]
    K --> L[统一 Judge]
    L --> M[Python 验证]
    M --> N[最终 ReviewResult]
```

需要特别注意：入口虽然把 evidence plan/bundle 等产品 flag finalized 为 on，但当前任务快照与部分 resolver 的数据契约不一致，真实执行可能仍为 off，见下一节。

## 19. 已知 P0 契约断裂：开关快照显示 on，运行实际 off

### 19.1 写入形状

`capture_task_context()` 当前可写出：

```json
{
  "schema": 1,
  "source": "provider",
  "flags": {
    "evidence.v2_mode": "on",
    "review.evidence_plan_v2_mode": "on",
    "review.evidence_bundle_v2_mode": "on"
  }
}
```

### 19.2 两套读取约定

`evidence_ingest_service.resolve_evidence_mode()` 可以读取这种扁平 `flags[key]="on"` 形状。

但 planner、retriever、gap resolver 和 review bundle 通过 `review_version_pin.stored_flags_view()` 读取，而它只识别：

```json
{
  "flags": {
    "effective": {
      "review.evidence_plan_v2_mode": "on"
    }
  }
}
```

### 19.3 实际后果

同一任务可能出现：

- `feature_flags_snapshot` 显示 plan/bundle 为 on；
- evidence ingestion 实际 live；
- planner/retriever/gap/bundle 实际解析为 off；
- `summary.judge.v2_mode=off`。

这是数据契约断裂，不是某条业务规则配置错误。它会让需求方看到“配置已开启”，却无法从结果推导真实执行路径，是当前最高优先级的可解释性问题之一。

## 20. R0005 真实案例追踪：为什么同规则同单据却得出不同结论

规则：若报关单币种为美元，则报关单金额应等于增值税发票共计美元。

### 20.1 真实证据

- 发票文件存在：`发票25442000000075482206.pdf`；
- 文档被分类为“销售发票”，规则目标类型是“增值税发票”；
- OCR 原文包含 `共计美元:2932.88`；
- `extracted_fields` 未包含 `共计美元`；
- 报关单总价为 `2932.88`。

### 20.2 失败任务的执行轨迹

1. 图引擎按 `target_doc_type=增值税发票` 精确找文档；
2. 实际文档类型为“销售发票”，得到 `no_docs_of_type`；
3. 图谱 prelim 认为缺目标单据；
4. 因目标文档未匹配，它没有进入该结果的 `related_docs`；
5. 结果页 OCR 对照只显示报关单；
6. Judge 从 OCR 原文能“看见” `2932.88`；
7. 但机器证据包没有可寻址的 `共计美元` fact；
8. Python 验证返回 `operand_not_found:共计美元`；
9. 最终结论不能采信，落为 unverifiable/失败路径。

### 20.3 为什么旧任务表面通过

旧任务中的 Judge 验证门更松，模型直接从 OCR 原文读取值并覆盖了初判，所以表面通过。新验证门要求机器可重算，暴露了原先被模型自由判断掩盖的证据缺口。

### 20.4 已完成的通用修复

统一 Judge 的 legacy 证据包现在会：

1. 从 intent 的 `evidence_needed` 收集规则实际需要的字段名；
2. 在 OCR 原文中通用解析 `字段:值`；
3. 把找到的值补为可寻址 fact；
4. 继续由 LLM 做语义判断；
5. 继续由 Python 重算验证。

该修复没有写入“增值税发票”“共计美元”或该客户专用分支。它解决的是“规则声明了所需字段、OCR 原文已有字段、结构化抽取却漏掉”的通用断点。

但它不替代文档类型本体归一。类型错配仍会影响图初判和 `related_docs`，后续仍需从分类/ontology 层收敛。

## 21. 主要失败类型与排查入口

| 用户现象 | 首查事实 | 可能根因 | 不应采用的补丁 |
|---|---|---|---|
| 构图成功但启动报“无发布版本” | `ReviewTask.legacy_version_mode`、严格模式 | legacy 发布与 V2 publish 未收敛 | 增加人工发布按钮 |
| 上传了目标单据但说缺失 | `Document.doc_type` vs target_doc_type | 分类/本体未对齐 | 给该文件名加专用关键词 |
| 原件有值但无法核验 | OCR 原文、extracted_fields、EvidenceSpan | 字段未结构化或验证包缺事实 | 给该字段写业务专用解析分支 |
| OCR 对照只显示一侧 | `ReviewResult.related_docs` | 后端未匹配/绑定另一侧 | 前端无条件展示全部文件 |
| flag 显示 on 但 summary 为 off | 快照 JSON 形状、各 resolver 结果 | 快照契约断裂 | 在单个 resolver 里再加一套临时判断 |
| 同规则同单据结果不同 | version/snapshot、judge mode、验证错误 | 执行档位或证据契约不同 | 只比较最终标签 |
| 人工改判后仍复发 | correction event、applicability、promotion | 修正未晋升或作用域不匹配 | 把个案理由写成全局 if |
| 图无结果却仍有结论 | `checks_source`、judge override | legacy fallback 或 Judge resolved | 假定所有结果都来自图 |

## 22. 单任务验收与调试 Runbook

每次真实业务验收不要只看最终 pass/fail。应保存以下检查表：

### 22.1 启动事实

- task_id、contract_id、rule_set_id；
- `legacy_version_mode`；
- `rule_set_version_id`；
- `snapshot_id`；
- `graph_projection_id`；
- `pipeline_version`；
- `pipeline_snapshot.version/graph/flags`；
- `feature_flags_snapshot` 原始 JSON。

### 22.2 文档与证据事实

- 合同下全部文档 ID、文件名、`doc_type`；
- 每份文档 OCR 状态和置信度；
- OCR 原文是否含目标值；
- `extracted_fields` 是否含目标字段；
- V2 页/Span 是否存在；
- evidence plan/retrieval/gap 的实际 mode 和产物。

### 22.3 判定事实

- 规则 ID、规则文本、source/target doc type；
- 图 prelim 及 reason_code；
- `checks_source`；
- Judge 实际 bundle mode；
- citations/checks/bindings；
- 验证错误和重试次数；
- 是否发生 `judge_override`；
- 最终 `related_docs`；
- 人工改判及 applicability。

### 22.4 一致性验收

以下三者必须逐项相等，否则任务应判为执行契约失败，而不是业务规则失败：

1. 启动快照声明的 mode；
2. 各 resolver 解析出的实际 mode；
3. task summary/runtime 记录的最终 mode。

## 23. 已知断点与技术债登记

### P0：必须先修复的契约问题

1. feature flag snapshot 存在两种结构，写入方和读取方不一致；
2. 缺少真实入口契约测试，无法保证“配置 → 快照 → resolver → summary”一致；
3. UI 没有直观展示当前规则集和任务实际执行档位、fallback 原因。

### P1：主链收敛问题

4. legacy 构图发布与 V2 publish 仍是两种语义；
5. legacy 规则无法生成权威 V2 ExtractionPlan；
6. 文档分类仍有历史文件名/关键词和场景分支；
7. 部分 fallback 只写日志或 summary，不一定在用户界面显式显示 reason_code；
8. legacy 图已固定但 legacy rules 仍从 live 表读取，仍有“旧图 + 新规则”风险；
9. E8.3 主链切换和完整回滚演练尚未彻底完成；
10. E8.4 legacy 事实源仍不能安全删除。

### P2：退出兼容层所需观测

11. 需要连续发布周期统计 legacy branch、旧四类检查和兼容证据包命中率；
12. 达到阈值后再删除 legacy，不应一边缺观测一边继续叠兼容层。

## 24. 收敛路线：先修契约，不再按真实单据逐条打补丁

### 第一阶段：让执行路径可见且可信

1. 定义唯一 feature flag snapshot schema；
2. 所有 resolver 复用同一个解析函数；
3. 增加入口级测试，机械断言声明档、实际档和 summary 一致；
4. 在规则集和任务 UI 展示：
   - legacy snapshot / V2 pinned；
   - rule/version/graph ID；
   - evidence ingestion / plan / retrieval / bundle / Judge mode；
   - fallback reason；
   - checks_source。

### 第二阶段：统一发布语义

5. 构图完成时，如果 V2 编译条件满足，原子地产生 published version、execution plan 和 version projection；
6. 条件不满足时，不伪装发布成功，明确显示阻断 Finding；
7. 不新增人工发布按钮，保留“构建完成即生效”的产品动作，但让它在内部完成同一套发布事务。

### 第三阶段：统一证据和分类

8. legacy 规则通过数据化编译获得 ExtractionPlan，或完成所有活跃规则集 V2 切流；
9. 文件分类改为内容/LLM 候选 + ontology resolver；
10. 让规则所需字段、证据 Span、引用和 `related_docs` 从同一证据事实生成；
11. 每个 fallback 强制写结构化 reason_code。

### 第四阶段：退出 legacy

12. 观察至少两个发布周期；
13. legacy branch 命中率、版本一致率、证据缺口率达到退出阈值；
14. 先停止写 legacy，再停止读 legacy，最后删除历史专用分支；
15. 保留历史任务可重放和审计。

## 25. 代码导航

| 主题 | 主要实现 |
|---|---|
| 规则导入入口 | `backend/app/routers/graph.py` |
| 规则导入异步任务 | `backend/app/services/rule_import_task.py` |
| 规则解析和 legacy/V2 写入 | `backend/app/services/rule_import_service.py` |
| 图谱异步构建 | `backend/app/services/graph_build_progress.py` |
| legacy 图构建 | `backend/app/services/graph_builder_service.py` |
| 版本图投影 | `backend/app/services/versioned_graph_service.py` |
| 审查启动与主管线 | `backend/app/services/review_service.py` |
| 版本固定 | `backend/app/services/review_version_pin.py` |
| 图谱审查 | `backend/app/services/graph_review_service.py` |
| 证据写入 | `backend/app/services/evidence_ingest_service.py` |
| 证据计划 | `backend/app/services/evidence_planner.py` |
| 证据检索 | `backend/app/services/evidence_retriever.py` |
| 缺口收敛 | `backend/app/services/evidence_gap_resolver.py` |
| 证据包 | `backend/app/services/review_evidence.py` |
| 统一判定 | `backend/app/services/review_judge.py` |
| 人工修正账本 | `backend/app/services/correction_ledger.py` |
| 修正聚类与晋升 | `backend/app/services/correction_clusterer.py`、`knowledge_promotion.py` |
| 结果页/OCR 对照 | `frontend/src/pages/ResultsPage.tsx` |
| OCR 上传页对照 | `frontend/src/pages/UploadPage.tsx` |

## 26. 文档维护规则

任何改变以下契约的代码修改，必须同步更新本文：

- 规则事实源或发布语义；
- 审查阶段顺序；
- feature flag schema 或 mode resolver；
- fallback 条件；
- 证据来源或验证门；
- `related_docs` 生成逻辑；
- 人工改判和知识晋升路径；
- legacy 退出条件。

变更说明至少写清：旧路径、新路径、迁移期兼容行为、reason_code、观测指标和退出计划。真实业务出现问题时，先把案例放入本说明书所定义的阶段和失败码中；如果无法归类，说明缺的是通用执行契约，而不是立即增加单据专用逻辑。

## 27. 基线自审

基线自审：通过

- 文档没有建议增加人工维护规则、别名表、关键词表或客户/单据专用分支；
- 保留确定性规则引擎，但要求规则由 LLM 导入、数据化并由统一验证门执行；
- 人工改判和 OCR 修正均要求沉淀为事实，并通过聚类、适用范围和晋升控制泛化；
- 没有以节省 Token 为理由移除 LLM 的规则理解、冲突检查或语义判定；
- 对 legacy 历史硬编码采用“触即迁”和有指标的退出方案；
- R0005 修复按 `evidence_needed` 和通用 `字段:值` 解析实现，不含业务特指。
