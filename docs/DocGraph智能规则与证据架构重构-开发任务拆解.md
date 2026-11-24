# DocGraph 智能规则与证据架构重构：开发任务拆解

> **状态**：开发准备版 v1.0（2026-11-21）  
> **适用对象**：后续开发智能体、代码审查智能体、测试智能体  
> **前置约束**：必须先阅读 `AGENTS.md` 与 `docs/项目基线-智能优先原则.md`  
> **工作方式**：按 Epic → Task 顺序执行；每个 Task 都必须测试先行、独立评审、独立提交。禁止把整份计划一次性交给一个智能体直接“大爆炸重写”。

## 0. 目标、非目标与一句话架构

### 0.1 总目标

把 DocGraph 从“规则导入后直接写入 live rules、人工逐条确认、字段模板先行 OCR、手工构图”的松耦合流水线，重构为：

```text
自然语言规则文档
→ 多轮 LLM 规则编译（拆分/批判/修复/冲突/可执行性验证）
→ 候选规则与 Finding
→ 人工只处理最终无法自动解决的 Finding
→ 不可变 RuleSetVersion 原子发布
→ 版本化知识图谱与执行计划
→ 无损页面证据层
→ 规则驱动的证据检索/定向多模态重读
→ LLM 带引用判定 + Python 领域中立验证
→ 人工修正形成知识候选，经评测后自动复用
```

### 0.2 必须实现的系统能力

1. 任意自然语言规则文档可以直接导入；新增客户、场景、单据、检查意图不要求人改 Python/YAML/关键词表。
2. 每条发布规则是可独立判定的最小原子规则，具有主对象、比较对象/要求、条件、例外、证据需求和来源。
3. 规则歧义、冲突、重复、指代不明、不可执行等问题先由 LLM 自检、自修复和聚类；只有最终无法决定的 Finding 才升级给人。
4. 人工一次决策可以处理同一语义簇，并沉淀为结构化知识；拒绝也必须沉淀为负知识。
5. 发布版本不可变，可完整重建图谱和执行计划；审查任务固定使用同一版本的规则、图谱和提示词配置。
6. OCR 不再以预定义字段清单为信息上限。系统先保存全量可检索基础证据，再按规则动态抽取事实。
7. 每个判定可回链到原始文件页码、文本 span、表格单元格或 bbox；无证据不得给出确定性结论。
8. 保留确定性规则引擎，但规则数据由 LLM 产出和维护；Python 只实现领域中立执行与验证原语。

### 0.3 本轮非目标

- 不开发 DSH 插件，不把 Harness 作为生产兜底。
- 不以降低 Token 为设计目标；允许多轮 LLM 调用换取质量。
- 不在第一阶段删除所有历史代码；先 shadow-run、双写、对比，再切换和退役。
- 不要求把全部案件事实永久写入 Neo4j；案件实例子图可按审查任务动态生成和缓存。
- 不允许借重构新增客户专用、单据专用、规则专用代码分支。

### 0.4 目标架构

```mermaid
flowchart TD
    A[SourceArtifact 原始规则材料] --> B[Rule Compiler]
    B --> B1[Parser]
    B1 --> B2[Atomic Splitter]
    B2 --> B3[Independent Critic]
    B3 --> B4[Ontology Resolver]
    B4 --> B5[Dedup & Conflict]
    B5 --> B6[Executability Validator]
    B6 --> C[CandidateRuleRevision]
    C --> D{是否仍有 blocking Finding}
    D -- 否 --> E[RuleSetVersion 原子发布]
    D -- 是 --> F[Exception Inbox]
    F --> G[Resolution + Revalidation]
    G --> D
    E --> H[Versioned Graph Projection]
    E --> I[Execution Plan]
    J[Original Documents] --> K[Page/Evidence/OCR Span]
    H --> L[Review Context Planner]
    I --> L
    K --> L
    L --> M[Targeted Retrieval / VLM Reread]
    M --> N[Fact Candidates + Citations]
    N --> O[LLM Judge]
    O --> P[Python Verification Gate]
    P --> Q[Verdict / Escalation]
    Q --> R[Correction Knowledge Lifecycle]
    R --> B
    R --> L
```

---

## 1. 全局开发约束

### 1.1 LLM-First 红线

每个 Task 的 PR/提交说明必须回答：

- Q1：新增规则/分支是 LLM 产出的数据，还是人手写代码？
- Q2：新增第 462 条规则、换客户、新单据是否需要改代码/配置？
- Q3：人工是否只处理 LLM 和验证门最终无法处理的异常？结果是否沉淀？
- Q4：确定性代码是否仅承担可复现的执行/验证原语？
- Q5：本次人工知识能否让同类问题下次不再出现？
- Q6：LLM 的理解、冲突检测、证据规划、语义判定职责是否被保留或增强？

结尾必须写：

```text
基线自审：通过
```

或明确写违规理由、退出计划与截止条件。

### 1.2 任务粒度与提交规范

- 一个 Task 应能由一个开发智能体在一个上下文中完成并自测。
- 原则上一个 Task 修改不超过 8 个生产文件；超过时必须拆成子任务。
- 数据模型/迁移、服务、API、前端分别提交，避免一个提交同时改动所有层。
- 每个 Task 的顺序固定：
  1. 阅读相关实现和测试；
  2. 写失败测试；
  3. 实现最小通用能力；
  4. 运行局部测试；
  5. 运行受影响回归；
  6. 写基线自审；
  7. 交独立审查智能体复核 diff；
  8. 再提交。
- 禁止在没有迁移回滚/兼容读取方案时删除列、表、旧接口。
- 禁止使用 `DB_RESET_ON_STARTUP=true` 完成任何升级。

### 1.3 Feature Flags 与渐进切换

主要能力不使用简单布尔开关，而统一使用四态模式：

```text
off → shadow → canary → on
```

- `off`：只运行旧链路；
- `shadow`：新链路运行并写专用影子数据，但对生产结果、人工队列和知识资产零副作用；
- `canary`：仅对稳定分配的租户/规则集读取新结果；
- `on`：新路径为默认，旧路径只保留 Kill Switch，达到退出条件后删除。

建议配置键：

| Key | 用途 |
| --- | --- |
| `rules.lifecycle_v2_mode` | 规则候选、Finding 与不可变发布生命周期 |
| `rules.parser_v2_mode` | 多轮 Rule Compiler V2 |
| `rules.publish_v2_mode` | 从候选发布 RuleSetVersion |
| `graph.projection_v2_mode` | 从 RuleSetVersion 构建版本化图谱 |
| `review.version_pinned_mode` | 审查任务固定使用发布版本 |
| `evidence.v2_mode` | 页面/span/fact 无损证据层 |
| `review.evidence_plan_v2_mode` | 规则驱动 ExtractionPlan 与定向重读 |
| `review.evidence_bundle_v2_mode` | 判定引用不可变 span/fact |
| `exceptions.inbox_v2_mode` | 统一例外收件箱 |
| `learning.knowledge_promotion_v2_mode` | 修正知识评测与晋升 |

所有模式必须：

- 默认 `off`，首次部署最多进入 `shadow`；
- 支持租户 allowlist、规则集 allowlist、稳定 canary 分配和全局 Kill Switch；
- 有读取失败的安全行为；
- 后台任务启动时捕获配置版本与完整快照，运行中不得漂移；
- 写入运行摘要，能够复现当次任务配置；
- 有关闭后的兼容路径；
- 不得长期维持两套业务逻辑，每个模式需写明切换与退役条件。

Shadow 硬约束：不得修改 live Rule、`active_version_id`、正式 Neo4j graph、旧 OCR 字段、正式审查结果、字段别名、正式 correction 计数、用户通知或人工队列。Shadow 失败只写影子运行状态和告警，不能影响旧主链路。

### 1.4 全局 Definition of Done

任一 Epic 只有同时满足下列条件才算完成：

- 新增模型具有租户隔离、唯一约束、索引和审计时间字段；
- 数据迁移幂等，重复执行无副作用；
- 后台任务失败可恢复，不能留下可执行的半批次数据；
- 单元测试不依赖真实 LLM；真实模型验收单独标记；
- API 有权限和跨租户测试；
- 前端有 loading/empty/error/permission 状态；
- 可观察指标写入任务 summary 或运行记录；
- 旧链路回归通过；
- 文档和配置样例同步更新；
- 基线自审通过。

---

## 2. 交付路线与依赖

| Epic | 主题 | 前置依赖 | 可并行性 | 退出标准 |
| --- | --- | --- | --- | --- |
| E0 | 黄金集、指标、开关与相关 ID | 无 | 可立即开始 | 能量化新旧链路差异 |
| E1 | 不可变规则生命周期数据底座 | E0 | 与 E4 部分并行 | 候选/发布版本可存储和回放 |
| E2 | Rule Compiler V2 | E1 | 与 E4 并行 | 自然语言→候选+Finding 可 shadow-run |
| E3 | 版本化图谱与版本固定审查 | E1、E2 | 后半与 E4 并行 | 规则/图谱/审查同版本 |
| E4 | 无损证据层 | E0 | 与 E1/E2 并行 | 页面/span/run 可追溯 |
| E5 | 规则驱动证据规划与统一判定接入 | E2、E3、E4 | 否 | 缺字段能触发检索/重读 |
| E6 | 例外收件箱与人工决策 UX | E1、E2，部分依赖 E5 | 部分并行 | 人只处理 escalated Finding |
| E7 | 修正知识生命周期 | E6 | 否 | 修正可聚类、验证、晋升、监测 |
| E8 | 切流、历史硬编码退役与最终验收 | E3–E7 | 否 | V2 成为主链路，旧逻辑退出 |

推荐同时开启两条基础工作流：

- **规则流**：E0 → E1 → E2 → E3；
- **证据流**：E0 → E4；

两条流在 E5 汇合。不要先做漂亮的例外收件箱，再补底层 Finding/Version；也不要先删除旧引擎，再证明新链路质量。

---

# Epic E0：质量基线、开关与可观察性

## Task E0.1：冻结补丁并建立重构指标

**目标**：在重构前能回答“新链路是否减少人工、提高覆盖、减少错误”。

**主要文件**：

- Modify: `backend/app/observability.py`
- Modify: `backend/app/models/rule_import_run.py`
- Modify: `backend/app/models/review_task.py`
- Modify: `backend/app/models/ocr_task.py`
- Create: `backend/app/services/refactor_metrics.py`
- Create: `tests/test_refactor_metrics.py`

**实现步骤**：

- [x] 定义导入指标：源条款数、候选数、原子规则数、来源覆盖率、blocking Finding 数、自修复数、升级数、自动接受数。
      （键名与原因码已定义；E0.1 已接现有数据源＝源条款 expected/covered/missing、规则总数/入库、解析错误、冲突、缺陷分级；
      候选数/原子规则数/自修复数/升级数/自动接受数在 E1/E2 产出后发事件——**不填 0 伪造**。）
- [x] 定义审查指标：evidence need 总数、找到/不存在/不可辨认/冲突/未处理数、定向重读次数、verified/retried/escalated。
      （统一判定 `judge_*` 16 项已接；evidence need / 定向重读留待 E4/E5 发事件，键名与原因码已冻结。）
- [x] 定义人工指标：每 100 条规则人工触达数、聚类压缩比、同类修正复发数。
      （人工改判发 `human_decision`；账本侧只读聚合 `human_correction_count` / `human_cluster_count` /
      `human_repeat_correction_count` / 每 100 条规则触达数，分母口径由调用方给定。）
- [x] 指标只存计数、ID 和原因码，不把完整规则/OCR 正文写日志。
      （事件表**无任何 Text 列**；counts 只收非 bool int、refs 只收白名单键 + 安全短 ID 正则；
      已有"注入正文 → 落库扫描无正文/无中文"的探针与用例。）
- [x] 为现有导入/OCR/审查任务增加 `pipeline_version`、`correlation_id`、`feature_flags_snapshot`。
      （三张任务表各三列，均带 server_default，旧 raw SQL 写入路径零影响。）
- [x] 增加单测，验证各类事件可聚合且租户隔离。

**验收**：旧功能不变；任一任务可通过 correlation_id 串起导入、图谱、OCR、审查和人工修正。

**回滚**：新增字段/表只增不删；关闭指标写入不影响主流程。

> **完成记录（2026-11-21）**：commit `1a447e8`（观测基座与指标事件表）、`e74dc63`（任务链路 correlation 贯通）。
> 新增 `backend/app/models/refactor_metric_event.py`、`backend/app/services/refactor_metrics.py`，
> 修改 `observability.py` / `main.py` / `database.py` / 三张任务模型 / 四个服务。
> 测试：`tests/test_refactor_metrics.py`（8）+ `tests/test_pipeline_correlation.py`（11）；
> 全量 `pytest tests -q` → 354 passed（基线 335）。独立 Reviewer 复核：**未发现阻塞问题**。
> Kill Switch：`REFACTOR_METRICS_ENABLED=0` 或 `set_metrics_write_enabled(False)`。
> 观察入口：`refactor_metrics.correlation_trail(db, tenant_id, correlation_id)`（E0.1 不加对外读接口，保留服务函数）。

## Task E0.2：建立三类黄金集

**目标**：没有黄金集不得切换主链路。

**主要文件**：

- Create: `tests/golden/rules/`
- Create: `tests/golden/evidence/`
- Create: `tests/golden/review/`
- Create: `tests/golden/manifest.yaml`
- Create: `tests/test_golden_manifest.py`
- Modify: `tests/README.md`

**数据集至少包含**：

- 贸易单证 4 条真实勾稽规则；
- 费用报销条件签字、审批层级、时限规则；
- 一个此前未内置的新业务场景；
- 歧义、冲突、重复、跨段引用、OR/AND/至少 N 项；
- 增值税发票备注栏“共计美元”；
- 文本 PDF、扫描 PDF、图片、DOCX、多页表格；
- 正确、缺材料、低清晰度、互相矛盾证据。

**实现步骤**：

- [x] manifest 记录样本 hash、来源、许可、预期规则、预期 Finding、预期事实与判定。
- [x] 敏感样本脱敏；禁止把客户机密直接提交仓库。
      （**样本全部合成**，`policy.contains_pii_allowed: false`；独立 PII 扫描零命中真实数据。）
- [x] 为规则集定义 source coverage、atomic rule、subject/object、condition/exception 预期。
- [x] 为证据定义 page/span/raw/normalized/currency/unit/status 预期。
- [x] 为审查定义 pass/fail/unverifiable/escalated 与 citation 预期。
- [x] 测试 manifest 完整性、文件 hash、唯一 case id。

**验收**：黄金集可离线跑结构测试；真实 LLM/VLM 用例有显式 `--live` 开关。

> **完成记录（2026-11-21）**：commit `8a68ad0`。
> `tests/golden/manifest.yaml` 为唯一预期真相源（13 case / 27 来源 / 20 原子规则 / 18 fact / 15 判定 / 42 覆盖维度）——
> 规则：`rule.trade.reconcile`（4 条勾稽）、`rule.expense.policy`（条件签字/审批层级/时限）、
> `rule.dg_transport.policy`（**此前未内置的新场景**）、`rule.edge.cases`（歧义/冲突/重复/跨段引用/OR/AND/至少 N 项，含 `.md` + 合并单元格 `.xlsx`）；
> 证据：`evidence.invoice.usd_note`（备注栏「共计美元」，DocumentType 未预设该字段）、`evidence.docs.media_matrix`
> （文本 PDF / 扫描 PDF / 图片 / DOCX / 多页表格）、`evidence.quality.low_legibility`、`evidence.quality.conflicting`；
> 审查：正确 / 缺材料 / 低清晰度 / 矛盾证据 / 备注缺失，四态 verdict 齐全，`metrics.unexpected_pass == 0`。
> 三类离线门：结构校验（schema / 唯一 id / hash / PII / 词表 / 覆盖矩阵，必含维度已冻结）、
> 内容门（span 文本、bbox 页内与容差、fact/citation 指向、表格行列）、环境门（`--check` 退出码 0/1/2）。
> 测试：`tests/test_golden_manifest.py` → passed=32；`tests/test_golden_live.py` → 13 skipped（默认零模型调用）。
> 独立 Reviewer 复核：**未发现阻塞问题**（其 N1「内容门是死代码」等 8 项已全部修复）。
> 二进制不入库：`tests/golden/.generated/` 由确定性生成器运行时产出，已 gitignore。

## Task E0.3：增加 Feature Flag 与运行快照

**目标**：所有新链路可 shadow-run 和安全关闭。

**主要文件**：

- Modify: `backend/app/services/settings_service.py`
- Modify: `backend/app/prompt_templates.py`（仅元数据，不加入业务分支）
- Modify: `frontend/src/pages/settings/RuntimeSettingsTab.tsx`
- Create: `tests/test_refactor_feature_flags.py`

**实现步骤**：

- [x] 注册第 1.3 节的所有开关及说明。
      （10 个模式开关 + `pipeline.kill_switch` / `canary_percent` / `tenant_allowlist` / `allow_full_on`
      + 10 个 `<flag>.rule_set_allowlist`，共 24 个 key，全部 `group="实验特性"`、默认 `off`。
      **有意偏离**：`prompt_templates.py` 未改——E0.3 不新增 V2 提示词 key，预注册"未接入"的提示词会造出死配置。）
- [x] 提供统一 `get_pipeline_flags(db, tenant_id)`，一次读取并生成不可变快照。
      （frozen dataclass + `MappingProxyType`；含 `config_hash` / `snapshot_hash` / 每 key 的
      `effective` / `reason` / `bucket`；优先级 P0–P8：kill_switch > 非法值 > off > 租户白名单 > 规则集白名单 >
      白名单提权 > canary 分桶 > 声明态；稳定分桶只由 tenant_id 决定，加量不回退。）
- [x] 后台线程启动前捕获快照，运行中不受设置变化影响。
      （导入 / 审查 / OCR 单文档 / OCR 批量 / 图谱五个入口全部在 `Thread(...).start()` 之前捕获并写入运行记录；
      守卫测试用 AST 扫描阻止绕过快照直读设置。）
- [x] UI 将实验性开关独立分组并显示风险提示。
- [x] 测试默认关闭、租户覆盖、运行中快照不变化。

**退出标准**：E1–E7 的所有新入口都必须受明确开关控制，且开关状态进入运行记录。

> **完成记录（2026-11-21）**：commit `e89686d`（后端）、`81c0ca0`（前端）。
> 测试：`tests/test_refactor_feature_flags.py`（37）+ `frontend/.../RuntimeSettingsTab.test.tsx`（7）；
> 全量 `pytest tests -q` → 423 passed / 13 skipped；`npm --prefix frontend test -- --run` → 108 passed；`npm --prefix frontend run build` 通过。
> 独立 Reviewer 复核：**通过**（其 9 条非阻塞项已全部修复，含"canary 可绕过 shadow 首发布闸门"与"越界百分比 clamp 到全量"两处安全默认值）。
> 一键回滚：`pipeline.kill_switch=true`（无需发版）；数据级回滚＝删除对应 `system_settings` 行。
> `CANARY_SALT` 变更属破坏性运维动作（全体租户重排），已在代码注释中声明需评审留痕。

---

# Epic E1：不可变规则生命周期数据底座

## Task E1.1：定义生命周期模型与迁移

**目标**：把“原始材料、编译运行、候选、Finding、Resolution、不可变规则修订、发布版本”从 mutable Rule 中拆开。

**新增模型建议**：

1. `RuleSourceArtifact`
   - `rule_set_id/source_type/file_name/content_hash/storage_ref/extractor_version/metadata`
2. `RuleCompilationRun`
   - `source_artifact_id/status/model_snapshot/prompt_snapshot/skill_snapshot/flags_snapshot/stats/error/parent_run_id`
3. `CandidateRuleRevision`
   - `run_id/candidate_no/schema_version/canonical_ast/source_refs/fingerprint/status`
4. `RuleFinding`
   - `run_id/candidate_id/type/severity/status/fingerprint/evidence/proposals/recommended_action/impact`
5. `FindingResolution`
   - `finding_id/action/patch/rationale/applicability/resolver_type/resolver_id/validation_status`
6. `RuleIdentity`
   - 稳定业务 ID，不保存可变语义
7. `RuleRevision`
   - `rule_identity_id/revision_no/canonical_ast/content_hash/created_from_candidate_id`
8. `RuleGroupRevision`
   - `logic=all|any|at_least/threshold/provenance`
9. `RuleGroupRevisionItem`
   - 关联原子 RuleRevision
10. `RuleSetVersion`
    - `rule_set_id/version_no/parent_version_id/content_hash/status/published_at/published_by/publish_run_id`
11. `RuleSetVersionItem`
    - 关联 RuleRevision/RuleGroupRevision、顺序和 enabled 状态

**主要文件**：

- Create: `backend/app/models/rule_lifecycle.py`
- Modify: `backend/app/models/__init__.py`
- Create: `backend/app/migrations/rule_lifecycle_v2.py`
- Modify: `backend/app/database.py`
- Create: `tests/test_rule_lifecycle_models.py`
- Create: `tests/test_rule_lifecycle_migration.py`

**关键约束**：

- 所有业务表租户隔离。
- `RuleRevision` 和已发布 `RuleSetVersion` 不允许 UPDATE/DELETE；修订只能新增。
- `RuleSetVersion(rule_set_id, version_no)` 唯一。
- content hash 基于规范化 AST 和有序成员计算。
- Finding 用稳定 fingerprint 去重和 reopen。
- 模型输出只保存结构化 rationale/evidence，不保存或要求模型输出隐藏思维链。

**测试先行**：

- [x] 跨租户不可见。
- [x] 已发布版本不能修改。
- [x] 相同 AST 得到相同 hash。
- [x] 不同顺序但语义声明有序时 hash 行为明确。
- [x] 同 Finding 再检出执行 reopen 而非重复新增。
- [x] 迁移重复执行幂等。

**验收**：仅新增模型，不改变现有规则导入和审查行为。

> **完成记录（2026-11-21）**：commit `e60a598`。新增 `backend/app/models/rule_lifecycle.py`（11 张表）、
> `models/rule_lifecycle_guards.py`（ORM 不可变 + 思维链键守卫）、`services/rule_lifecycle_hash.py`
> （规范化哈希 / Finding 指纹 / reopen 计划器）、`migrations/rule_lifecycle_v2.py`（幂等建表 + 7 个触发器）。
> 测试：`tests/test_rule_lifecycle_models.py`（17）+ `tests/test_rule_lifecycle_migration.py`（11）；
> 全量 `pytest tests -q` → 451 passed / 13 skipped（基线 423/13）。独立 Reviewer 复核：**有条件通过**，
> 2 个阻塞项（大数哈希静默舍入、发布两步法未固化）与 6 项非阻塞项**已全部修复**并补用例。
>
> **对计划的修订（实施中发现，已落地）**：
> 1. `rule_findings.status` 宽度 **VARCHAR(16) → VARCHAR(24)**：计划自带的状态词表含 17 字符的
>    `verified_resolved`，16 位落库直接 `DataError`，reopen 流程不可能实现。
> 2. **发布必须两步**：`RuleSetVersion(rule_set_id) WHERE status='published'` 是部分唯一索引，
>    PG 不允许其 DEFERRABLE，且 SQLAlchemy 的 UPDATE 批次顺序不由赋值顺序决定 →
>    发布事务必须「旧版本置 `superseded` + `flush()`」再「新版本置 `published` + `commit()`」。
>    单次 flush 的写法在 PK 顺序不利时必然 `IntegrityError`（已用确定性用例钉住，E1.2 不得依赖顺序）。
> 3. 不可变性边界补充：版本**只能以 `draft` 插入**（其余状态只能由 UPDATE 到达）；
>    已发布版本**不允许增删改成员**（含 INSERT）；`publishing` 状态禁止 DELETE；
>    维护上下文 `app.rule_lifecycle_maintenance` 是唯一回填通道（事务级，`SET LOCAL`）。
> 4. `RuleCompilationRun.flags_snapshot` → **`feature_flags_snapshot`**（与 E0.1 三张任务表同一词汇）。
> 5. `RuleSourceArtifact` 只存 `storage_ref`，不存原文件正文（无损存储属 E4）。
> 6. `touch`（同一 open 问题再检出）也追加去重证据（不涨 `reopen_count`），避免新证据被丢弃。
>
> **移交后续 Task 的约束**：触发器不约束 `rule_set_versions` 的目标状态（状态机由 E1.2 保证）；
> 思维链键守卫在 ORM 层，raw SQL 可绕过（DB 侧无此守卫，已知边界，E2 起改为结构化 schema 白名单）；
> E1.4 删除未被引用的 backfill 版本必须显式开启维护上下文。

## Task E1.2：实现生命周期仓储与状态机

**目标**：所有状态变化经过服务层，不允许路由直接修改字段。

**主要文件**：

- Create: `backend/app/services/rule_lifecycle_service.py`
- Create: `backend/app/schemas/rule_lifecycle.py`
- Create: `tests/test_rule_lifecycle_state_machine.py`

**状态机**：

```text
CompilationRun: pending → parsing → validating → resolving → ready_to_publish
                                    ↘ failed / cancelled
Candidate: parsed → validating → self_repairing → accepted | escalated | rejected
Finding: open → auto_repairing → verified_resolved
                 ↘ escalated → human_resolved | waived | rejected
RuleSetVersion: draft → publishing → published | failed → superseded
```

**实现步骤**：

- [x] 为每种状态定义允许转换和原因码。
- [x] blocking Finding 未关闭或未 waiver 时禁止 run ready_to_publish。
- [x] `waived` 必须有理由、适用范围、操作者和影响快照。
- [x] 状态变化写审计日志。
- [x] 并发状态更新使用版本号或 compare-and-set，避免重复发布。
- [x] 提供运行统计重算函数，不信任客户端计数。

**验收**：非法状态转换均失败；异常不能让候选直接进入 published。

> **完成记录（2026-11-21）**：commit `1122333`。新增 `backend/app/services/rule_lifecycle_service.py`、
> `backend/app/schemas/rule_lifecycle.py`；改 `rule_lifecycle_hash.py`（公开词表名 + 向后兼容的 `waiver_effective`）、
> `models/rule_lifecycle.py`（新增 `REASON_CODE_PATTERN_TEXT` 常量）。
> 测试：`tests/test_rule_lifecycle_state_machine.py`（34）；全量 `pytest tests -q` → 485 passed / 13 skipped（基线 451/13）。
> 独立 Reviewer 首轮判**不通过**，2 个阻塞项与 9 项非阻塞项**已全部修复**：
> ① `publish_version(gate_scope="skip")` 可被调用方关掉门禁 —— 已删除，免门禁改为显式
> `allow_ungated_publish` 且强制维护上下文 + 独立审计；② `waive_finding(impact_snapshot=…)` 客户端值直接落库 ——
> 已改为服务无条件生成，客户端入参不再存在。
>
> **对计划的修订（实施中发现，已落地）**：
> 1. **`Candidate.accepted` 不是终态**（E6.2 撤销处置 / 退回重编译），唯一终态是 `rejected`。
> 2. **`RuleSetVersion` 没有 `failed → superseded`**：`failed` 被守卫与触发器冻结，重发 = 新建版本。
> 3. 增加 `auto_repairing → escalated`（原因码 `escalation_requested`）：处置入口期望集合含
>    `auto_repairing`，而原有两个原因码语义都不是"自动修复中决定介入"。
> 4. 门禁范围增加 `rule_set_only`（版本无 `publish_run_id` 的 E1.4 手工版本用它，而不是跳过门禁）。
> 5. `recompute_version_stats` 对 `failed` 同样拒绝持久化（`failed` 也被冻结，只有 draft/publishing 可改）。
> 6. 新增 ORM **状态守卫**：三张新表的 `status` 只能在服务层转换上下文（或维护上下文）内变更，
>    裸 ORM 赋值抛 `IllegalStateTransition(status_change_requires_service)`。
>    **已知边界**：raw SQL / Core `update()` 仍可绕过，DB 触发器列为后续硬化项。
>
> **移交后续 Task 的约束**：`publish_version` **不 commit**（事务归调用方，须用短事务，否则长期持规则集行锁）；
> E2.7 需在发布入口惰性调用 `reconcile_stale_publishing_versions`（并在 lifespan 用 `force_all=True`）；
> `undo_resolution` 的候选降级优先用 `finding.candidate_id`；黄金集 `FINDING_STATUSES` 含 `resolved`
> 与 E1.1 七值词表不一致，E2/E6 读取时需映射、E2 收紧 golden schema。

## Task E1.3：旧导入 shadow 写入 SourceArtifact/Run/Candidate

**目标**：不改变旧结果，同时积累 V2 数据用于比较。

**主要文件**：

- Modify: `backend/app/services/rule_document_import_service.py`
- Modify: `backend/app/services/rule_import_service.py`
- Create: `backend/app/services/rule_shadow_adapter.py`
- Create: `tests/test_rule_lifecycle_shadow_write.py`

**实现步骤**：

- [x] 在原始文件提取完成后保存 SourceArtifact hash 和提取元数据。
- [x] 在开关开启时创建 CompilationRun。
- [x] 将旧 `raw_rules + defects + ontology + provenance` 适配为 Candidate/Finding；不改变 live Rule 写入。
- [x] 整批 shadow 写入使用一个事务；失败只标 run failed，不影响旧导入。
- [x] 幂等键为 tenant + rule_set + source hash + compiler config hash。
- [x] 记录旧 live rule 与 candidate 的映射，供差异比较。

**验收**：开关关闭零行为变化；开启后旧导入结果完全一致，V2 可查询且失败可见。

> **完成记录（2026-11-21）**：commit `fcd30fb`。新增 `backend/app/services/rule_shadow_adapter.py`；
> 改 `rule_import_service.py`（7 个观测插入点 + contextvar 传递）、`rule_import_task.py`（构造 shadow 请求）。
> 测试：`tests/test_rule_shadow_adapter.py`（54）+ `tests/test_rule_lifecycle_shadow_write.py`（31）；
> 全量 `pytest tests -q` → 570 passed / 13 skipped（基线 485/13）。
> 独立 Reviewer 首轮判**有条件通过**，阻塞项与 4 项要求**已全部修复**：
> `_AUTO_SHADOW_REQUEST` 哨兵在调用点被塌陷成 `None`，导致文件入口 off 判定可被绕过——
> 在"任务快照 off、执行期开关翻成 shadow"的窗口下会把文件导入写成 `pasted_text` 材料身份（已改为透传哨兵，显式 `None` 不再回读开关）。
> off 对照取证：与"把影子入口全部炸掉"逐字段一致（导入结果 / live Rule / RuleImportRun / SQL 语句多重集），
> 4 张影子表 0 行、零文本请求构造、无 `rule_lifecycle.%` 审计、Neo4j 未被调用。
>
> **对计划的修订（实施中发现，已落地）**：
> 1. **不改 `rule_document_import_service.py`**：生产上传入口是 `routers/graph.py → rule_import_task._run_import_task`，
>    `import_rules_from_document` 全仓无调用方；影子接线放在 `rule_import_task.py`。
> 2. 影子 run 停在 **`resolving`**，**不**获取 `ready_to_publish`（发布准入属 E2.7，影子候选不应可发布）。
> 3. 旧 `ontology` 声明落 `uncertainty / ontology_new_concept / target_kind="ontology"` 的非阻塞 Finding（不新增表、不扩 15 值词表）。
> 4. 影子捕获用 **contextvar** 而非形参传递（`import_rules_from_text` 的调用签名与既有 mock 断言逐字不变）；
>    `_AUTO_SHADOW_REQUEST` 哨兵区分"未提供"与"显式 None=已判定 off"。
> 5. 孤儿缺陷（`rule_index` 指向不存在的规则）与批次级缺陷一起落到 run 级，**绝不静默丢弃**。
> 6. 重试链改为指向**最近一次尝试**（原实现按键查回祖先，呈星形）。
>
> **登记给后续 Task**：
> - **E2.7**：publish 前必须拒绝 shadow artifact 所属 run；`find_candidates_for_live_rule` 届时加 GIN 索引（本任务零迁移）。
> - **口径变化**：`aggregate_events(event_type="import_summary")` 的 `event_count` 不再等于导入次数——影子 run 也发同名事件
>   （`dedup_key=f"shadow:{run_id}"`、counts 前缀 `shadow_*`），零词汇变更。
> - **已知覆盖缺口**：`logical_contradiction / boundary_overlap / redundant` 三类缺陷由 `run_conflict_detection`
>   在影子 finalize **之后**写入 live Rule，因此当前链路拿不到——映射表已防御性覆盖，实际补齐归 E2。
> - `rule_document_import_service.py` 内的哨兵自建分支目前是死代码（无调用方）；若日后复活需重新评估。

## Task E1.4：存量规则回填 legacy v0 版本

**目标**：为现有规则集建立兼容基线，而不是把旧数据伪装成高质量 V2。

**主要文件**：

- Create: `backend/app/migrations/backfill_rule_versions_v0.py`
- Create: `backend/app/services/rule_version_backfill.py`
- Create: `tests/test_rule_version_backfill.py`

**实现步骤**：

- [x] 每个规则集将当前 confirmed+enabled 规则生成 `legacy_v0` RuleSetVersion。
- [x] 尽可能复制完整 `structure/scope/intents/provenance/scenario/tolerance`。
- [x] 无法构成 Canonical AST 的规则标 `legacy_uncompiled=true`，不得伪造主对象和字段。
- [x] 保存来源为 `legacy_backfill`，不改变原 Rule。
- [x] 重复运行不新增版本。

**回滚**：删除仅限尚未被 ReviewTask 引用的 backfill 版本；禁止删除已引用版本。

> **完成记录（2026-11-21）**：commit `6046195`（另含独立缺陷修复 `2cafd05`）。
> 新增 `backend/app/services/rule_version_backfill.py`、`backend/app/migrations/backfill_rule_versions_v0.py`；
> 改 `rule_shadow_adapter.py`（3 个默认值等于旧行为的参数，E1.3 输出逐字节不变）。
> 测试：`tests/test_rule_version_backfill.py`（41）；全量 `pytest tests -q` → 615 passed / 13 skipped（基线 570/13）。
> 独立 Reviewer 结论：**通过**（无阻塞问题；12 项非阻塞建议中 10 项已修复并补用例）。
> 取证：不改原 Rule（`rules`/`rule_sets` 全列含 `updated_at` 逐字段相等，无 `UPDATE rules`）；
> 重复运行不新增版本（版本/成员/修订/身份/材料计数与 id 完全不变）。
>
> **对计划的修订（实施中发现，已落地）**：
> 1. **产出状态是有条件的**：版本一律以 `draft` 插入，**仅当该规则集当前没有 `published` 版本时才发布**；
>    已有 published → 留 draft + `published_version_exists`。**E1.4 永不 supersede 任何版本**（规避部分唯一索引风险，
>    也避免用回填顶掉真实发布）。因此"每个规则集生成 legacy_v0 版本"不等于"每个规则集都有 published 基线"。
> 2. **幂等判据是版本内容哈希**（不是"存在性"）：同内容 → `duplicate_*` 零写入；内容变了默认只报漂移
>    （`content_changed`，可用只读 `evaluate_legacy_drift` 查看），显式 `mode="reconcile"` 才追加下一版。
>    锁内会重算快照摘要，plan 过期则拒建（`plan_stale`）并可重规划——**不会把过期内容写成版本**。
> 3. **不进 `init_db()`**：只提供显式批量入口 + CLI（`python -m app.migrations.backfill_rule_versions_v0`），
>    支持 `--tenant/--rule-set/--limit/--dry-run/--mode`，失败按规则集隔离，CLI 非法参数退出码 2。
> 4. 引用探测用**能力探测 + 如实标注**：`review_tasks.rule_set_version_id` / `graph_projection_id` 今天不存在 ⇒
>    记 `probed=False` 且 `referenced=False`（"未检查到 ≠ 检查通过"），E3.3 加列后自动生效。
>    探测必须走 `db.connection()`（`sa.inspect(db.get_bind())` 会另开连接并与事务内 DDL 自死锁，实测复现）。
> 5. E1.4 **不写 Finding**（`rule_findings.run_id` NOT NULL 且回填没有 CompilationRun）；`Rule.defects` 的 V2 化归 E2。
> 6. 顺带修复 E1.2 的时区缺陷（见 `2cafd05`）：`publishing` 新鲜度改用 DB 侧时钟，
>    原实现用 naive-UTC 减本地墙钟，`stale_minutes=30` 实际约 8h30m 才生效。
>
> **登记给后续 Task**：
> - **E3.3 上线前必须先看 `evaluate_legacy_drift`**：published 的 `legacy_v0` 与旧链路持续写入的 live Rule 会漂移，
>   固定版本会让审查口径与旧链路不同（`review.version_pinned_mode` 仍默认 off，风险不自动生效）。
> - **E1.3 影子 blocking Finding 会挡住回填发布**（`gate_scope="rule_set_only"` 覆盖整个规则集）：这是**有意**的诚实行为，
>   运维可用显式 `--allow-ungated`（留 `publish.ungated` 审计）。若需常规锚点，应先处理/豁免 Findings。
> - **E2.1 校验器只读 `HASHED_AST_FIELDS`**：`metadata.legacy_structure/provenance/...` 是"落库事实的保真副本"，不是 AST。
> - **E2.7 分配 `rule_no` 必须走既有 allocate 路径**，否则新 identity 会撞回填 identity 的 `rule_no`（部分唯一索引）。
> - **消费方必须以 `legacy_uncompiled` 为准**：混合 obligation 的规则 `execution_hint="deterministic"`（继承 E1.3），
>   其 `requirement` 只保真在 `metadata.legacy_structure` 里。
> - 回填删除的拒绝码 `referenced_by_review_task` 也覆盖"被其它版本 `parent_version_id`/`superseded_by_version_id` 引用"，
>   细节在 `details` 里区分；后续可细分 `referenced_by_other_version`。

---

> **Epic E1 完成（2026-11-21）**：退出标准"候选/发布版本可存储和回放"已具备。
> 交付：11 张不可变生命周期表 + DB/ORM 双层不可变性执法（E1.1）；四个状态机、发布门禁、CAS 并发、
> waiver 四要素、审计与统计重算（E1.2）；旧导入 shadow 写入（E1.3）；存量规则 `legacy_v0` 兼容基线（E1.4）。
> 累计提交：`e60a598` `5dfc8d3` `1122333` `2d4668b` `fcd30fb` `f2ecddc` `2cafd05` `6046195`。
> 测试从 Epic 起点 423 passed / 13 skipped 增长到 **615 passed / 13 skipped**。
> 全程零迁移破坏、零既有行为回归，`rules.lifecycle_v2_mode` 仍默认 `off`（新链路只被显式调用或影子运行）。

---

# Epic E2：Rule Compiler V2

## Task E2.1：定义 Canonical Rule AST v2 与领域中立校验器

**目标**：建立唯一结构契约，替代 check_category 分派。

**主要文件**：

- Create: `backend/app/rule_ir/__init__.py`
- Create: `backend/app/rule_ir/schema.py`
- Create: `backend/app/rule_ir/validators.py`
- Create: `backend/app/rule_ir/canonicalize.py`
- Create: `tests/rule_ir/test_schema.py`
- Create: `tests/rule_ir/test_validators.py`

**AST 最低字段**：

```text
schema_version
statement
subject: {object_type, field?, role?}
obligation: compare | require | prohibit | exist | complete | semantic
predicate/operator
object: {object_type?, field?, literal?, role?}
condition[]
exceptions[]
quantifier: one | all | any | at_least
aggregate
currency/unit/tolerance
evidence_requirements[]
intents[]
provenance[]
execution_hint: deterministic | semantic | hybrid
```

**领域中立验证**：

- [x] subject 必须存在。
- [x] 单个原子规则只能有一个主 obligation。
- [x] compare 必须有可比较的两侧，禁止金额与签字等类型不相容比较。
- [x] condition/exception 不得丢失原文来源。
- [x] any/all/at_least 的组合必须由 RuleGroup 表达，不复制为多条无条件强制规则。
- [x] operator 属于通用 registry 或显式 semantic。
- [x] tolerance/currency/unit 类型合法。
- [x] evidence requirement 可映射到 subject/object/condition。
- [x] 所有字段保留 provenance。

**验收**：校验器不包含贸易、报销、客户、单据名称等业务字面量。

> **完成记录（2026-11-21）**：commit `b91965f`。新增纯库 `backend/app/rule_ir/`（5 个文件，**只 import stdlib**）：
> `schema.py`（27 个顶层键契约与词表）、`canonicalize.py`（规范化 + `structural_signature`）、
> `operators.py`（**49 个算子** = 18 基元 + 30 聚合比较 + 1 语义；**13 个抽象值域**与相容矩阵；义务→算子白名单）、
> `validators.py`（**68 个 error 码 + 8 个 warning 码**，`rule_id == 错误码` 可直接当 `Finding.reason_code`）。
> 改 `services/rule_lifecycle_hash.py`：`canonical_json` 与 AST 白名单**搬定义**到 `rule_ir` 后**再导出同一对象**
> （单一规范化实现；搬迁前后既有 AST 的 sha256 逐字节不变，旧实现对照 + 冻结指纹表双重锁定）。
> 测试：`tests/rule_ir/test_schema.py`（25）+ `tests/rule_ir/test_validators.py`（37），两者都有**零 DB 独立脚本入口**；
> 全量 `pytest tests -q` → 677 passed / 13 skipped（基线 615/13）。
> **黄金集硬验收**：20 条 atomic rule 在 compiler 模式 **errors==0**，warning 码恰为
> `{e21_warn_value_type_unknown, e21_warn_evidence_requirement_unmapped}`。
> 独立 Reviewer 结论：**有条件通过**，阻塞项（`evidence_requirements=[]` 静默通过）与 3 项要求已修复并补用例。
>
> **对计划的修订与有意偏离**：
> 1. **`predicate` 不作为并列键**：唯一键是 `operator`，`predicate` 只在 `canonicalize` 里作输入别名折叠、永不落库。
> 2. **`evidence_requirements` 未映射 → warning（不是 error）**（计划第 8 条字面为"必须映射"）。
>    黄金集有 15 处未映射，均为跨对象派生值（如 `invoice.issue_date` + `expense_form.submit_date` → 派生的时长字段）、
>    "字面量选项 ↔ 布尔字段"、以及只出现在 condition 文本里的阈值字段——**确定性代码判不了归属**，属本体层（E2.6）职责。
>    计划书第 8 条因此由"形状/重复为 error + 映射为 warning"承担。
> 3. `quantifier=all` 视为**逐实例全称量词**，不强制 `group_id`（黄金集 `atomic.dg.net_weight_limit` 就是 `all` 且无 group）；
>    `any|at_least` 必须有 group。`or` 允许 `at_least`。
> 4. `subject.doc_type` 作为 `object_type` 的 legacy 别名保留（compiler 模式告警），待 legacy_v0 退场（E8.4）后收紧。
> 5. `provenance` 标为**可选**（计划书"AST 最低字段"未把它列为必填）：可追溯性由**必填、非空、每条可定位**的 `source_refs` + `origin` 合法性承担；
>    字段级 provenance 目前无载体，登记给 E3.1（证据计划需带 `need_id → source_ref` 绑定）。
> 6. legacy 模式用**机械降级**（`e21_x → e21_warn_x`）而非逐条清单，**19 个硬契约码除外**（白名单/版本/subject/侧键/来源可定位/出处/元数据/执行路径/atomic_id）。
>
> **登记给后续 Task 的契约**：
> - **E2.3**：① `validate_batch` 只接受同一 CompilationRun 的**完整批次**（无分页参数，分页会出假冲突）；
>   ② 必须消费 `e21_warn_possible_split_group` 与 `e21_warn_batch_duplicate_structure`（确定性拆分检测对"operator 不同"的情形无效）；
>   ③ **硬契约：compiler 只写 `source_refs[].source|block|text_sha256|artifact_id|run_id|chunk_index`，不得写 `source_key`**；
>   ④ `mode` 一律显式传 `"compiler"`。
> - **E2.5**：可直接复用 `structural_signature`（不含 statement/atomic_id/source_refs/provenance，已由黄金集 duplicate/conflict 对锁定）。
> - **E2.7**：`legacy_uncompiled=True` 或 `mode=="legacy"` ⇒ `requires_recompile=True` 应作为**发布门**；
>   RuleGroup 成员/逻辑一致性核对仍需 E2.7 自己做（`validate_batch` 只查同 `group_id` 不同 `group_kind` 的冲突）。
> - **E3.1**：必须把 `e21_warn_evidence_requirement_unmapped` 落成 `evidence_plan_unresolved` Finding（第 8 条的登记义务）。
> - `rule_lifecycle_hash.py` 对 5 个私有名的再导出保留到 E2.3 之后清理。

## Task E2.2：实现文档级 Clause Map 与来源覆盖门

**目标**：解决 2000 字符独立 chunk 导致的跨段丢失和无法证明完整覆盖。

**主要文件**：

- Create: `backend/app/services/rule_clause_mapper.py`
- Create: `backend/app/schemas/rule_clause.py`
- Create: `tests/test_rule_clause_mapper.py`

**实现步骤**：

- [x] 将提取结果统一成 `SourceBlock(id,page/sheet,row,text,parent,order)`。
- [x] 第一次 LLM 只做 block 分类：rule_candidate/context/non_rule/definition/example。
- [x] 建立 clause → source blocks 多对多映射，允许跨 block 条款。
- [x] 每个 source block 必须有最终去向；未覆盖生成 `source_uncovered` Finding。
- [x] 定义来源覆盖率，目标发布门为 100%。
- [x] PDF 表格与页面文本重复时按位置/文本/hash 形成 duplicate source block，不直接静默丢弃。
- [x] 测试跨页、跨 chunk、合并单元格、重复表格、非规则说明。

> **完成记录（2026-11-21）**：commit `bc6918c`。
> 新增 `backend/app/services/rule_source_blocks.py`（确定性：建块/重复判定/去向/覆盖率/门/Finding 工厂）、
> `backend/app/schemas/rule_clause.py`（契约与词表唯一真源）、`backend/app/services/rule_clause_mapper.py`（两次 LLM：分类 + 条款切分映射）；
> 改 `rule_document_import_service.py`（**只新增** `extract_block_material` 一族，+510/−0）、
> `prompt_templates.py`（+58/−0，4 个租户可覆盖模板）。
> 测试：`tests/test_rule_clause_mapper.py`（46，零 DB 独立脚本入口）；全量 `pytest tests -q` → 723 passed / 13 skipped（基线 677/13）。
> **黄金集锚点**（独立复现）：xlsx **12/12** 块与 4 个 md 文档的 `locator`+`text_sha256` **逐个命中** manifest；
> 既有提取输出经 12 份文档双跑取证**逐字节不变**（`git diff` 0 deletions）。
> 独立 Reviewer 结论：**有条件通过**（代码无阻塞缺陷），6 项修复 + 1 项裁决收敛已全部落地。
>
> **关键设计**：
> 1. **chunk 是 block 序列的派生视图，不再是事实源**；`chunk_index` 只在调用方传入旧 chunks 时按块文本精确子串定位，找不到填 `None`（绝不猜）。
> 2. **块身份**：`id=f"b{order}"`、`source` = artifact 的 `content_hash`；AST 引用只写 `source|block|text_sha256|chunk_index`，
>    `page/sheet/row` 不进 ref（E2.1 硬契约），定位明细留在 `SourceBlock.locator`。
> 3. **LLM 漏项 ≠ 没有内容**：分类只给 5 类，`uncovered` 由引擎判定；漏项/非法 JSON/超时会降级并保留**全部**块，
>    未覆盖一律产 blocking `source_uncovered`（原因码 `source_block_uncovered` / `source_block_unmatched`）。
> 4. **重复块**按 canonical `text_sha256` 判定（位置/bbox 只作证据），`duplicate_of` 指向顺序最靠前者，
>    **仍计入 `blocks_total`**（不静默丢弃）；分类与去向**以组为单位**跟随源头。
> 5. **覆盖率口径逐字复刻黄金集** `compute_source_coverage`（分母是块数、`duplicate_of` 传递覆盖、`total==0→1.0`、`target_ratio=1.0` 特例）；
>    门新增 `run_failed` 前置（LLM/提取失败一律不放行）。
> 6. **四态**：`off` → `skipped`（零读文件/零 LLM/零写入/零 Finding）；`shadow` 与 `on` 行为一致但 `mode` 不同；裸 `canary` 按 shadow + warning。
>    模式只从任务启动时捕获的 `flags_snapshot` 读（有 AST 守卫禁止直读设置）。
>
> **顺带修正的既有缺陷**：旧提取器会把 xlsx 子表头行（r3）当成规则数据行（每张表多一行），
> 经"先剔合并横幅行、再重算表头带"在**新路径**修正（数据行 4-11 / 4-7，与黄金集一致）。
> **未回灌旧提取器**（那会改 `source_rows` 语义，属行为变化，登记为独立事项）。
>
> **对黄金集的收敛（Lead 裁决）**：`tests/golden/manifest.yaml` 的 `source_uncovered` 统一为
> `blocking: true` + `reason_code: source_block_uncovered`，并注明 `target_ratio=0.9` **只用于 shadow/数值门**，
> 发布仍需 **100% 覆盖且无 open blocking Finding**（否则 E2.7 的两条不变量会互相矛盾）。
>
> **登记给后续 Task**：
> - **E2.3**：① 接线点两处（`rule_import_task._run_import_task` 提取之后；`import_rules_with_skills` 透传旧 chunks）；
>   ② **`gate_passed` 必须与 `status == "ok"` 合取**（不能只看 `gate_passed`）；
>   ③ 把 `source_blocks` / `source_blocks_covered` 加进 `RUN_STATS_KEYS`（当前会被 `recompute_run_stats` 整字典覆盖）；
>   ④ 让 `rule_shadow_adapter.map_source_coverage` 委托 E2.2 实现（`target_ref` 从 3 段改为 2 段，影子 fingerprint 会重建，live 零副作用）。
> - **E2.7**：覆盖门事实源 = 该 run **无 open blocking `source_uncovered` Finding**（`ix_rule_findings_open_blocking` 直查）；数值视图为上一条的补充。
> - **E5**：真实 PDF 的块级 locator/bbox 端到端验收（黄金集规则文档无 PDF 锚点，本轮只有假 page 单测）。

## Task E2.3：实现 Parser → Atomic Splitter → Critic → Self Repair 编排

**目标**：把一次 LLM 生成升级为可验证多轮编译。

**主要文件**：

- Create: `backend/app/services/rule_compiler.py`
- Create: `backend/app/services/rule_compiler_prompts.py`
- Create: `backend/app/services/rule_compiler_stages.py`
- Create: `tests/test_rule_compiler_orchestration.py`
- Create: `tests/test_rule_compiler_failures.py`

**阶段契约**：

1. Parser：clauses → 初始 AST；
2. Atomic Splitter：一个独立判定一条，组合关系建 RuleGroup；
3. Critic：检查语义保真、原子性、主对象、条件、例外、来源；
4. Deterministic Validator：执行 E2.1 校验；
5. Self Repair：携带错误码修复，最多配置次数；
6. 不通过时生成 Finding，不得自动发布。

**实现要求**：

- [x] 每阶段输入/输出持久化到 CompilationRun stage records，便于复现。
- [x] prompt/model/version/temperature/max_tokens 全部快照。
- [x] LLM 失败、JSON 异常、输出缺项要区分原因码。
- [x] 置信度不采用单次模型自评分；综合 critic agreement、校验通过、来源覆盖、稳定性形成 calibrated score。
- [x] 相同请求可幂等重试。
- [x] 不保存隐藏思维链；只保存结构化缺陷、证据引用和简短 rationale。

**测试**：LLM stub 覆盖首次通过、自修复成功、重试耗尽、部分 clause 失败、组合规则。

> **完成记录（2026-11-21）**：commit `746284e`（数据层）、`21c050f`（编译器）、`6638945`（数据安全闸门）。
> 新增 `services/rule_compiler_stages.py`（契约与纯函数）、`rule_compiler_prompts.py`（8 个租户可覆盖模板）、
> `rule_compiler.py`（编排）、第 12 张表 `rule_compilation_stages`（追加型/不可 UPDATE）。
> 测试：`tests/test_rule_compiler_orchestration.py`（52）+ `tests/test_rule_compiler_failures.py`（25）；
> 全量 `pytest tests -q` → 807 passed / 13 skipped（基线 723/13）。
> 独立 Reviewer 结论：**未发现阻塞问题**（六阶段留痕、永不发布、confidence 公式与五条停止判据均经独立复现）。
>
> **关键设计**：
> 1. **stage records 单独成表**（不是 JSONB 列）：逐阶段独立行才能按 (run,stage,attempt) 查询与幂等，
>    每阶段独立小事务落库（JSONB 做不到"部分写入"），并复用 E1.1 现成的不可变守卫函数（函数数不变，触发器 7→8）。
> 2. **calibrated confidence**：`v`=校验通过、`a`=critic 一致度、`c`=来源覆盖、`s`=1/修复代数，
>    权重 `{a .30, v .30, c .25, s .15}`；**缺失分量权重重归一，且 critic 缺失时硬上限 0.60**
>    （"critic 死了"绝不能变成自动通过）。写入 `canonical_ast.metadata`（UNHASHED ⇒ **不影响 fingerprint**）。
>    `stability` 定义为 `1/attempts`，**不是**跨运行 AST 一致性（后者需第二次全量 LLM，登记 E7 离线评测）。
> 3. **自修复五条停止判据**：收敛 / 无进展（错误码集合未严格缩小）/ 回环（`structural_signature` 命中已见集合）/
>    预算耗尽 / LLM 失败。**细分原因码只进 stage record 与 Finding**，`transition_candidate` 只用状态机允许的码。
> 4. **四段 LLM 响应模型全 `extra="forbid"`**：未知键 ⇒ 降级为 `llm_output_invalid`，**结构上不可能落库**；
>    落库前再跑 JSONB 键黑名单兜底（审查者全库 56 个 JSONB 列扫描 canary 零命中）。
> 5. **E2.3 不接线**（接线归 E2.7）：`off` 时零读文件/零 LLM/零写入/零 Finding；run 终态最多 `resolving`，
>    **永不调用** `evaluate_publish_gate` / `mark_ready_to_publish` / `create_draft_version`（有源码扫描断言）。
>
> **⚠️ 实施期间发生的数据事故（必须记录）**：某次**独立脚本入口**（`python tests/test_rule_compiler_orchestration.py`）
> 只导出了 `PG_PASSWORD` 而没有 `DATABASE_URL`，`app.config.Settings` 回落到 `backend/.env` 的 `PG_DB=doc_review`（本地开发库），
> 模块级夹具执行 `DROP SCHEMA public CASCADE` + `init_db`，**抹掉了本地开发库的全部业务数据**（无基备，不可恢复）。
> 处置：① 新增 `tests/db_safety.py` 两层防护——`bind_test_database()`（在任何 `app.*` 导入前把 `TEST_DATABASE_URL` 映射为
> `DATABASE_URL`，缺省时按约定拼 `*_test` DSN）与 `require_test_database(engine)`（**每一处 `DROP SCHEMA` 之前**拒绝非 `_test` 库，
> pytest 下 skip、独立脚本下退出码 2）；② 接线到全部四处测试重建点；③ **`init_db()` 的 `DB_RESET_ON_STARTUP=true` 分支补同口径闸门**
> （这是审查者发现的第 5 处、原本无守卫的重建点）；④ 两处全库计数断言按租户收窄，避免共享库时误伤。
> **残留影响**：`doc_review` 现为"刚 init_db"的干净态（36 表 / 27 行种子）；
> Neo4j **未被动过**（329 个 `RuleEntity` / 785 条关系 / 112 个不同 rule_id，但只是 11-20 14:21 的快照）；
> `backend/uploads/` 仍有原始文档（含中文原名，如 `恒炜烨：出口代理协议 正本.pdf`），另有测试写入的 102 个占位文件（需清理）。
> 恢复路径建议：上传件重新导入 + LLM 重跑编译，并与 Neo4j 既有图交叉校验；**同时先给开发库做基备并开启归档**。
>
> **登记给 E2.7 的接线清单**：① 接线点两处（`rule_import_task._run_import_task` 提取之后；`import_rules_with_skills`）；
> ② **发布只认叶子候选**（自修复链末端，`parent_candidate_id` 无子者），父候选停在 `self_repairing`；
> ③ `RUN_STATS_KEYS` 增 `source_blocks`/`source_blocks_covered`；④ `rule_shadow_adapter.map_source_coverage` 委托 E2.2；
> ⑤ 清理 `rule_lifecycle_hash` 的 5 个私有再导出；⑥ 门禁必须与 `status == "ok"` 合取。

## Task E2.4：执行 Skill validations 并把人工 Skill 降级为兼容输入

**目标**：修复 validations 编译但不执行，同时停止把人工 Skill 当新场景主要扩展手段。

**主要文件**：

- Modify: `backend/app/services/rule_parse_engine.py`
- Create: `backend/app/services/rule_validation_engine.py`
- Modify: `backend/app/services/rule_compiler.py`
- Create: `tests/test_rule_validation_engine.py`

**实现步骤**：

- [x] 将现有 validations 转成安全的声明式验证，不执行任意代码/表达式。
- [x] validation 失败生成 Finding，而不是只改 confidence。
- [x] 通用验证迁入领域中立 validator；场景包只作为迁移期上下文。
- [x] 记录哪些候选依赖人工 Skill/mapping/default，形成 legacy dependency 指标。
- [x] 禁止新增人工 `field_mappings/term_normalization/regex`；新知识必须走 ontology/correction 数据。

**退出条件**：存量 Skill 兼容，但新场景黄金集不依赖新增 YAML 或人工 Skill。

> **完成记录（2026-11-22）**：commit `0b318aa`。
> 新增 `backend/app/services/rule_validation_engine.py`、`tests/test_rule_validation_engine.py`（76）、
> `tests/golden/legacy_skill_baseline.json`；改 `rule_parse_engine.py` / `rule_import_service.py` /
> `rule_compiler.py` / `rule_compiler_stages.py` / `rule_parse_skill_service.py` / `refactor_metrics.py`
> / 两个内置 skill YAML + 其文档镜像。
> 全量 `pytest tests -q` → 883 passed / 13 skipped（基线 807/13）。
> 独立 Reviewer 结论：**有条件通过**（生产代码无阻塞缺陷），1 项"报告结论错误"阻塞 + 4 项一并修已全部处理。
>
> **现状取证（"编译但不执行"的确切路径）**：`_merge_content` 把 validations 读成 `ValidationRule` 落 `RuleParseDirective`，
> 消费者只有 `compile_directive_with_skills` 的**日志计数**与 `directive_to_content` 的**镜像回写**；
> 旧导入链路只消费 directive 的 4 个能力；**全仓没有 `apply_validations`**；新编译链路不构造 directive。
> ⇒ 要补的是"执行器 + 出口（Finding）+ 度量"，不是修一个坏调用。
>
> **关键设计**：
> 1. **声明式 DSL，零 schema 变更**：`check` 是既有 `validations[]` 条目里的新增可选子键；
>    14 个全域可终止谓词；路径 `$` + `.name`/`[int]`（禁通配/`..`/切片/负下标）；手写扫描器（**不 import `re`**）；
>    三层预算超限即 `unsupported`（**绝不截断后静默执行**）；空值定义为不存在；求值器**不抛异常**。
> 2. **DSL 不提供正则算子**：6 条存量无一需要；regex 属红线 1/3（人手维护）+ ReDoS 无法在 stdlib 内可靠超时。
> 3. **三套校验的边界**：E2.1 判 **AST 结构**合法性（不读 Skill/场景数据）；E2.4 判**规则/字段值层面**的语义约束
>    （数据声明 + 领域中立谓词求值）；**不存在第三套**。`check` 不落在 AST 形状时必须给
>    `superseded_by`（真实存在的 `e21_*`，并有"该码在该样例上真报 error"的可执行证明）或 `deferred_to`。
> 4. **Finding 出口复用** E2.3 的 `findings_from_validator_report`（只扩 8 行映射表），不新增工厂；
>    `discriminator` 扩为 `f"{reason_code}:{check_id}"`，让同一候选的两条不同 check **各自成条** Finding；
>    plan 级 `unsupported` **固定 warning 非阻塞**（改阻塞会打断存量租户）。confidence 是既有分量自然下降的副产物。
> 5. **legacy dependency 指标**：**绝不写 `run.stats`**（`recompute_run_stats` 整字典覆盖）、**绝不扩 `RUN_STATS_KEYS`**、
>    **不新增 `REASON_CODES`/`EVENT_TYPES`**。8 个计数键落 `validator` 阶段行 payload 与**既有** `import_summary` 事件。
> 6. **集成不新增 stage**（仍在既有 `validator` 阶段内）：新增 stage 要复制决策/修复输入/置信度/收敛四条接线，
>    且批级部分唯一索引不允许同 stage 同 attempt 第二条批级行。约束经 `CompileRequest.validation_specs` 传入
>    （**编译器内不读 DB**，快照冻结）；引擎异常只降级（`field_validation.status="degraded"`）**绝不改 run 终态**；
>    `COMPILER_IDEMPOTENCY_VERSION` **1→2**（算法变必升版，与 `PLAN_DIGEST_VERSION` 互为交叉引用）。
>
> **6 条存量 validation 的迁移结果**：`amount_percent ∈ 0-100`、`weight_kg ≥ 0`、`time_days ≥ 0` → **active（带 `check`）**；
> `quantity ≥ 0` → **retired**（旧链路 tolerance 白名单只留 4 键，`quantity` 永不落库；并登记"显式负值不再拦截"的等价缺口，`deferred_to: E2.6`）；
> `check_category` 闭集 → **retired**（与开放词表冲突，`deferred_to: E2.6`）；`rule_text` 须含比较关系 → **retired**
> （`superseded_by: e21_operator_missing`）。合计 **3 active / 3 retired / NL 未迁移 0 条**。
>
> **四层守卫（禁止新增人工条目，机制保证而非自觉）**：
> G1 文件级五项计数 ≤ 基线（冻结自 `f917341`）；G2 植入 +1 mapping / +1 regex / +1 NL validation **必须报违规**（有牙齿）；
> G3 DB 内置行与 YAML 同口径；**G4 写路径单调不增**——新增 `field_mappings`/`term_normalization`/`text_preprocessing`
> 条目 ⇒ `ValueError`（HTTP 400），而纯删除/子集/仅改 `prompt_instructions`/`validations`（含 `check`）/补 step 描述 ⇒ 放行。
> **不需要时间戳**：判据是"相对上一版单调不增"。
>
> **内置包 6 条迁移是一次性等价迁移**（红线 3 的合规声明）：**无新增判定知识**，逐条等价性有 30/30 样例证明
> （数值区间用独立 oracle；非数值/bool 的拒绝是本次**新定义**，已在用例中分别断言），
> 且其后所有新增被 G1/G4 冻结。
>
> **登记给后续 Task**：
> - **E2.7**：① `load_validation_plan → CompileRequest.validation_specs` 的生产接线；
>   ② **统一错误语义**——`load_validation_plan` 对停用/不存在的 `skill_ids` **静默跳过**，而旧导入链路 `raise ValueError`，
>   接线后会出现"导入报错、编译快照静默少校验"；③ `field_validation.status` 纳入发布前可查项。
> - **E2.6 / E7**：租户侧 NL validations 的自动转换工具（本轮"只测不执行"：指标 + 非阻塞 warning 驱动）；
>   以及 `quantity` / `check_category` 两条等价缺口的收口。
> - **E8.2**：把 `defaults` 纳入单调不增硬闸门（本轮只进指标）。
> - **注意**：内置 3 条 active 带 `applies_to: [legacy_rule]` 是**有意设计**（规范侧同名约束归 E2.1），
>   因此"规范形态零 e24"是**结构必然**、不能当作"规范侧字段校验可用"的证据（后者由 I 组用例正面证明）。

## Task E2.5：实现语义去重与冲突候选检索

**目标**：替代字符 Jaccard 和仅按 doc_type 分组的漏检方式。

**主要文件**：

- Create: `backend/app/services/rule_semantic_index.py`
- Create: `backend/app/services/rule_dedup_v2.py`
- Modify: `backend/app/services/rule_conflict_detector.py`
- Create: `tests/test_rule_semantic_dedup.py`
- Create: `tests/test_rule_conflict_v2.py`

**实现步骤**：

- [x] 先按 AST subject/predicate/object/condition/exception 建结构索引。
- [x] 再用语义向量/LLM 找候选，不做全量两两比较。
- [x] LLM 只裁决候选对：duplicate/overlap/conflict/distinct。
- [x] 跨 scope 但可能同时适用的规则必须能成为候选。
- [x] 未限定 scope 规则与具体对象规则必须有检查路径。
- [x] 超限不能静默截断；必须分页/分层检测并在 incomplete 时阻止发布。
- [x] 重复规则不立即物理合并；生成 proposal 和影响分析。

**验收**：黄金集中同句式异字段不误合并；跨分组冲突可检出；检测失败不会清旧 Finding。

> **完成记录（2026-11-22）**：commit `07ce935`。
> 新增 `rule_semantic_index.py`、`rule_dedup_v2.py`、`tests/test_rule_semantic_dedup.py`（32）、`tests/test_rule_conflict_v2.py`（25）；
> 改 `rule_compiler.py`（新阶段）、`rule_compiler_stages.py`、`rule_compiler_prompts.py`、`prompt_templates.py`、
> `settings_service.py`、`rule_lifecycle_service.py`（发布门）、`rule_conflict_detector.py`、`rule_import_service.py`。
> 全量 `pytest tests -q` → 940 passed / 13 skipped（基线 883/13）。
> 独立 Reviewer 首轮判 **不通过**（4 项阻塞，其中两项正是本任务要消灭的静默截断），**已全部修复**。
>
> **现状取证（旧方式的三条真实缺陷）**：
> ① `terms_30_a` vs `terms_45` 字符 Jaccard **实测 0.8182 ≥ 0.75** 且 `_structure_signature` 不含 literal
>    ⇒ **导入期被物理合并**，黄金集那条冲突永远检不出；
> ② 跨 scope 但可能同时适用的两条落入两个**单成员组** ⇒ `len(rules)<2` 早退、**零 LLM 调用**；
> ③ 未限定 scope 与具体对象规则分属两组、**互不比对**；另旧链路"先 clear（含 commit）再 write"，
>    两次提交之间崩溃 = 旧冲突已删、新冲突未写。
>
> **关键设计**：
> 1. **7 层结构索引**（`signature` / `side_field` / **`cross_side_field`** / `clause` / **`object_type` 兜底** /
>    `operator_object_type` / `literal_set`），键全部从 AST 事实拼出，**零业务字面量、零别名表**。
>    桶内配对 + 全局去重 + 稳定排序 + 词面粗排 ⇒ 黄金集 20 条规则 **190 → 30 对**；n 增长线性（实测 n=100/200/2000 → 50/100/1000）。
> 2. **LLM 只裁决候选对**（四值闭集）；**确定性层优先**（结构签名相同 ⇒ duplicate；同 `(object_type,field)` 阈值不同 ⇒ conflict；
>    同字面量集异 `group_kind` ⇒ overlap）⇒ LLM 不是唯一质量门。**漏项/失败/非法 JSON 一律 `undecided` + blocking**，绝不冒充 `distinct`。
> 3. **超限绝不静默截断**：弃置一律结构化记账（`truncated_layers`/`bucket_overflow`/`bucket_split`/`collection_capped`/`dropped_layers`）
>    ⇒ `incomplete`；`incomplete` 三处表达 + 发布门**独立**查询（**即使 Finding 被 resolve，stage 行仍阻止发布**）。
> 4. **检测失败不清旧 Finding**：只 upsert 不 delete、**只为实际裁决过的对产 Finding**（"没写"在结构上不能关闭旧 Finding）、
>    每页独立小事务；源码扫描锁定新模块内无 `delete(`/`.status =`/`clear_`。
> 5. **不物理合并**：E2.5 只出 Finding + `proposal(reject + merge_plan)` + `impact`(15 字段)；真正的合并归 E2.7；
>    E6.2 靠 `cluster_key` 做"整簇一次决策"。**零迁移**（`stage`/`type`/`proposals` 均无 CHECK）。
> 6. `COMPILER_IDEMPOTENCY_VERSION` **2→3**；候选对预算与单批对数为 KNOB（进 config hash），桶度 200 为结构常量。
>
> **审查修掉的 4 项阻塞（都是真实缺陷）**：
> ① **分页循环被载荷上限截断**，整页候选对被丢弃且报 `incomplete=false`（默认配置即触发，16 候选只裁决 80/120）——已改为载荷只截明细、裁决不截断；
> ② **次级键切分丢弃跨子桶配对且不上报**，候选集在 n=200/201 处**断崖归零**（19900 → 0）却报 complete——已改为整桶优先 + 丢弃精确记账 + `incomplete`；
> ③ **发布门 stage 查询不是 run 作用域**，一条历史 incomplete 行**永久毒化整个规则集**——已改为按 run 限定 + 最新 run supersede；
> ④ 独立入口缺 DSN 时**退出码 0**（应 2）——已修。
> 另修 3 项削弱守卫的问题：键帽静默丢层（7 层对典型规则原本只生效 4–5 层）、**FakeLLM 默认答 `distinct`**
> （恰好掩盖了 ①，已改为默认 `None` ⇒ undecided + incomplete）、粗排守卫断言无牙。
>
> **对计划的偏离（已登记）**：`literal_set` 按**逐元素**成键；空条件/空例外**不产键**（否则退化成全表两两）；
> 预算封顶按 `(层优先级, 词面分 desc, ref)` 保留；legacy 路径"结构相同**且**原文相同"才判确定性重复；
> `duplicate`/info 行可达性收敛（结构签名相同优先 ⇒ `redundant`/warning，与黄金集逐字段一致）。
>
> **登记给后续 Task**：
> - **E2.7**：① `ConflictDetectionResponse` 补字段——服务层已返回 `mode/incomplete_reasons/truncated_layers/bucket_overflow/pairs_total/…`，
>   但 API 层按 pydantic 默认忽略多余键，**结构化原因码在 API 侧尚不可读**；② 跨 run / 已发布规则比对（`CompileRequest.existing_rules` 快照）。
> - **切换 runbook（重要）**：默认 `off` 下旧行为逐字节不变，**因此黄金集那条"30 天 vs 45 天"冲突在默认档依然检不出**——
>   该验收**仅在 live 档成立**，需靠 E2.7/E8 切流。live 档还会把"判为重复"的对写成 `redundant` 缺陷并按既有语义把规则打成
>   `pending/enabled=false`，**切换前必须先跑 shadow 观测 `pairs_total` 分布与 `dedup_*` incomplete 比例**
>   （默认 600 对预算对 >60 条规则的规则集大概率 incomplete——宁可挡住发布也不漏检），再决定 KNOB。
> - **E2.6**：`ontology_gap` 作为本体缺口证据（E2.5 不自建别名表）。

## Task E2.6：实现本体自动解析、负知识与 provisional 状态

**目标**：新文档类型/检查意图/字段不再一律逐条 pending_review。

**主要文件**：

- Create: `backend/app/models/ontology_candidate.py`
- Create: `backend/app/services/ontology_resolver.py`
- Modify: `backend/app/services/check_intent_service.py`
- Modify: `backend/app/services/doc_normalizer.py`
- Create: `tests/test_ontology_resolver.py`

**状态**：

```text
observed → matched_existing(auto alias)
observed → provisional_active → active
observed → escalated_collision → merged | new | rejected_tombstone
```

**实现步骤**：

- [x] 候选召回结合名称、描述、来源上下文、字段邻域和历史负知识。
- [x] 唯一高置信且无冲突时自动匹配并沉淀 alias。
- [x] 新概念可 provisional_active，不阻塞规则编译；高风险执行前仍需验证门。
- [x] 多候选接近或覆盖冲突时生成 Finding。
- [x] reject 保留 tombstone、来源和理由，防止同类再次升级。
- [x] 人工不可直接维护全局别名表；人工选择写成 Resolution，由服务生成数据变更。

> **完成记录（2026-11-22）**：commit `9e1b7e5`（数据层）、`e2ba7f4`（核心）、`02bfe79`（入口收口）、`1772249`（前端）。
> 新增第 13 张表 `ontology_candidates`、`services/ontology_resolver.py`、`routers/ontology_candidates.py`、`migrations/ontology_candidates_v1.py`；
> 改 `rule_compiler*.py` / `prompt_templates.py` / `settings_service.py` / `check_intent_service.py` / `doc_normalizer.py` /
> `field_binding_service.py` / `rule_import_service.py` / `review_judge.py` / `routers/{doc_types,check_intents}.py` / `constants.py` + 前端两页。
> 测试：`tests/test_ontology_resolver.py`（47）+ `tests/test_ontology_resolution_api.py`（8）+ 前端 111；
> 全量 `pytest tests -q` → 997 passed / 14 skipped（基线 940/13）。
> 独立 Reviewer 首轮判 **有条件通过**，4 项阻塞 + 6 项非阻塞**已全部修复**。
>
> **现状取证（真实规模）**：`DOC_TYPE_ALIASES` **2 类型/5 别名**、`FIELD_ALIASES` **3 类型/14 条**（S3 基线逐字冻结）；
> 新意图在 `resolve_or_register` 未命中即 `pending_review`（开关 `rules.auto_confirm_new_check_intents` 默认 False）；
> 新文档类型在 `rule_import_service.py:1793` 与 `routers/doc_types.py:542` 硬编码 `pending_review`；
> `promote_bindings` 原本**直接**写 `dt.field_aliases`（无 provenance / 无 Resolution / 无撤销）。
>
> **关键设计**：
> 1. **五维领域中立召回**（name 0.34 / neighborhood 0.24 / context 0.18 / description 0.14 / pedigree 0.10），
>    缺维权重重归一，`basis=partial`（<3 维）硬上限 0.80；`fold_name` 是唯一归一源，解析器零业务字面量与 CJK 常量。
> 2. **负知识三档**：精确 tombstone **硬过滤**（不建不升级、只 `tombstone_hits+1`）；目标被 tombstone 从候选剔除；
>    同族（fold ≥0.8）**软降权 ×0.60 且禁自动匹配但不硬过滤**——避免把合法新概念静默丢掉；`hits≥3` 发**非阻塞**提醒防永久静音。
> 3. **唯一别名写入器 + 写路径闸门**：新增必须 `authorized`、**删除一律放行**；自动匹配**只写别名、绝不合并/删除概念**，可撤销。
> 4. **新阶段 `ontology_resolution`**（`semantic_dedup` 之后、`finding` 之前）：只裁决歧义带，**零歧义 ⇒ 零 LLM 调用**；
>    LLM 失败/漏答一律 blocking，**绝不冒充 matched_existing 或 novel**；零 refs 也写 `skipped` 行；截断产 run 级 blocking `ontology_scan_truncated`。
> 5. **裁决出口闭环**：新增 `ontology-candidates` 的 list/detail/resolution（`undo`/`provide_term`/`reject`），
>    服务层同步 E1.2 `resolve_finding`——**这是"人工不可直接维护别名表"红线成立的前提：拆旧入口的同时必须建新入口**。
> 6. 四个 KNOB（`ontology.auto_match_threshold=0.86` 等）进编译配置哈希 ⇒ `COMPILER_IDEMPOTENCY_VERSION` **3→4**；
>    两个新提示词 key ⇒ `COMPILER_PROMPT_KEYS` 10→12；**未新增 mode key**（仍 10 个）。
>
> **审查修掉的 4 项阻塞（都是真实缺陷）**：
> ① `kind="field"` 的 registry 查不到 `("field",…)` ⇒ 自动匹配**永远写不进别名**、新类型字段清单全暗（静默丢知识）；
> ② 新检查意图"不再 pending_review"是**死代码**（无生产调用方传 mode，编译器也不观测 check_intent）；
> ③ `detect-from-rules` 的 live 分支**从不 `commit`**（只 `close()` ⇒ 回滚，却返回"已发现新类型"）；
> ④ 裁决后半段**生产不可达**（无 resolution 路由、undo 函数零调用方、`status="new"` 无赋值点）。
> 非阻塞 6 项一并修：截断补 run 级 blocking Finding、`ontology_gap` 接线、三道守卫补强并**如实声明边界**、
> `promote_bindings` 授权改由服务推导且非 live 不写、测试弱断言、新类型字段沉淀路径。
>
> **偏离与边界（如实登记）**：
> - 4 个 API DTO 去掉别名字段并 `extra="forbid"` ⇒ **旧客户端带别名字段会 422**（发布说明必须写清）。
> - `ontology_candidates` 的 `first_run_id/last_run_id/resolution_id` **不加外键**：加单列 FK 会让 E1.1 的
>   "逆依赖序 drop 生命周期表再重建"报 `DependentObjectsStillExist`（已实测）；孤儿引用清理登记 **E8**。
> - **"shadow 零知识资产写入"的适用范围**：仅对**编译器 ontology 阶段**与 `promote_bindings(mode≠live)` 成立；
>   旧链路的意图/类型 `pending_review` 登记在 off/shadow 仍会发生（E1 兼容行为），切流归 **E8.3**。
> - **组合语义**：本体写入只看编译器模式，因此 `parser_v2_mode=on` + `lifecycle_v2_mode=off` 时**仍会写 live 注册表**——
>   切换 runbook 必须两个开关同进同出。
> - 守卫（S1 赋值点/AST、S2 请求体 schema、S3 constants 别名规模+摘要）是**回归探针而非完备防线**，
>   抓不到动态属性名/`__dict__` 反射/ORM 事件/动态 `create_model`（已在源码 docstring 逐条写明）。
>
> **登记给后续 Task**：`ontology_publish_blockers_for_run` 的**发布门接线**归 **E2.7**（本轮只提供函数，未改 `evaluate_publish_gate`）；
> 本体候选的**前端治理卡片**归 **E6.3**；E5 证据型晋升；E8.2 迁移两张遗留别名表数据；E8 清理无 FK 的孤儿引用。

## Task E2.7：实现原子发布服务与版本 API

**目标**：完整候选批次一次性发布，禁止逐条 commit live rules。

**主要文件**：

- Create: `backend/app/services/rule_publish_service.py`
- Create: `backend/app/routers/rule_versions.py`
- Modify: `backend/app/main.py`
- Create: `tests/test_rule_publish.py`
- Create: `tests/tenant/test_rule_version_isolation.py`

**API 建议**：

- `POST /api/rule-sets/{id}/compilations`
- `GET /api/rule-compilations/{run_id}`
- `GET /api/rule-compilations/{run_id}/findings`
- `POST /api/rule-findings/{finding_id}/resolve`
- `POST /api/rule-compilations/{run_id}/revalidate`
- `POST /api/rule-compilations/{run_id}/publish`
- `GET /api/rule-sets/{id}/versions`
- `GET /api/rule-set-versions/{version_id}`
- `GET /api/rule-set-versions/{a}/diff/{b}`

**发布不变量**：

- source coverage 100%；
- 无 open blocking Finding；
- 每条规则通过 AST 校验；
- 每个 ontology ref 已解决或安全 provisional；
- 每条规则有 execution route：deterministic/semantic/hybrid；
- 发布事务创建 RuleRevision、RuleSetVersion、items、完整快照与 hash；
- 任一失败整体回滚；
- 发布后兼容投影到现有 Rule 表，但投影不可反向成为事实源。

> **完成记录（2026-11-22）**：commit `e3e325f`（C1–C2 门禁与接线）、`6a31f4f`（C3 投影）、`a3c1807`（C4–C6 发布服务/API/接线）。
> 新增 `services/rule_publish_service.py`、`schemas/rule_publish.py`、`routers/rule_versions.py`（9 端点）、
> `services/rule_projection.py`、`migrations/rule_publish_v1.py`（2 个幂等索引，**`Rule` 表零列变更**）；
> 改 `rule_lifecycle_service.py`、`rule_validation_engine.py`、`rule_compiler.py`、`rule_compiler_stages.py`、
> `rule_conflict_detector.py`、`schemas/rule.py`、`rule_shadow_adapter.py`、`rule_version_backfill.py`、
> `rule_import_task.py`、`rule_import_service.py`、`main.py`、`database.py`。
> 测试：`tests/test_rule_publish.py`（72）+ `tests/tenant/test_rule_version_isolation.py`（11）+ `tests/test_rule_projection.py`（17）；
> 全量 `pytest tests -q` → **1105 passed / 14 skipped**（E2.7 前 997/14）。
> 独立 Reviewer 结论：**有条件通过**（八条不变量、事务边界、投影不可反向、9 端点、四态开关、C6 接线**功能判定全部通过**且被独立复现）；
> 2 项阻塞为测试卫生问题，已修。
>
> **关键设计**：
> 1. **事务边界**：一次请求＝一个事务；服务层只 `flush`、**零 commit**（AST 扫描钉住），路由恰好 1 次 commit。
>    `content_hash` **在 draft→publishing 之前**定稿；`metadata.execution_route` **在建 `RuleRevision` 之前**注入
>    （`metadata` 在 UNHASHED ⇒ 哈希不变；事后 UPDATE 会被触发器拒）。
> 2. **回滚不被不可变触发器挡住**：ROLLBACK 不是 UPDATE/DELETE，8 个触发器不触发（Reviewer 已在最深点注入验证）；
>    因此发布路径**不需要** `rule_lifecycle_maintenance`。**投影失败＝整体回滚**，不做 degraded
>    （否则会出现"版本已发布而投影失败"的撕裂态，正是本次重构要消灭的问题）。
> 3. **不变量⑧的两条硬约束**：`check_category` **有意置空**（E3.1 要删分派）、`defects=[]` **不搬运 Finding**
>    （缺陷是 `rule_findings` 的事实）；`detect_projection_drift` **只报不回写**；依赖方向 AST 守卫（注入即红）。
> 4. **四态开关**：`off` ⇒ 503 零写入；`shadow` ⇒ **不写版本**、返回 `would_publish`；`canary` 用 E0.3 的稳定分桶；
>    开关只从请求入口捕获一次的快照读。
> 5. **发布只认叶子候选**、`rule_no` **走既有 allocate 路径**、拒绝 shadow artifact 所属 run、
>    RuleGroup 成员校验（成员 ≥2、`at_least.threshold ∈ [1,count]`、`execution_hint` 一致）。
>
> **审查修掉的 2 项阻塞**（都是测试卫生，但会污染结果）：残留无断言调试用例（且 `set_settings` 不还原）；
> 文件尾部被复制 4 份导致**生效的独立入口丢了 `os.chdir`**（注释里的约束失效）。
> 另修 4 项：revalidate 把"结转"证据提到响应并点明**会被发布门当作本次结论使用**；
> 接线守卫从字符串存在性改为 **AST**（原断言靠注释也能满足）；"stats 必须发布前定稿"改**显式断言**（原只靠调用顺序）；
> 违例码拆成"可发出闭集"与"别名/登记表"。
>
> **偏离登记（如实）**：
> - **revalidate 只重跑确定性 AST 校验 + run stats**，`field_validation` 按上一 attempt **结转**（AST 变化时降级 stale）。
>   理由：`semantic_dedup`/`ontology_resolution`/`finding` 的输入是 `CompilerCapture` **内存态、未落库**，
>   按当前 Skill 表现算会得到"另一个计划"＝伪造本 run 的结论；要重跑那些层只能重解析（`POST …/compilations?force=true`）。
>   响应以 `not_rerun` + `field_validation_status` + `carried_from_attempt` 显式公开。
> - **两种 409 body 是既成契约**：预检失败给逐条不变量 `publish_preflight_failed`；预检与 `publish_version` 内部门禁之间的
>   TOCTOU 给只有 gate 的 `publish_gate_blocked`（服务层双门禁是有意设计）。客户端必须两种都处理 → 登记 E8.3 写入 API 文档。
> - 单事务持规则集行锁：**保持不拆**（拆了会破坏不变量⑦），用 `stale_minutes=30` + 惰性 reconcile 兜底。
> - `amount_percent` 被选作旧链路**标量**容差是隐含语义选择（已对齐既有消费口径）→ 登记 **E3.1/E8.2** 为"待消费方切换"的兼容项。
> - **版本回滚端点不实现**（`superseded` 是终态，改回 `published` 会被服务层守卫与 DB 触发器双拒）：
>   可用回滚＝**以旧内容建新版本再发布**（E1.4 先例），该能力已打通并有用例。`POST …/rollback` 登记 **E8.3**。
>
> **登记给后续 Task**：E3.1（`planner.*.v1` 必须解析为计划或显式失败；`execution_route` 若要强不可变需移入 HASHED 字段并升版）；
> E8.3（回滚端点 + 两种 409 body 写入 API 文档）；E8.4（清理 `rule_lifecycle_hash` 的 5 个私有再导出）；
> E6.2/E8（`find_candidates_for_live_rule` 的 GIN 索引）；shadow 档指标事件行数待 E0.1 指标侧补断言。

---

> **Epic E2 完成（2026-11-22）**：退出标准"自然语言→候选+Finding 可 shadow-run"具备，且**闭环到原子发布**。
> 交付：E2.1 Canonical AST v2 与领域中立校验器；E2.2 文档级 Clause Map 与来源覆盖门；E2.3 六阶段可验证编译器；
> E2.4 Skill validations 执行与人工 Skill 降级；E2.5 语义去重与冲突候选检索；E2.6 本体自动解析/负知识/provisional；
> E2.7 原子发布服务与版本 API（9 端点）。
> 测试从 Epic 起点 677 passed / 13 skipped 增长到 **1105 passed / 14 skipped**。
> 全程 `rules.parser_v2_mode` 与 `rules.publish_v2_mode` **默认 off**，`off` 档与重构前逐字节一致（有 A/B 取证）。

---

# Epic E3：版本化图谱与版本固定审查

## Task E3.1：实现数据驱动 Rule Compiler → Graph/Execution Plan

**目标**：删除新路径对 check_category 的业务分派。

**主要文件**：

- Create: `backend/app/services/rule_execution_compiler.py`
- Create: `backend/app/services/rule_graph_projector.py`
- Create: `backend/app/models/execution_plan.py`
- Create: `tests/test_rule_execution_compiler.py`

**通用执行原语**：

- compare、exists、absent、complete、require、prohibit；
- lt/le/gt/ge/eq/ne/contains/in；
- sum/count/min/max/first/any/all；
- date_diff、currency/unit normalization；
- condition、exception、quantifier、tolerance；
- semantic/hybrid 作为显式计划，不伪造成 COMPARE_TO。

**要求**：

- [x] AST 到计划是纯函数、可重放、无 LLM。
- [x] 未支持的结构输出 `semantic` 或 `non_executable` Finding，不添加业务专用 Python 分支。
- [x] 图谱关系可用通用 `HAS_SUBJECT/HAS_OBJECT/HAS_CONDITION/HAS_EXCEPTION/REQUIRES_EVIDENCE/COMPILES_TO`，执行原语作为数据属性。
- [x] 保留现有图谱关系兼容投影，直到 E8 退役。

> **完成记录（2026-11-22）**：commit `30dc666`（数据层）、`d0c9b8a`（纯编译器）、`8213ead`（投影与兼容层）、`1747cde`（C4–C6 接线）。
> 新增 `models/execution_plan.py`（第 14 张表 `rule_execution_plans`）、`services/rule_execution_compiler.py`、
> `services/rule_graph_projector.py`、`migrations/rule_execution_plan_v1.py`；
> 改 `models/{__init__,rule_lifecycle,rule_lifecycle_guards}.py`、`migrations/rule_lifecycle_v2.py`（TRIGGER_SPECS **8→9**，
> 复用既有守卫函数、**函数数仍为 3**）、`database.py`、`neo4j_client.py`（白名单 **8→15**）、
> `rule_projection.py`、`rule_compiler.py`、`rule_publish_service.py`、`routers/rule_versions.py`、`schemas/rule_publish.py`。
> 测试 4 个新文件；全量 `pytest tests -q` → **1281 passed / 14 skipped**（E3.1 前 1105/14）。
> **`graph_builder_service.py` / `graph_review_service.py` 真零改动**（`git diff --stat` 为空）。
>
> **关键设计**：
> 1. **为什么计划要落库**：E3.2 的"可重建"不能只靠纯函数——编译器代码是变量，历史版本重放会得到**另一个计划**
>    （与 E1.1 `hash_version_content` 已固定的教训同源）。**不存 `rule_set_version_id`**：版本→成员→计划是天然 join，
>    同一修订被多版本复用即天然复用同一计划。组计划由 `compose_group_plan` 读时派生（避免第二事实源）。
> 2. **49 算子 → 通用原语的完整映射**（`set(PRIMITIVE_BY_OPERATOR) == set(OPERATORS)`，长度 49）；
>    `execution_order` 是**数据**；**容差归一只看 `value_type/unit/type`，零字段名关键词**
>    （`_is_amount_field`/`_is_weight_field` 那套是 E8.2 退役对象）；`currency/unit normalization` 是**声明而非执行**。
> 3. **纯函数三层可重放证明**：同输入两次同 hash；dict 插入序打乱同 hash；`PYTHONHASHSEED=0/1` 子进程逐条同 hash。
>    **只读 HASHED AST 字段**（不读 `metadata`/`legacy_*`，有 AST 扫描守卫）；`plan_hash` **绝不进** `content_hash`。
> 4. **`semantic`/`hybrid` 是显式计划**（`deterministic_core.authoritative=false` + `adjudication`），**绝不伪造成 `COMPARE_TO`**；
>    **`non_executable` ⟺ 无 root 且有 blocking Finding**（双向成立，4000 条敌意 AST 零反例）。
> 5. **不变量⑤ 收紧为四条合取**：每条修订恰有一行计划 · `plan_hash` 可由该修订 AST 复算 · `execution_route == plan.planner` ·
>    版本 stats 的计划事实可由计划行重建。`metadata.execution_route` 改由 **`plan.planner`** 注入（不再用 `ROUTE_BY_HINT[hint]`）。
> 6. **唯一 CJK 是与旧引擎 1:1 的已登记 legacy 词汇适配器**（算子别名 / 日期算子别名 / 检查根节点名），
>    各有**消费侧对账测试**防漂移；定性同 E2.1 `doc_type` 别名先例，登记 **E8.4 退役**。
>
> **审查发现并修掉的两件事**：
> - **一处今天就在生效的真实缺口**：`to_legacy_structure` 原把 canonical 算子**原样**写进 `rules.structure.assertion.operator`，
>   而 `_dispatch_compare` 只认 9 个中文算子 ⇒ 投影出的 V2 `compare` 规则在旧图谱引擎会得到 `unverifiable / unsupported_operator`
>   （因两个开关默认 off 未爆）。已加 `legacy_operator_of` 查表归一（数值域/日期域**分开**，查不到原样保留 + 记账），
>   并用**真** `_dispatch_compare` + 负向对照回归。
> - **计划编译与影子投影原本是零调用点的死代码**（审查者指出"兼容层只存在于单测里、E3.2 没有可 reconcile 的图"）。
>   **Lead 裁决 (a)+(b) 都做**并已落地：活链路止血 + 在发布路由 `db.commit()` 之后接上 post-commit 投影
>   （服务层仍零 commit；Neo4j 失败只 warning、绝不改发布结果；零计划 ⇒ `skipped` 且零客户端调用）。
>
> **如实登记的缺口**：
> - **`signature` 值域无生产者 ⇒ `MUST_STAMP` 是死分支**：黄金集 20 条的投影里 `MUST_STAMP`/`REQUIRED` 边数为 **0**。
>   "用值域替代 `check_category`"在**词表**上成立，但**没有恢复**原 `基础判断 → MUST_STAMP` 的语义。
>   已用测试**钉住现状**（E8.2 数据迁移落地后该断言必须改成非零并升级为覆盖门禁）。
> - **E2.1 校验器接受"对象侧只有 `role`"**（`e21_compare_side_missing` 认 `field|role`）而计划器要求可定位字段 ⇒
>   该形状"校验通过但必然 `non_executable`"。C4 已 **fail-closed 拦在发布前**（正确处置）；更优解是让 E2.1 也要求
>   `field|literal|object_type`（**校验期即可自修复**）——**单列登记给后续 Task**。
> - `EXECUTION_PRIMITIVES` 里有 12 个原语**永不作为节点 `primitive` 出现**（聚合落 `aggregate` 属性）——
>   已在注释写明"值域 ≠ 节点原语集合，E5 不得期望在 `primitive_histogram` 见到 `sum`/`count`"。
> - 计划行 UPDATE 由 ORM 守卫 + 触发器双拒，**DELETE 在维护上下文放行**（与既有 8 张不可变表同口径，已单测钉住两种强度）。
> - 影子投影按裁决**无开关**无条件执行：每次发布会多一次连接尝试（**E3.2 更正**：E3.1 当时误判为"Neo4j 不可达"，
>   实为探针端口写错——容器一直在跑，宿主端口是 **17687**（容器内才是 7687）。E3.2 起已加 `neo4j_connection_timeout=2.0` 缓解）；
>   E3.2 接 `graph.projection_v2_mode` 时建议同时评估 `connection_timeout`。
>
> **登记给后续 Task**：**E3.2**（图 reconcile、读侧开关、`GET …/plan-census`、真实 Neo4j 影子写入）；
> **E3.4**（把 `legacy_expressible=false` 例外清单以**数据**写进 manifest 并在门禁分母显式扣除）；
> **E8.2**（legacy 侧"基础判断 → `value_type=signature`"的数据迁移；`_resolve_tolerance` 字段名关键词退役）；
> **E8.4**（三张 legacy 词汇适配器退役）；**E2.1 后续**（compare 对象侧要求 `field|literal|object_type`）。

## Task E3.2：版本化图谱投影与可重建性

**目标**：图谱由 RuleSetVersion 唯一确定，禁止构图时决定规则状态。

**主要文件**：

- Modify: `backend/app/neo4j_client.py`
- Create: `backend/app/services/versioned_graph_service.py`
- Create: `tests/test_versioned_graph_projection.py`

**实现步骤**：

- [x] graph_id 包含或关联 rule_set_version_id 和 content hash。
- [x] 同一版本重复构建幂等，节点/边/hash 一致。
- [x] 不再在构建新图后删除历史图。
- [x] 构建失败保留上一 active graph，并将新 projection 标 failed。
- [x] 图谱节点/边保存 rule_revision_id、version_id、schema_version。
- [x] 图谱编辑入口对 V2 图只读；修改必须回到 Finding/Resolution/新版本。

> **完成记录（2026-11-22）**：commit `8c4a7fa`（版本化图与只读入口）、`128ed27`（**测试污染止血**）、`fa812fa`（前端）。
> 新增第 15 张表 `rule_graph_projections`、`services/versioned_graph_service.py`、`models/graph_projection.py`、
> `migrations/rule_graph_projection_v1.py`、`tests/neo4j_fakes.py`、`tests/test_versioned_graph_projection.py`（43）；
> 改 `rule_graph_projector.py`、`graph_builder_service.py`、`graph_review_service.py`、`review_service.py`、
> `neo4j_client.py`、`config.py`、`routers/{graph,rule_sets,rule_versions,rules}.py`、`schemas/rule_publish.py`、
> `rule_publish_service.py` + `tests/conftest.py` / `pytest.ini` + 前端两文件。
> 全量 `pytest tests -q` → **1323 passed / 15 skipped**（E3.2 前 1281/14）。
> 独立 Reviewer 结论：**有条件通过**（**无阻塞问题**；六步 + 两条验收 + 零增长被 36 条自建探针独立复现），7 项非阻塞已全部修复。
>
> **关键设计**：
> 1. `graph_id = rule_set_version:<version>:<content_hash[:16]>:p<projector_token>`，**纯函数、可由版本重算**；
>    `projector_token` 带哈希后缀 ⇒ **单射**（不同原始版本串必得不同图，防"投影器升级后产物变小、MERGE 只增不删留陈旧节点"）。
> 2. **active 不引入新指针**：active version 已由 `uq_rule_set_versions_published` 唯一确定 ⇒ 主动图纯派生；
>    台账表是"投影尝试的终态事实"而非指针，step④ 的"保留上一 active"由"台账非 `projected` 时回退最近一次 `projected`"实现。
> 3. **删掉 `graph_builder_service` 里"构建新图后删历史图"的 `clear_graph` 循环**（全仓唯一"重建即删"点）——
>    这是"历史版本仍可查询"的前提。回收交给 `prune_projections`（默认 `keep_all`，**published 与最近 N 版永不删**，
>    且把"读侧正在回退服务的那一行"并入保护集）；**legacy 快照图同样需要回收**，登记 **E8**。
> 4. **共享节点不带 `rule_revision_id`**：`Field`/`doctype:` 被同版本多条规则共享，合并语义是"最后写入者胜"，
>    塞 revision 会得到**假精确**；**绝不把 version 编进节点名**（节点爆炸 + 让 E3.4 的双图对比失效）。
> 5. **`assert_graph_writable` fail-closed**（白名单前缀 `("graph_",)`，未知前缀也拒）；**规则禁用不再改图**；
>    AST 守卫按**精确 `ast.Call`** 判定并把 `**kwargs` 展开、非白名单字面量 `allow_v2_write=True` 判违规。
> 6. **读侧不抛 500**：解析失败回退 legacy + 原因码；`compat_edge_count == 0` ⇒ 回退 legacy（宁可保守，不静默少审）。
>
> **⚠️ 又一起同类事故（已处置）**：E3.1 的 `test_rule_publish.py` 用真 `TestClient` 打真路由，
> post-commit 投影走真 `get_neo4j_client()` ⇒ 在**开发 Neo4j** 留下 **39 个孤儿 V2 图**（734 个 `:RuleEntity` / 43 图）。
> 与开发库 `DROP SCHEMA` 同类，只是没毁数据。已用两层闸门堵住（每用例 autouse 替换全部 module-level 绑定 +
> `Neo4jClient.__init__`；`pytest_collection_finish` 在**任何夹具执行前**封死驱动工厂——这层必需，
> 因为 module 级 `api_client` 会先触发 lifespan 的 backfill），并暴露修掉 5 处隐藏真库依赖（**断言一条未删**）。
> **验收：跑测前后 734/43 → 734/43，零增长**（Reviewer 独立复点一致）。孤儿图清理登记 **E8**。
>
> **运维约束（E8.3 切换必须遵守）——开关前置序**：`rules.publish_v2_mode` **必须先于** `graph.projection_v2_mode`；
> 否则会出现"`projection_v2_mode=canary` 命中但没有已发布版本可读"的空窗（此时读侧回退 legacy 并给 `no_published_version`）。
> 另：**写侧不分档**（`graph.projection_v2_mode=off` 仍写影子图 + 落台账），因为 §1.3 的 `off` 定义是**读侧**只跑旧链路；
> 若 off 零写入，E3.4 的对比样本会永远滞后一版。代价是每次发布多一次连接尝试，已用 `neo4j_connection_timeout=2.0` 缓解。
>
> **登记给后续 Task**：**E3.4**（把 plan-census 的 `legacy_incompatible` 搬进 `manifest.yaml` 并在门禁分母扣除；
> 双图对比）；**E8**（孤儿图清理、legacy 快照图回收、`prune_projections` 的回退链契约、`keep_last=0` 边界）；
> **E8.3**（把上面前置序写进切换 runbook）；**CI**（用一次性 Neo4j 容器开 `--neo4j` 跑"写-读-删-删边"闭环——
> 目前新增的 `delete_relationship` 与 `backfill_graph_tenant` 的写闸门**无默认开启的真库覆盖**）。

**验收**：从数据库完整版本可重建相同图；历史版本仍可查询。

## Task E3.3：ReviewTask 固定 RuleSetVersion

**目标**：消除“旧图 + 当前 enabled rules”的版本撕裂。

**主要文件**：

- Modify: `backend/app/models/review_task.py`
- Modify: `backend/app/services/review_service.py`
- Modify: `backend/app/routers/reviews.py`
- Create: `tests/test_review_version_pinning.py`

**实现步骤**：

- [x] 新增 `rule_set_version_id`、`graph_projection_id`、`pipeline_snapshot`。
- [x] 启动审查时解析 active published version 并固定；运行中规则发布不影响任务。
- [x] 规则、图谱、review intents、prompt/flags 全部从任务快照读取。
- [x] 历史任务可重放；找不到版本/图谱时明确失败或从版本重建，不能静默使用当前规则。
- [x] 兼容旧 task 的 snapshot_id，标 `legacy_version_mode`。

> **完成记录（2026-11-22）**：commit `02e63b9`（底座与迁移）、`2bd1858`（固定读取与重放）。
> 新增 `services/review_version_pin.py`、`migrations/review_version_pin_v1.py`、`tests/test_review_version_pinning.py`（44）；
> 改 `models/review_task.py`、`database.py`、`review_service.py`、`review_intent.py`、`schemas/review.py`、`routers/reviews.py`、
> `refactor_metrics.py`、`settings_service.py`、`rule_version_backfill.py`（`review_judge.py` **未改**——鸭子类型足够）。
> 全量 `pytest tests -q` → **1367 passed / 15 skipped**（E3.3 前 1323/14）。独立 Reviewer 结论：**有条件通过**，1 项阻塞已修。
>
> **现状取证（三层撕裂的确切路径）**：`start_review` 启动时**既不解析版本也不解析图**；规则来自 `_load_enabled_rules` 读 **live `rules.enabled`**；
> 图由 `run_graph_review` 与 `_load_graph_data` **各自**调 `resolve_active_graph`（同任务内**解析 2 次**）⇒
> ① **时间撕裂**（读发生在 worker 线程，一次发布即改变在跑任务口径）；② **来源撕裂**（图来自版本投影、规则来自 live 表）；
> ③ OCR + 判定窗口（分钟级）内发布 ⇒ 确定性结论与 LLM 意图来自**不同**规则集/图。
>
> **Lead 的 Q8 语义裁决（本任务最关键）**：审查读**固定版本的事实**——`RuleSetVersionItem` → `RuleRevision.canonical_ast`
> + `RuleExecutionPlan` + 版本派生图；**live `Rule` 是 E2.7 的兼容投影，只在 legacy 档读**。理由：
> `rule_projection.project_version` 是 V2 下 `rules` 的**唯一写者**（会把本版没有的规则置 `enabled=False`、`check_category` 恒置 None、
> 并打 `provenance.projection.source_version_id`），**把投影反读成事实源违反该模块的职责边界**；且 E1.4 已证明 published `legacy_v0`
> 与 live Rule **会漂移**。**零重写**：复用 `rule_projection.build_projection_row`（**纯函数**）把 AST 映射成审查视图
> ⇒ 两条读径**共用同一映射、无语义漂移**。
>
> **关键设计**：① **启动时固定**——同一请求事务内、建任务行之前解析**一次**（只读 + 一条 INSERT，**无新事务、无锁**），与任务行同一次 commit；
> 版本行不可变 + `uq_rule_set_versions_published` ⇒ 解析与提交之间发布**不会使 pin 失效**。② **逐项从快照读取**——规则 ← 版本 AST；
> 图谱 ← 快照 `graph_id`（**运行期零次 `resolve_active_graph`**）；intents ← pinned 规则 + pin 图数据；prompt/model ← 启动记哈希、运行只校验；
> flags ← 只读快照。③ **绝不静默使用当前规则**——版本事实缺失 ⇒ 明确失败；图缺失但版本可重建 ⇒ **重建一次**；
> **跨版本图回退一律拒绝**（要求 `served_version_id == rule_set_version_id`）；`compat_edge_count == 0` 不被静默服务。
> ④ **唯一放宽**（独立审查判定**未放宽硬约束**）：台账 `failed` 但图内容经**机器验证与该版本应有投影逐字节一致**且 `compat_edge_count>0`
> ⇒ 以 `projected_verified` 服务、零写；判据是该版本 plan 事实的合取。⑤ **历史重放** `POST /api/reviews/{task_id}/replay` **复制源任务的 pin**；
> prompt/model 漂移记 `replay_drift`，**如实标注而不假装确定**。⑥ 四列均**不进任何既有哈希**；`legacy_version_mode` 用**独立布尔 + 部分索引**
> （E8.3 的"一致率 100%"门禁需要可单列聚合，只放 JSONB 会退化成全表扫描）。
>
> **本轮修掉的既有缺陷**：① **`off` 档静默降级**（**阻塞项**，独立审查发现）——`mode=="off"` 的早退**先于** `explicit_version_id` 分支
> 且**丢弃 `pin_source`** ⇒ 默认配置下 `replay` 与"显式指定版本"**静默改用当前 live 规则**跑，任务状态还是 `completed`，**调用方无从判断**。
> 已修：显式版本优先于 `mode=="off"`（`pin_source` 原样保留）+ pin 不可复现 ⇒ **409 `replay_pin_unavailable`**（绝不静默走 legacy）。
> ② **pinned 档"用版本规则跑旧检查"是空跑**——版本视图 `check_category` 恒为 None ⇒ 旧 4 类检查产 **0 条**却报 `completed`（**静默少审**）；
> 让它们"真正可用"只能重新发明 AST→`check_category` 映射，**直接违反 E3.1/E2.7 裁决**，故改为**显式失败**（`version_graph_checks_unavailable`）。
> ③ **E1.4 的 `REFERENCE_PROBES` 表名写错**（`graph_projections` vs 真表 `rule_graph_projections`）⇒ 该探测**恒为 False**、
> "版本被投影引用"永远查不到，删除时撞 FK 变 500 而非干净的 409。④ E0.3 的 `capture_task_context` 未传 `rule_set_id` ⇒ 规则集白名单永不命中。
> ⑤ **第三个真实缺口**——`review_intent` 用 `rule_code`（`R%04d`）关联图谱边，而 V2 图边是 **`rule_key`**（`v2.<atomic_id>`）
> ⇒ **V2 图上意图永不命中、退化为 `#free` 且 `prelim=None`**；改为 `graph_rule_id or rule_code`（legacy 零影响）。
>
> **兼容性取证**：`legacy_version_mode=true` 的旧任务行为与 HEAD **逐字节一致**（`git archive HEAD` 双跑同一探针对比，
> **唯一差异是多出 `version` 留痕键**）。"不静默"由**列 + API + 指标**承担，**不靠改行为**。
>
> **登记给后续 Task**：**E8.3**（门禁必须读 `review_tasks.pipeline_snapshot.runtime.graph.status`——`projected_verified` 时台账行仍是 `failed`，
> 按 `rule_graph_projections.status` 聚合会把这类任务算成不一致；或 E3.4 让 reconcile 顺手 heal 台账）；**E3.4**（intent↔prelim 关联率指标）；
> **E8**（回收保护集并入 `review_tasks.graph_projection_id` 与 `snapshot_id`）；**E0.1**（`start_review` 不再走 `register_feature_flags_provider`）。
>
> **过程披露**：实现者曾在全量套件后台运行时**并发跑了独立脚本入口**，两者同时对 `doc_review_test` 执行 `DROP SCHEMA`，该次结果作废；
> 已 kill 并**严格串行**重跑（全部数字来自串行干净运行）。事故**未触及**开发库与开发 Neo4j（跑测前后 **734 节点 / 43 图 → 734 / 43，零增长**）。

## Task E3.4：双图 shadow 对比与切换

**目标**：证明新图谱没有漏规则再切流。

**主要文件**：

- Create: `backend/app/services/graph_projection_compare.py`
- Create: `tests/test_graph_projection_compare.py`

**对比指标**：

- 规则覆盖数；
- subject/object/field/condition/exception 节点覆盖；
- execution plan 数；
- 无计划/semantic 数；
- 同一黄金集判定差异；
- 旧图空转换与低置信边。

**切换门**：所有黄金集关键规则覆盖 100%，结论差异均有解释且经确认；否则开关不得默认开启。

---

> **完成记录（2026-11-22）**：commit `531858d`（对比服务与第 16 张表）、`b16aa26`（切换门与黄金集门禁数据）。
> 新增 `models/graph_projection_comparison.py`（第 16 张表）、`services/graph_projection_compare.py`、
> `migrations/graph_projection_comparison_v1.py`、`scripts/update_projection_gate.py`、
> `tests/test_graph_projection_compare{,_models}.py`、`tests/test_golden_projection_gate.py`；
> 改 `settings_service.py`、`routers/{settings,rule_versions}.py`、`schemas/rule_publish.py`、
> `services/rule_execution_compiler.py`（再导出闭集）、`rule_version_backfill.py`、
> `tests/golden/{manifest.yaml,README.md}`、`tests/test_rule_lifecycle_migration.py`。
> 全量 `pytest tests -q` → **1439 passed / 15 skipped**（E3.4 前 1367/15）。
> 独立 Reviewer 结论：**有条件通过**，2 项阻塞已修（见下）。
>
> **⚠️ 必须如实声明的验收边界（Lead R1 裁决）**：实测 **15/20 条黄金关键规则 legacy 不可表达**
> （`multi_witness_all` 5 / `field_pair` 4 / `at_least` 3 / `semantic` 2 / `any_of_options` 1）
> ⇒ legacy 兼容分母只剩 **5**，"100%" 近乎空转。因此门禁**拆成两条并列**：
> **(A) V2 覆盖 100%——永不扣除**（任何关键规则在版本/计划/图里缺失**直接阻断**，这才是"证明没漏规则"）；
> **(B) legacy 兼容扣除后 100%**（今天 5/5）。
> **E3.4 只能证明"V2 图不漏规则 + 例外显式记账"，不能证明"不少审"**——真正的"不少审"要等 **E5** 的计划驱动判定
> （Tier B 的 review 黄金集 `expect.verdicts` 在 E5 之前**无法机械复算**，已显式 `cases_skipped[{golden_review_live_gated, owner_task: E5}]`，**不伪造通过**）。
> 是否把本门禁当作切流依据之一，由 **E8.3** 决定。
>
> **六项指标**：① 规则覆盖数（`present_in_version`/`present_in_plan_rows`/`present_in_graph`）；② 五类节点覆盖（**expected 由计划事实派生**，分母 0 ⇒ `not_applicable`）；
> ③ execution plan 数（**搬运** `plan_census_for_version`，不重算）；④ 无计划/semantic 数（含 `undeclared_semantic`）；
> ⑤ 同一黄金集判定差异（Tier A 默认：8 个合成场景 × 边驱动检查，零 LLM/零 OCR）；⑥ 旧图空转换与低置信边（含孤儿边）。
>
> **关键设计**：
> 1. **第二道独立闸门**（与 `pipeline.allow_full_on` **并列、缺一不可**）：`graph.projection_v2_mode ∈ {canary,on}` ⇒
>    范围内每个规则集的 active published 版本要有 `gate_status=passed` 且摘要不陈旧；否则 **400 + rejected 明细**（不是异常/500）；
>    **门禁自身异常 fail-closed**。E3.2 的"开关前置序"由此**机器化**（无 published 版本 ⇒ 拒）。
> 2. **fail-closed 且不冒充有解释**：`unexplained > 0` ⇒ blocked；LLM 解释**默认关闭**，开启时**逐条解析引用**
>    （`plan_hash` 必须存在于该版本计划行、`graph_edge` 必须能在图里命中、空引用集**不过门**），解析不到 ⇒ **保持 unexplained**（与 E2.5 `undecided` 同口径）。
> 3. **豁免清单是数据**：写进 `manifest.yaml` 的 `projection_gate` 块，**由脚本按实测产出**（人只提交 diff）；
>    与实时 census **双重对账**（census 有而 manifest 无 ⇒ `exemption_missing_in_manifest`；manifest 有而 census 已可表达 ⇒ `exemption_stale`；**都 blocking**）。
> 4. **零写图**：全程只读，`allow_v2_write` 关键字 0；`diffs` 上限 500 + `truncated`（**绝不静默截断**，超限不得 passed）。
> 5. **不新增 stage、不新增 mode 键**（`MODE_KEYS` 仍 10）；对比服务**不受**读侧开关门控（否则 `off` 档永远产不出门禁数据），但**结论门控该开关的写入**。
>
> **审查发现并修掉的 2 项阻塞**：
> - **切换门禁对任何真实租户版本一律 blocked**——运行时读的是仓库黄金集 manifest，分母 = 20 条黄金 `atomic_id`，
>   **真实租户版本里根本不存在** ⇒ `present_in_version=0`、ratio 0.0 ⇒ 门禁**恒不可通过**、`graph.projection_v2_mode` **永远打不到 canary/on**，
>   E8.3 的"单租户白名单开启"**无法执行**；且缺省范围是**全租户所有规则集**，任何只有 draft 的规则集都会把整租户挡死。
>   **Lead 裁决选最小修正**：运行时门禁分母改为"**被问版本自身 plan rows 的 `atomic_id` 全集**"（门禁回答"**这个版本**有没有漏规则"），
>   **黄金集门禁保留为 CI/manifest 门禁**；缺省范围收紧为"只纳入有 active published 版本的规则集"；`gate.boundary` 按作用域如实改写。
> - **生产路径在 CI 里完全不可见**（67 条用例全用自造 manifest）⇒ 已补"端点路径 + 真实租户版本（含 **0 条**黄金 `atomic_id`）⇒
>   按该版本自身分母判 passed 且 `PUT mode=on` 成功"与"只有 draft 的规则集不阻断整租户"两条守边界用例。
> - 另修 6 项：机械引用门**真的解析引用**、`rule_text` 改用**多重集 + 序数**比对（不再静默丢弃同文本规则）、
>   `pairs_compared` 计数并写明"`cases_compared` 的真实强度"、确认按稳定 `diff_id` **合并**（重跑不再丢）、
>   400 detail 带上报告已存的 `reason_codes`、闭集守卫改强（去恒真断言）。
>
> **登记给后续 Task**：**E5**（Tier B 的 review 黄金集判定复算；`diff → Finding` 登记通道，使"经确认"能落 E1.2 `Resolution`）；
> **E8.3**（本门禁是否作切流依据；`routers/settings.py` 对整批返回 400 但同批被接受项**已 commit** ⇒ 批量部分生效、UI/DB 漂移，**既有行为**非本任务引入）；
> **E8.1**（`legacy_graph.branch_hits` 四键位已建好，E3.4 写 0 不伪造）。

# Epic E4：无损文档证据层

## Task E4.1：定义页面、OCR Run、Span、Table Cell 与 Fact 模型

**目标**：把 `documents.extracted_fields + ocr_text` 从唯一事实源降级为兼容投影。

**新增模型建议**：

1. `DocumentRevision`：content hash、MIME、页数、原文件引用；
2. `DocumentPage`：page_no、image_ref、width/height/rotation/quality；
3. `OcrRun`：engine/model/prompt/config/parent_run/status；
4. `EvidenceSpan`：page、bbox、text、confidence、kind=line|word|cell；
5. `TableRegion/TableCell`：行列、合并、bbox、原文；
6. `ExtractionPlan`：rule_set_version、review_task、requirements、status；
7. `ExtractionNeed`：semantic query、对象/字段、风险、终态；
8. `FactCandidate`：raw/normalized/type/currency/unit/status/confidence/source_span_ids/run_id；
9. `CanonicalFact`：被验证选中的事实及转换链。

**主要文件**：

- Create: `backend/app/models/evidence.py`
- Create: `backend/app/migrations/evidence_v2.py`
- Modify: `backend/app/models/__init__.py`
- Create: `tests/test_evidence_models.py`
- Create: `tests/test_evidence_migration.py`

**Fact 状态**：`present | absent | not_found | illegible | truncated | conflicting | unprocessed`。

**验收**：同一字段多页多值可并存，不再最后一个值无留痕覆盖。

> **完成记录（2026-11-22）**：commit `ddb9a92`（十张表与不可变契约）、`8920dc7`（幂等迁移与接线）、`5903d46`（既有缺陷修复）。
> 新增 `models/evidence.py`（10 张表）、`migrations/evidence_v2.py`、`tests/evidence_world.py`、
> `tests/test_evidence_models.py`（56）、`tests/test_evidence_migration.py`（31）；
> 改 `models/{__init__,document}.py`、`database.py`、`services/rule_version_backfill.py`、
> `tests/test_rule_lifecycle_migration.py`（补依赖序 3 处）、`tests/test_rule_version_backfill.py`。
> 全量 `pytest tests -q` → **1528 passed / 15 skipped**（E4.1 前 1439/15）。
> 独立 Reviewer 结论：**通过（未发现阻塞问题）**——这是 Epic E4 的良好开局。
>
> **现状取证（"最后一个值无留痕覆盖"的确切位置）**：`services/ocr_service.py:460-464` 的
> `for k, v in (r.get("fields") or {}).items(): ... merged_fields[k] = v` —— 第 N 页直接覆盖先前页值，**无页号、无候选、无冲突记录**；
> 随后 `_ensure_fields`（:241-242）**整字典替换**、旧值全丢。次生无痕覆盖另有三处
> （`doc_normalizer.py:648-655` 同名 `continue`、`field_extraction_service.py:120-123` 丢弃、`contract_service.py:294` 人工修正整字典覆盖）。
> **另发现 `pages[].lines` 与读侧结构 4 处不一致**：`review_evidence.py:103-108` 读**顶层** `layout.get("lines")`，
> 而写侧只有 `pages[].lines` ⇒ `_layout_lines()` **恒为 `[]`**、`_bbox_of` 恒 None ⇒ **证据包从来没有 bbox**（零测试覆盖）；
> 另有页号漂移（只对成功页 append 再按列表索引重编号）、页边界丢失（`"\n".join(all_text)`，行号无法回映射页号）、
> VLM `low_confidence_fields` 在扫描件路径被丢弃、文本路径 `text[:4000]` **静默截断**。
> 且 `ocr_confidence` 是**文档级均值**，**无字段级置信度**。
>
> **Lead 裁决要点**：
> 1. **10 张表**（`TableRegion`/`TableCell` **拆开**——单元级 citation 与"合并单元格"都需要；
>    `FactCandidate`/`CanonicalFact` **不合**——合并必然让"选中"覆盖候选，**正是本次要消灭的形态**；
>    **不额外建 `ocr_page_runs`**，页级 checkpoint 放 `document_pages` 状态列 + **内容列冻结守卫**）。
> 2. **5 张追加型进不可变族**（判据"单次 INSERT 即终态、无 `updated_at`、内容是事实而非状态"），
>    其余 5 张是可变状态机；证据族用**自己的** `EVIDENCE_*` 元组、`evidence_immutable_guard` 与 `app.evidence_maintenance` GUC
>    （**与规则生命周期的不通用**，已双向实测）；规则族三个不变量（`TRIGGER_SPECS=9`/函数 3 个/`APPEND_ONLY_TABLES` 集合）**逐字不动**。
> 3. **多页多值并存的结构保证**：唯一键在 `(tenant, ocr_run, candidate_fingerprint)`，**任何 `(document, field)` 维度唯一键都不存在**
>    （有**反向断言**扫全库索引——审查者独立复扫 138 个唯一索引确认）；选中 = `selected_candidate_id` + `supporting_candidate_ids`
>    + `slot_key` 上的 **active 部分唯一** + 取代链 ⇒ 一个槽同时留 N 条候选 + 1 条裁决 + 历史链。
> 4. **无损与不伪造**：旧文档无坐标 ⇒ bbox **全 NULL**；页级/文档级置信度**不下放**到字段级；截断 ⇒ `status='truncated'`；
>    `raw_text` 三种状态**必填**；**10 张表 0 个思维链列**；`prompt_snapshot` **只存 key/哈希/来源、不存正文**，
>    且因 `PROMPT_META` **没有 version 字段** ⇒ **不伪造版本号**（内容身份＝`rendered_sha256`）。
> 5. **E4.1 零运行期逻辑、零新开关、零存量回填**：模型层无模式分支，只在 docstring 冻结四态语义；
>    `MODE_KEYS` 仍 10、`evidence.v2_mode` 默认 `off`、迁移**不 import `settings_service`**。
> 6. **保留复合 FK**（不学 E2.6 的"无 FK"退让——那已登记为长期债）⇒ E1.1 的 drop 用例改 3 处（**原断言一字未改**）。
> 7. **`conflicting` 字段不投影值**（旧审查判 `unverifiable`）。**明确否决"投影选中值"**：那需要同时投影状态标记，
>    而前端 `DocumentCompare.tsx:660,796` **只过滤 `__inferred_doc_type__`** 且 `saveFields` 会**回传** ⇒ 状态标记会被当成真实字段写回。
>
> **本轮顺手修掉的既有缺陷**（`5903d46`）：`rule_version_backfill.REFERENCE_PROBES` **有 probe 无 query**
> ⇒ 仅被引用（双图对比结论 / 证据计划）的版本被判"未引用"，删除时**放行**、`COMMIT` 撞 FK ⇒ **500** 而非干净的 **409**。
> 审查者独立复核：修复后抛 `referenced_by_review_task`；换回修复前形态可**复现**旧 500 路径 ⇒ 修复承重。
>
> **如实登记的边界与登记给后续 Task**：
> - **E4.1 不回填存量**（归 E4.4）⇒ **E5 读路径必须把"没有 V2 证据"判 `not_found`（没查过）而非 `absent`（票面没有）**；
>   部分黄金用例在 E4.4 前只能走旧链路。
> - **E4.2**：`evidence_projection` 写入者与三条投影守卫的第三/四条、`prompt_identity`、
>   修 `pages[].lines` 的 4 处不一致、页级 checkpoint、**建议给 `document_pages` 内容列加 DB 触发器**
>   （当前冻结列只在 ORM 层，Core/raw SQL 可绕——审查者实测）、`prompt_snapshot` 形状校验用例。
> - **E4.3**：`quality_flags`/`quality_anomalies` 四码。
> - **E4.4**：`legacy_backfill` run（bbox 全 NULL、字段级置信度恒 NULL、按 `text_sha256` 幂等）。
> - **E5**：planner 写 plans/needs；检索索引**刻意不建**（避免过早锁检索策略）；`completion_condition` 的 schema。
> - **E8**：`source_span_ids`/`supporting_candidate_ids` **无 FK** 的孤儿清理；旧列退役；
>   `database.py:656-664` 的启动期键归一（**已登记的第二写者** ⇒ drift 检测须先套同一 `normalize_extracted_keys`，差异记 `key_normalized` 而**不是错误**）。
> - **红线 2 通道**：`human_correction` 已在 `RUN_KINDS`/`CANDIDATE_ORIGINS`/`REVISION_INGEST_SOURCES` 明示，
>   但**尚未接线**（`contract_service.py:294` 的整字典覆盖仍在生效）⇒ E4.2/E5 必须真接上，否则停在"有结构无写入者"。
> - **守卫边界**：源码扫描守卫可被动态构造绕过（`getattr(doc, "extracted"+"_fields")`、`importlib` 实测不命中）——
>   E5.3 扩面时须在提交说明写明。

## Task E4.2：实现页级基础证据采集

**目标**：每页都有处理状态和可恢复 checkpoint。

**主要文件**：

- Modify: `backend/app/services/ocr_service.py`
- Modify: `backend/app/services/ocr_layout_service.py`
- Modify: `backend/app/services/ocr_task_service.py`
- Create: `backend/app/services/evidence_ingest_service.py`
- Create: `tests/test_page_evidence_ingest.py`

**实现步骤**：

- [x] PDF/DOCX/图片统一生成 DocumentRevision 与页面记录。
- [x] 文本 PDF 优先保存原生文本位置；扫描页保存渲染图和本地 OCR span。
- [x] 修复 `pages[].lines` 与证据读取结构不一致。
- [x] OCR task 按页记录 pending/running/done/failed/partial。
- [x] 任一页未处理时文档不得标完整 done。
- [x] 中断后只重跑未完成页。
- [x] OcrRun 保存模型、prompt key/version/hash、参数和 feature flags。

**回滚**：将 `evidence.v2_mode` 切回 `off` 时继续写旧字段；`shadow` 模式下 V2 写失败不覆盖旧结果，但必须记录 shadow failure。

> **完成记录（2026-11-22）**：commit `1e6e3f3`（冻结旧链路参考）、`3ecdac0`（页材质/原生坐标/checkpoint）、`c68978d`（投影与红线 2）。
> 新增 `services/evidence_ingest_service.py`、`services/evidence_projection.py`、`tests/golden_stubs.py`、
> `tests/fixtures/ocr_legacy_reference.json`、`tests/test_page_evidence_ingest.py`（108 条）；
> 改 `ocr_layout_service.py`、`ocr_service.py`、`ocr_task_service.py`、`review_service.py`、`review_evidence.py`、
> `contract_service.py`、`migrations/evidence_v2.py`。前端**零改动**。
> 全量 `pytest tests -q` → **1636 passed / 15 skipped**（E4.2 前 1528/15）。
> 独立 Reviewer 首轮判 **不通过**（2 项阻塞），修复后全部通过。
>
> **`off` 档逐字节同旧（四道客观证明）**：① 在 **HEAD `6b01eb0`** 上冻结 `ocr_legacy_reference.json`
> （含 LLM 调用次数与提示词长度，审查者用 `git archive HEAD` 重放证明哈希相同）；② off 档零 V2 行、marker 仍 `{}`、无 `_evidence/` 目录；
> ③ **把 16 个 V2 入口全 patch 成 raise，off 档仍逐字节相同**；④ AST 守卫确认 mode 分支只在声明的入口内。
> `_pdf_pages_to_images` → `iter_pdf_page_images` 对 3 份 PDF **渲染字节 sha 相同**。
>
> **页材质与坐标系**：文本 PDF `text_layer`（不存图）／扫描 PDF `raster`（落盘）／PNG·JPG `embedded_image`（引用原文件）／DOCX `text_layer` 尺寸 NULL；
> `coord_space` 一律 `absolute`，单位由 `quality.unit` 声明。**文本 PDF 原生行 bbox 实测与黄金集 delta 全 0、文本逐字相等**；
> 扫描页 span 存 **PDF 点**（px × 72/dpi）。**DOCX 绝不伪造 bbox**；**span 逐字存原文，不改写**（全半角差异属比较侧，登记 E4.3）。
>
> **"任一页未处理 ⇒ 不得 done"**：`compute_document_ocr_status` 是**唯一判定点**、`apply_document_ocr_status` 是 live 档**唯一**写点
> （审查者穷举 72 组合零反例）；**缺页行（应有页数 > 已落库页行数）显式拒绝 done**。
> **只重跑未完成页**：判据是**页状态**而非"有没有 span"；**渲染也按 scope**（判定前移到 `get_pixmap` 之前）。
>
> **修掉 5 处 `pages[].lines` 不一致**：读侧展平（**证据包首次真的有 bbox**——此前 `_layout_lines()` 恒为 `[]`）／
> 逐页携带真实页号（**中间页失败不重编号**）／`ocr_text` 字节不动、页→行区间进 marker／低置信透传但**不编造 confidence**／
> `text[:4000]` 静默截断改窗口化**且门控到 live/shadow**。
>
> **审查打回的 2 项阻塞（都是真实缺陷）**：
> ① **`shadow` 档批量与审查链路 OCR 完全失效**——两处只有 `off`/`else` 分支，shadow 落进"只服务 live"的入口并抛错
>    ⇒ **0 次识别 + 文档被标 failed/pending**，而 HEAD 是正常 OCR；102 条新用例**只覆盖了单文档路径**。
>    已补统一 shadow 入口 + shadow 批量/审查链路两条用例。
> ② **live 档 `ocr_text` 被按 span 重建、丢内容**——span 只有本地 OCR 的行级结果 ⇒ **系统性丢弃 VLM 独有文本**，
>    与 Epic E4 的"无损"直接冲突。**Lead 裁决透传运行原文**，续跑页原文从旧列 + `text_page_ranges` 恢复；
>    补"live `ocr_text` == run 原文"用例（同桩、layout 少一行：原文 63 字 vs 重建 27 字）。
> ③ **实现者自查出的第三项**：批量/审查的幂等键 82–85 字符 > `varchar(64)` ⇒ **live 档批量同样会 `DataError`**；已改为 UUID 前 16 位拼键。
> 另修 6 项：off 档窗口化门控（长文本实测 5 次 LLM 调用 ⇒ 旧为 1 次）、渲染按 scope、
> **AST 守卫扩面**（覆盖**属性访问**形态，扫描面从 2 个文件扩到 5 个——**恰好是本次出事的两处之前不在扫描面内**）、
> 缺页行拒绝 done、`attempt_count` 语义、`image_size` 异常路径差异的如实记录。
>
> **红线 2 通道已真接上**：人工修正发 `human_correction` run + **新候选**（旧候选追加型、永不 UPDATE），
> **被删键写 `absent` canonical**，两段式取代后重投影；原文件不可读时**降级保留旧写入并留痕**。
> 人工修正不再"整字典覆盖" ⇒ 同类修正第二次可见取代链。
>
> **登记给后续 Task**：**E4.3**（`word`/`cell` span 与 `table_regions/cells`、`quality_flags` 四码、
> 文本比较侧的空白/全半角归一化——**证据侧永远逐字**；"没查过"必须判 `not_found` 而非 `absent`）；
> **E4.4**（`legacy_projection` run：bbox 全 NULL、字段级置信度恒 NULL、按 `text_sha256` 幂等；复用 `ensure_revision/ensure_pages/ensure_run/project_document`）；
> **E5**（planner 写 plans/needs；检索索引刻意不建；`text_page_ranges` 提供页→行映射；V2 读路径禁旧列的守卫在扩面时同步扩模块清单）；
> **E8**（页图 GC/孤儿扫描/对象存储、`file_path` 改写导致修订引用陈旧、`prompt_snapshot` 运行期漂移统一为启动快照渲染、退役旧提取的冗余 LLM 调用）。

## Task E4.3：基础 OCR 覆盖与质量门

**目标**：发现“本地 OCR 看到了共计美元，但结构字段/VLM 没返回”的异常。

**主要文件**：

- Create: `backend/app/services/evidence_quality_gate.py`
- Create: `tests/test_evidence_quality_gate.py`

**质量门**：

- [x] 页数/渲染完整性。
- [x] 空白区域和文本覆盖异常。
- [x] 本地 OCR 与 VLM 对关键数字、日期、币种 token 的差异。
- [x] 输出截断、未处理区域、低置信区域。
- [x] 多页同字段冲突。
- [x] 产生通用 anomaly，不手写“备注栏/美元/某单据”分支。

> **完成记录（2026-11-22）**：commit `9059743`（五条质量门）、`a649725`（接线与页级归一修复）。
> 新增 `services/evidence_quality_gate.py`、`tests/test_evidence_quality_gate.py`（58）；
> 改 `models/evidence.py`（+四码与通用码词表，**不加列**）、`settings_service.py`（+4 个 KNOB 新分组"证据质量门"）、
> `ocr_task_service.py`（2 处调用点）、`evidence_ingest_service.py`、`evidence_projection.py`。
> **零迁移、零新表、零新列、零新开关**；前端零改动。
> 全量 `pytest tests -q` → **1694 passed / 15 skipped**（E4.3 前 1636/15）。
> 独立 Reviewer 结论：**有条件通过（未发现阻塞问题）**，3 项必修 + 4 项清理已全部处理。
>
> **先纠正任务书的三处前提（实读核证）**：`models/evidence.py` **没有** `QUALITY_FLAG_CODES`（全仓零命中）；
> `document_pages` **没有** `quality_flags` 列（E4.1 只落了 `quality` JSONB 且是**内容列**，
> ORM + DB 触发器双重冻结）⇒ 四码今天**只存在于黄金集 manifest**；本任务需**自建词表与落点**。
> 计划书也**没有 E4.5**（只有 E4.1–E4.4）。
>
> **原始目标场景的取证**：**"本地 OCR 看到但 VLM 没返回"今天是静默的**——本地 OCR 文本**只用于 bbox/行序**
> （`spans_px = _line_spans_px(...)`），**从不作为文本或字段来源**；VLM 该页返回空文本时本地 OCR **不会补位**；
> 且**没有任何代码把两者对照**。实测目标场景（本地行 `备注：共计美元 USD 1,234.50`、VLM 文本空、字段空）现在产出
> `token_coverage_gap@1` warning + `decision=awaiting_evidence` + `token_gaps[].fact_state="not_found"`，且该 span **逐字入库**。
>
> **五条门**：① 页数/渲染完整性；② 空白与文本覆盖（覆盖率 vs **同文档中位数**，单页跳过）；
> ③ 本地 OCR 与 VLM 的关键 token 差异；④ 截断/未处理/低置信；⑤ 多页同字段冲突。
> **零业务词表**：③ 用**纯形态闭集**（date/金额/币种，复用 `rule_ir` 的"3 位大写＝币种形态"语义），
> 非 ASCII 白名单**只有** `年月日` + 币符，**禁 import** 四个历史硬编码模块（AST 守卫 + 植入探针反证，3531 个字面量违规 0）。
> **比较侧归一化只用于比较**（NFKC/空白折叠/Decimal/ISO），**证据侧 `span.text` 永远逐字**。
> **裸整数不是关键 token**；歧义上下文**不报**。
>
> **纪律**：**未登记码 ⇒ `info` ⇒ 不进 `anomalies[]` 只计数**（**新码零改动生效**）；
> **"没查过" ≠ "票面没有"**——`gate_ran=False` 或任何缺失类结论 ⇒ **`decision` 强制 `awaiting_evidence`，绝不 ready**。
> **明确禁止为迁就黄金期望而关掉门③**：审查者另造"应当报警而黄金没期望"的场景，门**仍然报警**（无放水反证）。
> 结果落 `ocr_runs.stats["quality"]`（**绝不写** `document_pages.quality`）；
> `EVIDENCE_TABLES=10`/`TRIGGER_SPECS=5`/`ALL_TRIGGER_SPECS=6`/`MODE_KEYS=10` **四个既有断言全部未改**。
>
> **审查指出并已修的关键一条**：门③"未评"仍可**回落 `ready`**（重算/续跑档不传 `page_texts` 时）——
> 这违反 Q8 的裁决。已新增第 6 个 incomplete reason `token_comparison_not_evaluated`，
> 并让重算档从**投影的 marker 回填**逐页原文（**`text_sha256` 校验相符才回填**，否则宁可"没查过"）；
> 这同时修掉"续跑档 done 页读了却没人评"的少评。
>
> **顺带修掉一个 E4.2 真实缺陷**：`ingest_after_legacy` 把**文档级**归一值灌进**有页级字段**的页 ⇒
> 既**伪造"这一页看到了这个值"**（`raw_text` 是本页的、`normalized_value` 是别页的），
> 又让**门⑤ 在 shadow 档永远看不见冲突**。已改为语义自明写法并补回归（此前全库**无任何测试**断言这一点）。
>
> **登记给后续 Task**：
> - **E0.2 owner**：`tests/golden/manifest.yaml` 目前**没有 `allowed_extra` 字段** ⇒ 门一旦在真实夹具上产出通用形态码，
>   黄金比较**无处登记**（本轮未改 manifest）。
> - **E4.5（新登记）**：`word`/`cell` 粒度 span 与 `table_regions`/`table_cells`、**表格抽取**、**XLSX 进 OCR**（`page_kind='sheet'` 今天根本不产生）。
>   理由：E4.3 的验收是五条门；表格抽取是另一个数量级。**门算法只读 span/region 而不假设 kind** ⇒ `kind='cell'` 与 `table_regions` 出现即自动纳入 ②③④，**零后续改动**。
> - **E5**：门③ 的两条**检出面边界**（VLM 原文**任意位置**出现同值即视为覆盖 ⇒ 会掩盖"值在、位置错/该抽未抽"；
>   本地 token 出现在 VLM 原文而**结构字段为空**时门③ **不报**——属 E5 的字段抽取缺口）；投影缺失的存量文档续跑仍会落"未评"
>   ⇒ 读路径应按 bundle 组装、不再依赖门自证回填。E5.4 消费 `decision`/`blocking_codes()`，E5.2 消费 `reread_pages()`；
>   **门不发起重读 run**；E5 若自行写 canonical **必须复用** `upsert_conflicting_canonical_fact`（否则撞 active 唯一索引）。
> - **E8**：`stats.quality` 无按页/按码 SQL 索引（异常量或查询需求上升时升级为第 11 张追加型表，需同时改三处他人冻结断言）；
>   **低于 `min_confidence=0.35` 的本地行不入库** ⇒ 门③ 的死角（可选 E4.5 补计数）。

## Task E4.4：存量文档证据回填

**目标**：旧任务可查看，但不伪造不存在的坐标和置信度。

**主要文件**：

- Create: `backend/app/services/evidence_backfill.py`
- Create: `tests/test_evidence_backfill.py`

**实现步骤**：

- [x] `ocr_text` 按行生成 legacy span，未知 bbox 为 null。
- [x] `extracted_fields` 生成 legacy FactCandidate，source 标 `legacy_projection`。
- [x] 不把整体 ocr_confidence 伪造成字段级置信度。
- [x] 支持按合同批量回填、断点续跑、幂等。

---

> **完成记录（2026-11-22）**：commit `105dcba`（回填服务 C1–C2）、`bfec9cc`（批量/续跑/CLI C3）。
> 新增 `services/evidence_backfill.py`、`scripts/backfill_evidence.py`、`tests/test_evidence_backfill.py`（64）；
> 改 `services/evidence_ingest_service.py`（**两个加性参数**，默认路径逐字不变）。
> **零 schema 变更**（`models/evidence.py` 与 `migrations/` **一字未动**）、**零新开关**（`MODE_KEYS` 恒 10）；前端零改动。
> 全量 `pytest tests -q` → **1758 passed / 15 skipped**（E4.4 前 1694/15）。
> 独立 Reviewer 结论：**通过（未发现阻塞问题）**。
>
> **头号裁决：不调用 `project_document`、不写 `CanonicalFact`**（E4.1 登记的"复用"**显式作废**）。
> 规划者给出三条 clobber 证据，经审查者独立复核：**② 按 span 重建 `ocr_text` 会丢空行、③ 把 `ocr_layout` 写成空
> ⇒ 存量 0-1 坐标被清空——这两条无条件为真**；① （丢 `__inferred_doc_type__`）**仅在调用方未把该键放进 `run_fields` 时成立**
> （**本计划原表述过度，此处更正**）。⇒ E4.4 的验收是"**不伪造**"，**绝不能以破坏旧列为代价**。
> **四条"不破坏旧列"保证**：源码 AST（旧列名只许出现在 `_legacy_payload_of`，**无任何属性赋值**，审查者用**植入突变源码**验证有牙齿）/
> 打桩 `project_document` raise **仍成功** / `legacy_row_snapshot` 前后七字段**逐字节相等** / **不写标记列**（保持 `{}`）。
>
> **"不伪造"的落地**：span 的 `bbox` 四值与 `bbox_source` **全 NULL**、`confidence` NULL；
> 候选**文档级** `present`、`confidence` **恒 NULL**、`source_span_ids` **恒 `[]`**；
> `ocr_confidence`（**文档级**）**绝不下放**（只进 `run.stats` + `confidence_scope="document"`）；
> **页轴只在可证时给出**（layout 行块拼接**逐字节等于** `ocr_text` 才算分页，否则 `page_count=0` + 容器页 + `page_axis="unknown"`）——
> 审查者自造五种"layout≠text"场景**全部回落容器页**，**没有**按 layout 猜边界。
> **零 `CanonicalFact`**：`CANDIDATE_STATUSES` 明确禁 `absent`/`not_found`（四态"只能出现在裁决上"）
> ⇒ **"票面没有"在 E4.4 一条都不写**；`absent`/`not_found` 的槽位集合由规则/E5 决定（回填不知道"要问什么"）。
>
> **内容身份而非文件字节**：`content_hash = sha256_spec({"scheme":"legacy_projection.v1","ocr_text_sha256":…})`。
> 理由：`sha256_file` 的纪律是"读不了就抛（**不伪造内容身份**）"，而**文件即使还在也可能被替换过** ⇒
> 用当前字节哈希会把旧文本绑到新内容上（**更隐蔽的伪造**）；统一 scheme 还保证"文件在/文件没了"两台环境得到**同一修订**。
>
> **回填 run 不跑质量门**（`stats` 无 `quality` 键）：五条门对"无坐标/无置信/纯文本页"**几乎全部 inert**
> ⇒ 会得到 `decision="ready"`，即"**没人量过任何东西被报成绿**"，与 E4.3"没查过绝不 ready"的纪律直接冲突；
> 而用 `page_count=0` 去换一个颜色等于**为了要颜色篡改页数**。
>
> **实现者自审发现并修掉一处真实缺陷**：`claim_run` 的 `_utcnow` 实为**本机墙钟** ⇒ 陈旧判定在 UTC+8 下要 **8.5 小时**才成立、
> **断点续跑形同失效**（与 E1.2 的时区缺陷同类）。已改为复用写入方时钟，并配**承重用例**
> （审查者复核：**换回真 UTC 实现则该用例失败**）。
>
> **登记给后续 Task**：
> - **E5/E8**：`project_document` 的**三条 clobber 路径**（pop 后读内部键、按 span 重建文本丢空行、layout 写空）——
>   E5 若真要重投影**必须先修它们**。
> - **E5**：`run_kind=='legacy_projection'` **或** run 缺 `stats.quality` ⇒ 视为 `gate_ran=False` ⇒ **按"没查过"处理，绝不 ready**；
>   引用必须看 `page_count==0` **抑制容器页号**；
>   **页行只存在于有行内容的页**（可证分页下"整页全空行"不建页行，会出现 `page_count` 与页行数不一致——审查者已探针复现）；
>   E5.3 的旧列名扫描扩面时按 `LEGACY_BACKFILL_READER_FUNCTIONS` 白名单豁免。
> - **E5/E6**：有修订但旧列又变的文档（`--include-with-revision` 保留开关位、本轮显式拒绝）。
> - **E8**：`evidence_ingest_service._utcnow` **名实不符**（与 `evidence_projection._utcnow` 的真 UTC 不一致，今日各模块自洽）；
>   CLI 的 `--allow-non-test-database` 是**新的逃生口**（既有闸门无豁免）⇒ 建议复用 `db_safety` 常量并在 `--apply` 时打印醒目审计行；
>   并发对同一文档回填会撞幂等键唯一约束（单写者运维工具，需要时加 savepoint 重试）。
> - **运营前置（未完成）**：本机四个库 `documents` **全 0 行** ⇒ 目标库上的真实 dry-run（layout 形态命中率、`file_path` 存活率、全空行页占比）**必须重测并留档**再放量。

# Epic E5：规则驱动证据规划与判定接入

## Task E5.1：从 RuleSetVersion 编译 ExtractionPlan

**目标**：由规则决定找什么信息，而不是人工字段模板。

**主要文件**：

- Create: `backend/app/services/evidence_planner.py`
- Create: `backend/app/schemas/evidence_plan.py`
- Create: `tests/test_evidence_planner.py`

**实现步骤**：

- [x] 汇总 active RuleRevision 的 evidence_requirements。
- [x] 结合本体生成语义查询、候选文档类型、字段概念、币种/单位、聚合口径。
- [x] 条件字段也进入计划，不能只找断言字段。
- [x] 合并相同 need，但保留引用它的 rule ids。
- [x] 为每个 need 定义完成条件和风险等级。
- [x] 无法规划的规则生成 `evidence_plan_unresolved` Finding。

> **完成记录（2026-11-22）**：commit `2047457`（纯核与落库 C1–C2）、`c6257be`（接线与守卫扩面 C3）。
> 新增 `schemas/evidence_plan.py`、`services/evidence_planner.py`、`tests/test_evidence_planner.py`（40）；
> 改 `prompt_templates.py`（+2 模板键）、`models/rule_lifecycle.py`（`FINDING_TARGET_KINDS` +`"need"`）、
> `services/ontology_resolver.py`（+只读 `registry_view`）、`services/review_service.py`（1 处 hook）、
> `tests/test_page_evidence_ingest.py`（守卫**纯扩面**）。前端零改动。
> **零 schema 迁移、零新开关**（`MODE_KEYS` 恒 10、无新 KNOB）、批次 20 是结构常量。
> 全量 `pytest tests -q` → **1798 passed / 15 skipped**（E5.1 前 1758/15）。
> 独立 Reviewer 结论：**通过（未发现阻塞问题）**，3 项修订已做。
>
> **现状取证（修正了两处任务书/计划的表述）**：
> ① `evidence_requirements` 子键闭集 `{need_id, object_type, doc_type, field, aggregate, value_type, unit}` —— **没有 `currency`**
> （币种取 side 或规则级）；`need_id` 须匹配 `NEED_ID_RE = ^need\.[a-z0-9_]+(\.[a-z0-9_]+)*$`；`evidence_requirements` **参与 AST 哈希且顺序不敏感**。
> ② **`e21_warn_evidence_requirement_unmapped` 早已在编译期被消费**（`rule_compiler_stages` 映射为 `evidence_plan_unresolved`），
> E3.1 也对"缺 object_type/field"发 `e31_evidence_plan_unresolved` ⇒ **E2.1/E3.1 的登记义务已履行**，
> E5.1 只加**计划期第三条**（target=need）。**三层并存不替代**。
> ③ E3.1 的 `evidence_needs` 是 E5.1 的**输入**——但**输入源以版本成员的不可变 AST 为准**：
> `legacy_v0` 由 E1.4 回填且 `publish_run_id=None`、**不产 `RuleExecutionPlan` 行**，读计划工件会让 legacy 任务一条 need 都没有；
> 且 `evidence_needs` 仅 6 键，缺 roles/risk 所需的 side/condition/currency。**两条路径已加跨层等价钉住**（E3.1 改键则立刻变红）。
>
> **关键设计**：
> 1. **need 身份由 LLM 拥有**：`need_key ≡ evidence_requirements[].need_id` 原文，E5.1 **不生成、不改名**（黄金 **34 处声明 / 29 个唯一 need 逐字对上**）；
>    legacy 无 need_id 才走**内容寻址派生**（**无人工映射表**，红线 1）。`rule_digest` **只含规则侧** ⇒ 同版本两跑逐字相等、**跨 run 可对账**。
> 2. **语义查询由 LLM 生成，不设"省 Token"开关**（红线 4）；失败降级到**规则原文** + `query_source="rule_text_fallback"`
>    + risk ≥ medium + Finding。LLM **只能重述或细化**已有取值，新概念走 `novel_concepts`（登记 E6.3，**不自建别名表**）；
>    **被接受的细化值真的并入 scope**（审查者指出原先是"接受后无人消费"的死计算）。
> 3. **合并 ⇔ 同 `need_key`**、`ref_rule_ids` 有序去重、**风险取 max**；**同键异签名不静默合并**。
> 4. **`roles` 区分闸门与结论**（`assertion`/`condition`/`exception`/`declared`）——**条件字段必须进计划**，含 `exception` 抬 `high`。
>    **更正**：黄金 `need.expense.form_amount` 实际**只有 `condition`**（**我计划里的括注写错了**，实现者"以现实为准"正确）。
> 5. **完成条件逐条承接 E4.4 的四条硬契约**（`gate.require_gate_ran`／`legacy.projection_status="not_found"`／
>    容器页抑制／页行契约），并**明确登记"JSONB 不保序、消费方不得依赖键序"**。
> 6. **`publish_run_id` 为 `None` 时（legacy_v0）不发 Finding 但记账**（`findings.skipped`）；**拒绝**把 `RuleFinding.run_id` 改成可空。
>
> **登记给后续 Task**：
> - **E5.4（重要）**：`object_scope["query_source"] != "llm"` ⇒ **视为"没查过"、不得 ready**。
>   该读点目前**只在代码里**（`grep query_source docs/` 零命中）⇒ E5.4 实现者按任务书工作**有漏消费风险**，必须写进其要求。
> - **E0.2 owner**：增 `expect.evidence_plan.unresolved_needs[]`，并登记**计划期 unresolved 的"规则级代理"判据**
>   （"声明它的规则没有任何带 `field` 的侧"）。审查者给了两个反例：(a) 需求字段无人断言但规则别处有字段 ⇒ 不报；
>   (b) 同 need 由"无字段侧规则"与"有字段侧规则"共同声明 ⇒ 不报且 `primary` 取最小 `(rule_key,ordinal)`。
>   它**不是为过测写死**（更严的 need 级判据会误伤黄金），但必须登记。
> - **E5.2/E5.4 接口**：E5.2 只读 `semantic_query`/`object_scope`/`completion_condition`；E5.4 只写 `status`/`attempt_count`，
>   写 canonical **必须复用** `upsert_conflicting_canonical_fact`（否则撞 active 唯一索引）。
> - **E8.2 退役前置**：以"模板派生的 need 数 == 0"作为人工字段模板退役的度量（E5.1 不读 `ocr_extra_fields`/`ocr_extract_instructions`）。

## Task E5.2：实现基础证据检索与定向多模态重读

**目标**：先检索已有证据，只有缺失/低置信/冲突时才重读原图。

**主要文件**：

- Create: `backend/app/services/evidence_retriever.py`
- Create: `backend/app/services/targeted_vision_reader.py`
- Create: `tests/test_evidence_retriever.py`
- Create: `tests/test_targeted_vision_reader.py`

**检索层次**：

1. 精确/别名/规范字段；
2. 原文关键词与表格结构；
3. 语义召回；
4. 锚点邻域；
5. 高分辨率区域 VLM；
6. 逐页全量语义读取；
7. 最后才 escalated。

**实现要求**：

- [x] 重读产生新的 OcrRun/FactCandidate，不覆盖旧证据。
- [x] 每次升级记录触发原因和成本。
- [x] 对长文分页，不截断到前 4000 字后静默结束。
- [x] `USD 1,234.50` 拆成 amount/currency，同时保留 raw。
- [x] `not_found` 与 `absent` 必须区分；没有 JSON key 不能等价于票面不存在。

> **完成记录（2026-11-22）**：commit `51046bc`（七层检索与重读）、`2752dd0`（接线与守卫扩面）。
> 新增 `services/evidence_retriever.py`、`services/targeted_vision_reader.py`、
> `tests/test_evidence_retriever.py`（42）、`tests/test_targeted_vision_reader.py`（12）；
> 改 `prompt_templates.py`（+4 键）、`evidence_ingest_service.py`（**仅** `persist_spans(ordinal_offset=0)` 一个加性参数）、
> `review_service.py`（1 hook）、`tests/test_page_evidence_ingest.py`（守卫**纯扩面**）。前端零改动。
> **零 schema 迁移、零新表、零新 mode 键**；五个冻结断言（`MODE_KEYS=10`/`EVIDENCE_TABLES=10`/`TRIGGER_SPECS=5`/
> `ALL_TRIGGER_SPECS=6`/`COMPILER_PROMPT_KEYS=12`）**全部未改**。
> 全量 `pytest tests -q` → **1852 passed / 15 skipped**（E5.2 前 1798/15）。
> 独立 Reviewer **首轮判「不通过」**（**6 项阻塞全部真实**），修复后通过。
>
> **现状取证**：E5.1 的 need **零生产消费方**（`review_service:630` 丢弃返回值）；门的 `reread_pages()` **全库零调用**；
> 七层里只有 ①⑥ 各半个、②③④⑤⑦ 全为零。**E5.2 是第一条读 `ExtractionPlan` 的生产代码**。
>
> **关键设计**：
> 1. **停止条件是"产出可接受证据才停"**（不是"命中就停"）：`accepted ⇔ present ∧ 值非空 ∧ 无低置信标记 ∧
>    门对该槽无 `blocking_codes()` ∧ 非 legacy 投影 ∧ 质量基线 run 有 `stats.quality``；命中但低置信/冲突 ⇒ **继续升级**。
>    `risk_level=high` **只放大预算、不改判据**。
> 2. **成本记账领域中立、不货币化**（17 闭键 + `est_tokens=ceil(chars/4)`）；图片用计数作代理；
>    **绝不引入单价/供应商价格表**（红线 1，有守卫断言）。权威账本在 `ocr_runs.stats["retrieval"]`（不建表）。
>    **逐次升级**记 `escalation_log[{from,to,reason_code,cost}]`（**不去重**）。
> 3. **`absent ⇔ 六布尔全真 ∧ searched_rows>0 ∧ query_source=="llm" ∧ terms 非空 ∧ 无 legacy 字段命中**；
>    **`absent` 只算不写**（E5.2 **零 `CanonicalFact`**）。**"没有 JSON key 不能等价于票面不存在"**落成代码。
> 4. **重读的四重"追加不覆盖"保证**：新 run／不可变守卫 + DB 触发器禁 UPDATE／
>    **span 用 `ordinal_offset` 偏移**（否则同 ordinal 会被**修订级指纹吞掉**）／**绝不调用 `project_document`、绝不写旧列**。
> 5. **金额/币种单一来源** = 门模块的 `extract_key_tokens`（**不写第二套正则**），与门比较键**同源等价**（用例钉死）；
>    `raw_text` **逐字**。
>
> **审查打回的 6 项阻塞（全部真实，其中 4 项违反我的裁决）**：
> ① **⑤ PDF 区域裁剪在生产路径上永远返回 None** —— 传 `vision.Box` 而 `box_of()` **只收 list/tuple**
>    ⇒ **整条裁剪能力死掉**（单元用例只传 list、集成只走页图 PIL 路径 ⇒ 无人覆盖）。已兼容 `Box` 并补**真 PDF 集成用例**。
> ②③④ **`absent` 在三种情形下仍成立，直接违反 Q6**：**legacy 投影**（且 `legacy_skipped` 在字段匹配**之前**自增
>    ⇒ 计的是全修订行数、**不能用于字段级判据**）／need **无声明字段**／**门报同字段多页冲突**；
>    且 `ESCALATION_REASONS` 里 `conflict_unresolved`/`illegible_unrecoverable` **全库零生产者**（只有 4 值会被 emit）。
>    已逐条修，并让**每个码都有真实生产者**。
> ⑤ **`quality_run` 的修法引入"陈旧质量掩蔽"（违反 R2）**：会跳过**更新的**无 quality/失败基线 run
>    ⇒ "最新基线 run 没跑门"仍可判 `absent`。已收口到 `base_run()` 且它没 `stats.quality` 即返回 None。
> ⑥ **接线未注入 client ⇒ ③⑤⑥ 不可达，且把"没接线"记成 `provider_failure`**（伪装成供应商故障）。
>    已注入并提供**诚实的** `client_unavailable`（确定性层照常工作）。
> 另修 7 项：`>200` 行截断**不进穷尽判据**（尾部从未进语义层却宣称"票面没有"）／升级且零新证据不写 run／
> 无逐次 from-to-cost／同事务打平排序不是时间序（父指针可能指错）／两条写路径校验面漂移／词表守卫只扫部分函数／一处无牙断言。
>
> **登记给后续 Task**：
> - **E5.3/E5.4**：`absent` 的**写者只有 E5.4/人工**；E5.4 消费 `outcome.status`/`reason_code` 写
>   `ExtractionNeed.status`/`attempt_count`，写 canonical **必须复用** `upsert_conflicting_canonical_fact`。
> - **E4.5**：**低于 `min_confidence=0.35` 的本地行根本不入库** ⇒ 唯一恢复路径是 L5 对该**区域**重读，而 L5 依赖 bbox
>   ⇒ **无 bbox 时该内容不可恢复**（本轮把后果落成 `geometry_unavailable` 判据与"只有图页才升级"的口径）。
> - **E5.5**：真模型黄金端到端（本轮只取证"形态可满足"）。

## Task E5.3：Evidence Bundle V2 与不可变 Citation

**目标**：判定引用 fact/span ID，而不是模糊字段名包含匹配。

**主要文件**：

- Modify: `backend/app/services/review_evidence.py`
- Modify: `backend/app/services/review_judge.py`
- Create: `tests/test_review_evidence_v2.py`

**V2 citation**：

```json
{
  "fact_id": "...",
  "span_ids": ["..."],
  "document_revision_id": "...",
  "page": 2,
  "bbox": [0.1, 0.2, 0.8, 0.3],
  "raw": "共计美元 USD 1,234.50",
  "normalized": {"amount": 1234.50, "currency": "USD"}
}
```

**验证门**：

- [x] fact/span/document revision 必须存在且属于当前案件。
- [x] normalized value 可从 raw + conversion chain 重放。
- [x] 数值/日期/聚合 checks 用 CanonicalFact 重算。
- [x] 不允许字段名包含关系成为最终审计证据；只能用于候选召回。
- [x] 旧 bundle 在开关关闭时继续兼容。

> **完成记录（2026-11-22）**：commit `47819ca`。
> 新增 `tests/test_review_evidence_v2.py`（46）、`tests/fixtures/evidence_bundle_v2_off_reference.json`（**在 HEAD 上冻结**）；
> 改 `review_evidence.py`、`review_judge.py`、`review_service.py`（1 处传参）、`prompt_templates.py`（+`review.judge_system_v2`）、
> `evidence_retriever.py`（+`replay_normalized`）、`tests/test_page_evidence_ingest.py`（守卫**纯扩面**）。前端零改动。
> **零 schema 迁移、零新表、零新 KNOB、零新 mode 键**（复用既有 `review.evidence_bundle_v2_mode`）。
> 全量 `pytest tests -q` → **1898 passed / 15 skipped**（E5.3 前 1852/15）。
> 独立 Reviewer 结论：**有条件通过**（21 条自建探针，含**独立双跑**证 `off` 逐字节、**类级属性变 raise** 证不读旧列、SQL 监听证零证据表写入），1 项阻塞 + 6 项一并修已全部处理。
>
> **现状取证**：**"模糊字段名包含匹配"的确切位置是 `review_evidence.py:356-369`**（`resolve_citation` 内 `normalize_field_name` **双向 `in`**）；
> **只有这一处污染审计链**（`resolve_operand` 无包含匹配；`candidate_keys` 只做单位/括号等价召回）。提示词层也鼓励包含匹配。
> **前端零 citation reader**（`detail` 全量泛化渲染）⇒ 形状变更不崩。`review.evidence_bundle_v2_mode` **已存在且在 `MODE_KEYS` 内**。
>
> **关键设计**：
> 1. **"不伪造"是结构性的，不靠过滤**：提示词**只索取** `{fact_id, span_ids?, rule_field}`；
>    `page`/`bbox`/`raw`/`normalized`/`document_revision_id` **一律由投影器写**，**模型自报值不采用**；
>    **容器页** ⇒ `page: null` + `page_suppressed`；**bbox 四个全非 NULL 才给**（**绝不用页尺寸推**）。
> 2. **门④三条机制叠加**：契约面（V2 **永不调用** `resolve_citation`）／**AST 按数据流污点溯源**（包含比较只许在召回函数）／
>    留痕面（resolution 键闭集**无 `resolved_via`**）。与 E5.2 的 L2 划界：L2 是**原文行**匹配（召回），**只能产出 `fact_id`、不能直接成为 citation**。
> 3. **跨租户与跨合同共用同一码**（**不给出存在性预言机**）。
> 4. **`off` 四道证明**（照 E4.2 先例）：**在 HEAD 上冻结 reference**／8 个 V2 入口 patch 成 raise／SQL 监听不出现证据表名／**V1 六函数 AST 哈希冻结**。
> 5. **零迁移**：复用既有 `detail["judge"]` + `citation_contract_version=2`，**不新增顶层 detail 键**。
>
> **审查打回的 1 项阻塞 + 6 项一并修**：
> - **`shadow` 档遇证据索引加载失败时崩溃** ⇒ 异常冒到宽 `except`，该任务**此后不再有任何 LLM 判定**，
>   与同函数"如实退回旧链路（**绝不静默**）"的意图**正好相反**；已改为**无条件退回 off** 并补回归用例。
> - **门③"操作数只来自 DB"不是结构性的**：纯标量 check（`left: 999999`）**一个证据行都没读却能通过**，
>   **直接掏空 Q5 裁决**；已加 `check_left_not_evidence`/`check_not_evidence_backed` **结构化门**。
> - **门④ AST 面只认字面形态**，局部别名可绕过（**而仓库自己的 `recall_facts_v2` 正是别名形态**）；已改为**数据流污点溯源**。
> - canonical 取值只按字段名字面命中（`价税合计（元）` 取不到）且**看不见 `slot_key` 的页/表作用域** ⇒ E5.4 一旦产生页级 canonical 就会漏；
>   已改为同一套等价 + slot 解析，无法判定时**显式报错而非静默回落候选**。
> - 截断先于错误收集（被砍条原因全丢）／check 失败码无闭集且靠字面量跨模块耦合／修订查询 N+1；均已修（后者有用例断言"**恰好 1 条**查询"）。
>
> **R3「触即迁」的顺带收益**：**V2 判定链路不再 import `graph_review_service`**
> ⇒ V1 的 `iter_signature_roles` 那份**手写签字角色/否定词表**（红线 1 的历史包袱）在 V2 路径上**整块消失**；
> 印章/签字类事实改由候选原文 + LLM 语义判定 + 引用门承担。量化手段是 `shadow` 档的 `v2_shadow` 差异指标。
>
> **登记给后续 Task**：
> - **"`off` 逐字节同旧"的适用范围**：`report.as_dict()` 新增 **5 键**且**被持久化进 `summary["judge"]`**
>   ⇒ 落库 JSON **不是逐字节同旧，是加法变更**。真正的逐字节范围是：V1 证据包／提示词／`detail` 与 `detail["judge"]` 键集／
>   结果行／既有 15 个 summary 键值（均由冻结 reference 逐字断言）。
> - **`shadow` 指标的能力边界**：它只量化"V1 已有的引用能否在 V2 证据面**召回**并过门①②"+ checks 可否按证据行重算 +
>   bundle 级 `legacy_only`/`replay_unavailable`/`stale_facts`；**没有判定翻转计数、不用 V2 提示词（零额外 LLM 调用）、样本有偏**
>   ⇒ **R3 的"canary 前用 `v2_shadow` 量化 `签字角色:` 消失"做不到**。
>   登记：**canary 后补"V1 fail / V2 would pass"观测**（需真模型输出）。
> - **E5.4/E5.5**：`CanonicalFact` 在 E5.3 **只读**（AST + 运行期双证），`absent` **永不写、永不判**；
>   终态判定与 canonical 落库归 **E5.4**（必须复用 `upsert_conflicting_canonical_fact`）；真模型端到端归 **E5.5**。
> - **E8**：`normalization` 仍无 DB CHECK（靠注册表 + 生产者扫描守）；`project_citation` 对**闭集外**的未知键不采纳也不记账。

## Task E5.4：证据缺口闭环，晚于重读再判 unverifiable

**目标**：把“字段缺失→无法核验”改为“缺口→检索/重读→终态”。

**主要文件**：

- Modify: `backend/app/services/review_intent.py`
- Modify: `backend/app/services/review_service.py`
- Create: `backend/app/services/evidence_gap_resolver.py`
- Create: `tests/test_evidence_gap_resolution.py`

**流程**：

```text
intent 需要证据
→ plan need 未完成
→ retrieve/reread
→ quality gate
→ evidence ready / awaiting_evidence / escalated
→ 才进入 judge
```

**要求**：

- [x] 缺材料进入 `awaiting_evidence`，不要求人替模型直接判 pass/fail。
- [x] OCR/provider 故障不能产生错误确定性结论。
- [x] 已有确定性结论在 LLM 验证失败时仍按现有护栏保留并标复核。

> **完成记录（2026-11-22）**：commit `caa9538`。
> 新增 `services/evidence_gap_resolver.py`、`tests/test_evidence_gap_resolution.py`（30）；
> 改 `evidence_ingest_service.py`（新增唯一入口 `upsert_canonical_fact` + `_supersede_slot` **加性扩参**）、
> `evidence_planner.py`（只读 `version_asts`）、`review_intent.py`（+`need_keys`，**payload 键集逐字节不变**）、
> `review_service.py`（1 hook）、`review_judge.py`（三态 gate + `escalate_result` 公共化）、`tests/test_page_evidence_ingest.py`（守卫**纯扩面**）。
> 前端零改动；**零 schema 迁移、零新表、零新 mode 键、零新提示词键**。
> 全量 `pytest tests -q` → **1928 passed / 15 skipped**（E5.4 前 1898/15）。
> 独立 Reviewer 结论：**有条件通过**，1 项阻塞 + 3 项一并修已全部处理。
>
> **现状取证（三条要求逐条对照）**：**`awaiting_evidence` 全库零生产者零消费者**（只作为常量存在）；
> 缺件今天在 `_check_completeness` 被**确定性判 `fail`** ⇒ **要求①完全不成立**；`intent ↔ need` **零关联**；
> **E5.2 的返回值被丢弃**（`review_service.py:697`）。**要求③今天已成立**。**要求②有真反例**：
> provider 故障使 need `escalated`，但 **judge 完全不知道** ⇒ 同 intent 照旧送审，只要模型引用包里**已有**事实就能返回 `pass`
> ⇒ **错误确定性 pass**。
>
> **关键设计**：
> 1. **三态 7 行真值表**（`ready`/`awaiting_evidence`/`escalated`），**全部复用既有事实**（`NeedOutcome`/门 `decision`/六布尔/`query_source`/legacy 契约），不新造判据。
> 2. **要求①**：`awaiting_evidence` 的 intent **不进 LLM 批次** ⇒ 人看到的不是"模型判不了"而是"**证据面缺什么**"；
>    人工动作 = **补材料/重跑**，**不要求人替模型判 pass/fail**（这正是任务书第一条要求）。
> 3. **要求②**：`escalated` **仍送审**（红线 4），模型给 `pass/fail` **一律不采信**；**provider 故障绝不冒充 `absent`**。
>    带**反例守卫用例**（同一桩在无 gap 报告时返回 `pass`、有报告时必须 `unverifiable`）。
> 4. **要求③**：护栏**只覆盖 `source=="graph"`**（**明确不扩面到 legacy**）；resolver 与 judge 走**同一实现**（`escalate_result` 单份）。
> 5. **`absent` 九条最严判据** + **canonical 写唯一入口** + `_supersede_slot` **加性扩参**（E4.3 路径零行为变化）。
> 6. **同一保存点**双写（注入异常 ⇒ 双回滚）；`off` 零读零写零 LLM；`shadow` 零写。
>
> **canonical 裁决真值表（Lead 追认的 6 行，含偏离）**：
> | # | 条件 | canonical | 依据 |
> | --- | --- | --- | --- |
> | 1 | 有可接受证据 | `present` | 观察到的事实（**解不出候选 ⇒ 不写**） |
> | 2 | 升级含 `conflict_unresolved` | `conflicting` | 门⑤ 冲突裁决（既有入口） |
> | 3 | E5.2 判过 `absent` ∧ 九条全真 | `absent` | 穷尽裁决（**唯一 absent 写者**） |
> | 4 | E5.2 判过 `absent` ∧ 九条缺一 | `not_found` | "查不全"的降级命名 |
> | 5 | E5.2 判 `escalated` | `not_found` | "没查全"⇒ 不冒充 absent |
> | 6 | 其余（`status=not_found` / 没有这一跑 / 没查过） | **不写** | **没有依据的裁决比不写更坏** |
>
> **审查打回的 1 项阻塞 + 3 项一并修**：
> ① **`shadow` 档不是"零写"** —— 把**未经 gate 过滤**的 `gap_report` 传给了降级路径，结果行 `detail` **多出 `evidence_gap`**
>    且取值是**误导性的空裁决**（`state=ready`）；这**违反 §1.3 与该文件自己的注释**，且会落库。已改传过滤后的 `gap_gate`
>    （形参统一改名，**命名即不变量**），并补"**shadow 与 off 在同一条验证失败路径上 `detail` 逐键相同**"的用例。
> ② gap 降级改判**不计 `overrides`**（摘要少报）；已补齐并把同类少报一并修。
> ③ `off` 档 summary 多一个空 `gap` 键（E5.3 冻结参考里零个）；已改**空值不入 dict**。
> ④ `present` 解不出候选时会写成"说 present 却不可引用"的裁决（**会让同槽候选全被拒**）；已改为**不写 + warning**。
>
> **偏离 2（Lead 追认）**：第 6 行**不写 canonical** —— 写一条没有依据的裁决比不写更坏。审查者独立验证后指出：
> **该机制判断正确**（写 `not_found` 确实会让同槽可引用行被 `not_selected_by_canonical` 拒收），
> 但 **`absent`/`conflicting` 同样会拒收** ⇒ 问题只被**缩小、未被解决**。
>
> **登记给后续 Task**：
> - **E5.5（重要，新风险）**：E5.4 写的 canonical（`absent`/`not_found`/`conflicting`）**会拒收同槽唯一可引用行**
>   ⇒ 必须用真模型验证黄金 `review.expense.remarks_missing` 的 `fail + citation` 路径**是否被撞墙**。
>   另：该黄金用例**在 manifest 与 `tests/golden/review/expense_remarks_missing.yaml` 中确实存在**，
>   真正缺的是**可执行执行器**（`app.services.golden_live_executor.run_case` 未落地）⇒ 所有 live 用例一律 SKIP；
>   E5.5 需**补执行器**并跑真模型（审查者原表述为"用例不存在"，实现者已更正）。
> - **能力边界（如实登记）**：`MAX_GAP_ATTEMPTS` **只是记账常量**（"至多 1 次页级定向重读"**未实现**，E5.2 内部已有一次 L1→L7 重读）；
>   `attempts=len(outcomes)` 是"每文档 outcome 数"而**非"检索 pass 数"**（3 文档一案 ⇒ `attempt_count=3`），待 E5.2 提供 run 级计数后对齐；
>   `plan_v2=on` + `bundle=off` 时 gating 生效但**引用审计面仍是 legacy 投影** ⇒ **切换顺序要求两者同档**（E5.5/E8.3）。
> - **E6/E8**：E5.4 写的 `absent` **会被 E4 投影消费**（`evidence_projection` 对 `absent` 执行 `fields.pop`），
>   而审查期写的 absent 会被**下一次**人工修正/ingest 投影用到 ⇒ **跨任务副作用**，需评估。
> - **E6.1**：`awaiting_evidence` 可能一次涌入几十条 ⇒ 收件箱应按 `reason_code` **聚类**（同 `material_missing` + 同 `doc_types` 一条）。

## Task E5.5：“共计美元”专项黄金验收

**目标**：证明新架构解决通用问题，而不是增加专用字段。

**禁止**：为发票备注栏、共计美元、某客户增加专用 Python 分支、关键词表或固定字段。

**测试场景**：

- [x] 规则要求检查共计美元，但 DocumentType 未预设该字段。
- [x] 基础 OCR 包含该文本，旧 extracted_fields 不包含。
- [x] planner 生成金额+币种 need。
- [x] retriever 或 targeted VLM 找到事实。
- [x] citation 指向正确页/span/bbox。
- [x] 金额与币种规范化正确。
- [x] 最终判断正确。
- [x] 修改字段清单不会导致原有关键字段回归。

> **完成记录（2026-11-22）**：Head `ec71b57` 之上，四个提交组
> **C1 黄金集口径修正 + 契约比较器**（`tests/golden/manifest.yaml` 改 1 个值、
> `tests/golden/live_expect.py`、`tests/test_golden_live_contract.py`）、
> **C2 八条离线机械证明与通用性守卫**（`tests/test_golden_e55_offline.py`、
> `tests/test_golden_e55_guards.py`）、
> **C3 live 执行器网关与驱动器**（`backend/app/services/golden_live_executor.py`（**唯一生产新增**，
> 120 行、零业务逻辑、零第三方 import）、`tests/golden/live_driver.py`、
> `tests/test_golden_live_executor.py`、`tests/test_golden_live.py` 改 2 处）、
> **C4 文档**（本节 + `tests/golden/README.md`）。**前三组零生产行为改动**（仅 C3 新增一个默认关闭的网关）。
>
> **A4 修订（Q8b）**：`review.expense.remarks_missing` 的 citation `normalized` 由
> 全角冒号（`备注：合计金额见明细清单`）改为**比较侧口径**（半角 `备注:合计金额见明细清单`）——
> 该键直取 `fact.normalized_value`，而检索线派生候选恒为比较侧（NFKC 折叠）。
> **只改这 1 个值**：不动 hash、不跑 `--update-manifest`、不动 `projection_gate`；
> 比较器仍是**逐字**比较（专门的用例证明全角/半角差异**照样判不等**，不掩盖 A4）。
>
> **三层交付边界（如实登记）**：① 可执行 live 执行器（三道门；默认 SKIP、零联网、零真实模型）；
> ② 八条场景的**离线机械证明**（18 条用例，Postgres `doc_review_test` + 脚本化模型 + 黄金样本）；
> ③ **只有真模型能证**的部分列为运营前置（见 `tests/golden/README.md` §6 与
> `tests/test_golden_e55_offline.py::MODEL_ONLY_CLAIMS`）：真模型是否生成金额+币种查询、
> 是否在语义召回/区域重读里**选中**那一条备注行、给出的引用与判定——
> 离线只能证"**选中即正确**"（引用可解析、值逐字、规范化可重放、门与判据成立）。
>
> **Q6 如实登记**：该备注行**不被检索层 ② 命中**（② 只认声明词或声明币种的 money 形态），
> 必须靠 ③ 语义召回 / ⑥ 区域重读；黄金用例 `review.expense.remarks_missing` 的
> 期望判定正是 `fail + 不可为空 citation`。
>
> **Q5 结论（E5.4 的墙）**：离线两档取证 —— `absent` / `not_found` / `conflicting` 三值
> **确实拒收**同槽唯一可引用行（`not_selected_by_canonical`），`present` **不拒收**，
> 跨文档**不干扰**。但**黄金路径上不成立**：`remarks_missing` 案的引用候选由 ③⑥ 产生，
> 其 canonical 走"**present**"档（门⑤ 无冲突、E5.4 不写 absent/not_found）；
> ⇒ "大概率不撞墙、边上会撞"的判断维持。**真结论只能由 live 给出**；
> **若真撞墙 ⇒ 修复归 E5.4/E8.3，E5.5 绝不自行加特例**（否则即红线 5）。
>
> **能力边界（如实登记，运营前置）**：`tests/golden/live_driver.py` 的 pinned 档若遇
> `ReviewVersionError`（版本图产出不了确定性结论）⇒ 退化为"计划 → 检索 → 缺口 → 判定"
> 四步直调，并把 `stage2_skipped` **显式**写进 `notes`（不得静默）。离线桩世界固定了
> 阶段2 的确定性结论源与阶段1/2.5 的模型客户端（与脚本化 LLM 同理），
> **整条 `_run_review_pipeline` 仍是真实现**（`notes` 无 `stage2_skipped`）。

---

>
> **Lead 复核补充（提交号 + 一处取证更正）**：
> 提交 **`5b7c655`**（C1 黄金集口径 + 契约比较器）、**`ca3a7a2`**（C2 八条离线证明与守卫）、
> **`09dce0f`**（C3 live 执行器网关与驱动器）、本提交（C4 文档）。
> Lead 亲跑全量：**`pytest tests -q` → 1983 passed / 15 skipped**（E5.5 前 1928/15；**skipped 未增加**）。
>
> **更正实现者报告中的一处取证**：实现者称"开发 Neo4j 未运行（`localhost:7687 Connection refused`）⇒ 无法前后计数"。
> **实测该结论有误**——Neo4j 一直在运行，只是**主机端口是 17687（容器内 7687）**；
> `docker exec doc-review-neo4j cypher-shell … "MATCH (n:RuleEntity) RETURN count(n)"` 得 **734**，与既有零增长基线一致。
> （**同一处端口混淆在本项目已发生两次**，已写进交接说明：**核对开发 Neo4j 必须用 `docker exec` 或主机端口 17687**。）
>
> **重要结论（本任务最有价值的一条）**：E5.4 登记的"canonical 会拒收同槽唯一可引用行"风险，
> 经离线实测确认**机制成立**（`absent`/`not_found`/`conflicting` 三值全部拒收，`present` 不拒收，跨文档不干扰），
> 但在**该黄金路径上不成立**——`remarks_missing` 案的候选由 ③⑥ 产生、canonical 走 **present** 档
> （门⑤ 无冲突、E5.4 不写 absent/not_found）⇒ 维持"大概率不撞墙、边上会撞"。
> **真结论只能由 live 给出**；若撞墙，**修复归 E5.4/E8.3，E5.5 未加任何特例**（加特例即红线 5）。
# Epic E6：统一例外收件箱与人工决策 UX

## Task E6.1：统一 Exception Work Item 后端投影

**目标**：前端只面对真正 escalated 的问题，不分别轮询规则、类型、检查项、绑定和审查结果。

**主要文件**：

- Create: `backend/app/services/exception_inbox_service.py`
- Create: `backend/app/schemas/exception_inbox.py`
- Create: `backend/app/routers/exceptions.py`
- Create: `tests/test_exception_inbox.py`

**Work Item 来源**：

- RuleFinding escalated；
- ontology collision；
- field binding conflict；
- evidence conflicting/illegible；
- review manual_review_required；
- knowledge promotion failure。

**每项必须包含**：原因码、已尝试次数、来源/证据、候选、置信差、影响范围、推荐动作、是否可批量、风险等级。

**API**：列表、详情、cluster、resolve、bulk resolve、revalidate、audit history。

> **完成记录（2026-11-23）**：commit `9b4d8d5`（读侧投影）、`99dc403`（七端点与处置委派）。
> 新增 `services/exception_inbox_service.py`、`schemas/exception_inbox.py`、`routers/exceptions.py`、`tests/test_exception_inbox.py`（61）；
> 改 `field_binding_service.py`（`find_conflicts` 改**委托** ⇒ 判据单一定义）、
> `contract_service.py`（`created_by=None` **加性 keyword-only**，仅审计归因）、`main.py`（+2 行）。前端零改动。
> **零 schema 迁移、零新表、零新列、零新 KNOB、零新 mode 键**（复用既有 `exceptions.inbox_v2_mode`）。
> 全量 `pytest tests -q` → **2044 passed / 15 skipped**（E6.1 前 1983/15）。
> 独立 Reviewer **首轮判「不通过」**，1 项阻塞 + 5 项一并修已全部处理。
>
> **现状取证（六类来源逐类）**：`RuleFinding` 的**九字段已全部在列上**；但 **③`field_binding_conflict` 只有函数**
> （零 API、零 Finding、零 Resolution、零审计，且 `promote_bindings()` 遇冲突**静默 `continue`**）；
> **⑧`knowledge_promotion_failure` 根本不存在**（E7.2/E7.3 未实现）；② 本体冲突**两处并存需合并**；
> **`RuleFinding.attempt_count` 无任何写者（恒 0）**；**"验证失败不能进入 accepted"今天不存在**（`mark_resolution_validated` 零生产调用者）。
> 前端今天**分别轮询** `/rules`（legacy `Rule.defects` 才是真入口）、`/doc-types`、`/check-intents`、`/reviews`、`/reviews/{id}/by-rule|by-doc`。
>
> **关键设计**：
> 1. **八值 source 闭集**；`wi1:<source>:<subject_token>` 身份 —— **id 用行身份、去重用指纹**（不得互换）。
> 2. **九字段"取不到就是 `null`，绝不编造"**：`attempt_count` **全源为 `null`**（①无写者；⑤③**语义不符**；
>    原值留在 `source_ref` 并标 `unavailable:semantics_mismatch`）；**`recommended_action` 绝无"码→动作"映射表**（红线 1，AST + 植入探针）。
>    `provenance["reason_code"]` **逐字来自源数据才算 `row`**，合成码一律 `derived:<判据>`。
> 3. **入箱判据**：① **`open` 非阻塞不入箱**；② 候选与联动 Finding **合并为 1 条**；④ **只收 `conflicting/illegible/truncated`（`absent`/`not_found` 不入箱）**；
>    ⑤ 从 `plan.stats.gap` **逐字**取；⑥⑦ **一条结果行只进一个信号**（**结构性优先级**：E5.4 的等证据路径也写 `judge_errors`）；
>    ⑧ **零条目 + `no_producer` + `missing_producer` 标注**（**如实，不沉默**）。
> 4. **resolve 只委派、不构造源行**（AST 守卫）⇒ **零第二套写路径**；**③⑧ 一律 409**（**绝不新建写通道**）；
>    统一审计追加进既有 `audit_logs`（**追加非覆盖，零新表**）。
> 5. **"验证失败不能进入 accepted"**用**既有边 + 既有原因码**补上（**不扩 `FINDING_REOPEN_REASONS`**）。
> 6. **revalidate 三档**（`projection` 零写零 LLM / `deterministic` 同步纯确定性 / `rerun` ⇒ **202 + 既有 `replay_review`**，不在请求内假装完成）。
>
> **审查打回的 1 项阻塞 —— 正是我在设计裁决里点名的"收件箱藏真问题"失效模式**：
> **游标翻页在真实时钟口径下静默丢条目**：源表时间戳走 `server_default=func.now()`（Postgres 取**会话时区** = Asia/Shanghai ⇒ **本地 naive**），
> 而 `snapshot_at` 是 Python **UTC naive** ⇒ **恒差 +8h**；实测 `limit=2` 首页 2 条 + **第二页 0 条**，
> 且响应自相矛盾（item 的 `sort_at` 晚于 `snapshot_at`）。**任何"DB 时区在 UTC 以东"的部署，第 2 页起会丢掉最近 offset 小时内更新的全部条目。**
> **为什么现有用例没抓到**：用例**手写**了 Python UTC 时间戳 ⇒ **照实现的口径造数据才通过的**。
> 修法（三层，比"只调时钟"更稳）：`db_now()` 取 DB 时钟（读不到**显式告警**回退，不静默）+
> 快照取 **`max(DB 时钟, 本次读到的最大行时间)`**（top-K 有序 ⇒ 被截断行必不超过已读最大值 ⇒ **可证无损**，
> 且对"Python 写的行 / DB 写的行"混用时钟也成立）+ `CURSOR_VERSION` 升版并**显式拒收旧口径游标**（宁可让客户端重翻，不静默丢）。
> 另 5 项：bulk **不校验自己宣告的 `bulk_ready`**（并顺带修掉"既有入口抛 `ValueError` 会越过循环、丢掉 `atomic`/`committed` 信息"）／
> 非原子来源的 409 文案谎称"已整体回滚"而**前半已提交**（已改文案并增 `atomic`/`committed_before_failure`，**不改既有服务的 commit 语义**）／
> 死分支（两分支体逐字相同）／**五处"永远为真"的脆弱断言**（`assert X if False else True`、自比较、SQLAlchemy **私有** API、
> 词表守卫**只认 CJK**（英文业务词表 0 命中）、AST **只数 `ast.Name`** 会漏属性调用）。
>
> **登记给后续 Task**：
> - **E6.3（必须）**：前端契约**必须置顶展示 `no_producer`/`unavailable`** —— 否则"只渲染 `items` 的前端会把 `no_producer` 读成没问题"，
>   **这正是收件箱最危险的失效模式**；并注明 ⑧ 的语义拉伸（`alias_write_skipped` 挂在 `knowledge_promotion_failure` 名下）。
> - **后续任务**：E5.1 的 `plan.stats.planner.findings.skipped`（legacy_v0 无编译 run ⇒ 不写 Finding 行）**在收件箱不可见**——
>   **不在 E6.1 硬塞**（无行身份 ⇒ 会破坏 8 值闭集与"id=行身份"），已在响应 `notes[]` 明示，需另立 source 值。
> - ② 的联动归因受 ① top-K 影响（① 被截断时 ② 静默退化为 `candidate_only`，而 `truncated_sources[]` 只标 `rule_finding`）；
>   ⑤ 的身份直取有 **200 行上限**（历史条目超出后重验/审计会 404）；`recommended_action` 守卫抓不到 `if/elif` 链与 `dict(zip(...))` 形态。
> - **E8**：`audit_logs` 无 `(target_type,target_id)` 索引 ⇒ 若审计成为主视图需迁移加索引（本轮显式不做）。

## Task E6.2：实现规则 Finding 聚类与差异确认页面

**目标**：把“逐条看规则”改为“同类问题一次决策”。

**主要文件**：

- Create: `frontend/src/pages/ExceptionInboxPage.tsx`
- Create: `frontend/src/components/RuleFindingDiff.tsx`
- Modify: `frontend/src/api/client.ts`
- Modify: `frontend/src/App.tsx`
- Create: `frontend/src/pages/ExceptionInboxPage.test.tsx`

**UI 要求**：

- [x] 顶部只显示需人决策数，自动处理显示摘要。
- [x] 按语义簇显示“37 条同类，只需决策一次”。
- [x] 展示原文↔候选 AST 差异、失败验证点，不要求通读全部 JSON。
- [x] 动作：采纳自动修复、退回重编译、提供术语解释、编辑原文、风险豁免、拒绝。
- [x] bulk action 仅允许同 cluster、同推荐动作、同风险等级；可排除个例。
- [x] 操作后自动 revalidate；验证失败不能进入 accepted。
- [~] 支持撤销尚未发布的 Resolution。

> **完成记录（2026-11-23）**：commit `7d179dd`（契约镜像与客户端 C1）、`081b0af`（差异组件 C2）、`527bf44`（页面与路由 C3–C4）。
> 新增 `pages/ExceptionInboxPage.tsx`、`components/RuleFindingDiff.tsx` 及各自测试；改 `types.ts`、`api/client.ts`、
> `App.tsx`、`layouts/AppLayout.tsx`、`auth/permissions.ts`。**零后端改动**（`git diff --stat` 0 个 `backend/**`）、**零新依赖**。
> 全量 `npm --prefix frontend test -- --run` → **19 files / 160 passed**（E6.2 前 17/111）；`npm run build` 通过。
> 独立 Reviewer 结论：**有条件通过**（2 项阻塞已修）。
>
> **`[~]` = 部分满足，不得视为已完成**（见下方"部分未满足"一节）。
>
> **关键设计**：
> 1. **置顶完整性横幅在任何条目可见之前**（E6.1 硬要求）——否则"只渲染 `items` 会把 `no_producer` 读成没问题"，
>    而**这正是收件箱最危险的失效模式**；`no_producer`/`unavailable`/`truncated_sources` 三条告警带**后端原文**。
> 2. **不显示"自动处理 N 条"**（**没有字段可依据**——`scanned - items` 的差额是 ① 的联动合并、**或同槽位/同 need 折叠**、
>    以及每源 top-K 截断）⇒ 写死口径"**未入箱 ≠ 自动处理**"；`counts_exact=false` 常驻；**`sources[].items` 不得求和当总数**。
> 3. **按钮集合 = `item.allowed_actions` 逐字**（后端 `not in allowed_actions ⇒ 422`）；**前缀全部只读展示后端值**，前端**绝不自算**。
> 4. **`shadow` ⇒ 只读横幅 + 禁用全部写操作，但列表与详情照常渲染**（影子档的意义就是可预读）；**`off` ⇒ 整页"未启用"态**。
> 5. **验证失败不得 accepted**：红条 + `failed_stages` 表 + 条目移除 + 回执；**`reopen_skipped` 时如实显示"未打回"**；
>    `rerun` 的 **202 显示"已受理"而非"已完成"**。
>
> **审查打回的 2 项阻塞 —— 都是"界面在替后端说它没说过的话"**：
> ① **`passed=false` 但后端未打回时，横幅仍断言"已回到 open、候选已降级"**（从不读 `reopened`/`candidate_demoted`，
>    而**下一行描述里却打印** `reopened=false · candidate_demoted=false` —— **自相矛盾**）。后端**确实**会产出该组合
>    （无 pending Resolution ⇒ `not_applicable`；候选未 `accepted` ⇒ `candidate_demoted=false`）。已改为**按字段分派**
>    （打回与降级**各自成行**，字段缺失显示"—（后端未返回）"，**不再拿 `false` 充数**）。
> ② **`atomic=true` 的 409 上 UI 自加"不可回滚"，与后端"已整体回滚"直接打架**（页面同时渲染两句相反的话）。已按 `atomic` 分派。
>
> **更正一条因果记录**：不是"最常见簇 `bulk_ready` 恒 false"，而是
> **item 级恒 false（`recommended_action_not_allowed`）但簇级仍为 `true`**（`build_clusters` 的簇级 blockers 不含该码）
> ⇒ **整簇按钮会出现、提交必在后端 409 且零写入**。**用后端簇级 `bulk_ready` 裁决没错，错的是因果记录**。
> 本页已在簇卡片用后端值只读展示 **item 级** `bulk_ready`/`bulk_blockers` 便于提交前可见；**后端判据错位归 E6.1 登记**。
>
> **本轮如实登记的"部分未满足"（`[~]`）**：
> - **需求 ⑦ 撤销：部分未满足。** 八个来源的 `allowed_actions` **均不含 `undo`**，且 `revalidate` **恒不返回 `pending`**
>   （两条后端事实审查者已独立核证）⇒ 只有 ② 走**既有** ontology 端点，"**未消费即可撤销**"属**放宽但唯一可达**的表述；
>   ①④⑤⑥⑦ 一律 disabled + Tooltip 原文，**未在 UI 或注释里假装支持**；"尚未发布"在收件箱侧**无字段可判定**。
> - **需求 ③ 的"原文 ↔ 候选 AST 差异"无数据源**：`source_span`/`ast_diff` **全仓零生产者** ⇒ ① 如实降级并标注；
>   真差异只在 ④（`raw_text` ↔ `normalized_value`），名字级在 ②。
> - **需求 ④ 的"退回重编译"无对应动作**（`recompile`/`ast_patch` 不在 `FINDING_ACTIONS` 里）⇒ 只提示、**绝不映射**成别的动作（红线 1）。
> - **需求 ① 的"自动处理摘要"无字段可依据** ⇒ 只渲染 `sources[]` 原样表 + 写死口径。
>
> **登记给后续 Task**：
> - **E6.3/E6.4（后端）**：收件箱动作词表**缺 `undo`**（需求 ⑦ 的退出路径）；`revalidate` 端点**缺 `response_model`**（前端已有全可选类型兜底）；
>   503 应透出 `reason`（当前只有 `inbox_disabled`，规则集白名单场景无法区分）。
> - **E6.1（后端，登记项）**：`build_clusters` 的**簇级** blockers **缺 `recommended_action_not_allowed`**，
>   而 item 级有 ⇒ 簇级 `bulk_ready=true` 但提交必 409，**判据错位**（本轮零后端改动）。
> - **E6.3（前端契约）**：来源名旁注明 ⑧ 的**语义拉伸**（`alias_write_skipped` 挂在 `knowledge_promotion_failure` 名下）。
>
> **订正记录（2026-11-24，人工测试后）——上面第 1 条的最后半句（503 透出 `reason`）已闭环，并改掉一处"两种原因"的猜测文案**：
> 后端早在 E6.3 C3 就透出了 `reason`（`routers/exceptions.py::_gate`），但**前端从未消费**它：
> `ExceptionInboxPage` 的 `off` 态原文写"后端 503 目前不透出 `reason`（已登记）：本页只能原样展示 message + 列出两种可能"——
> 即"界面在替后端说它没说过的话"（本条登记的失效模式）。本轮补齐：
> ① 前端按 `detail.reason` **逐字展示 + 分档给处置**（`MODE_OFF` 去改档位、`KILL_SWITCH` 去关总闸、
> `SCOPE_MISS_*` 去清白名单、`DB_ERROR`/`NO_DB` 找运维），未知码**原样展示 + 明说未识别**（不回退成"大概是没开"），
> 后端未返回则如实写"—（后端未返回 reason）"；② `inbox_mode_reason` 的"如实边界"注释**写反了**，一并订正——
> 503 路径不传 `rule_set_id` ⇒ `canonical_rule_set=None`，故 `SCOPE_MISS_RULE_SET_NULL` **可达且恒发生**
> （该开关只要声明了**非空**规则集白名单，收件箱在该租户下就恒 503），不可达的是 `SCOPE_MISS_RULE_SET`。
> ③ 新增反向探针用例 `tests/test_exception_inbox.py::test_c1b_rule_set_allowlist_reason_is_reachable`
> （正向断言 reason 逐字 + **清空白名单后恢复 200/shadow**，否则用例会因"恒 503 也对"失去分辨力）；
> ④ 前端 T4/T4b/T4c/T4d 四条覆盖已知码 / 异档处置 / 未返回 / 未知码。
> **运维提醒（新增事实）**：给 `exceptions.inbox_v2_mode` 填非空 `rule_set_allowlist` = 把收件箱永久关在门外
> （收件箱是租户级视图，没有"某一个规则集"可传）；要限范围请用 `pipeline.tenant_allowlist`。

## Task E6.3：本体冲突、拒绝负知识与字段绑定治理

**目标**：合并文档类型/检查意图/字段绑定，但不让人维护别名表。

**主要文件**：

- Modify: `frontend/src/pages/DocTypesPage.tsx`
- Modify: `frontend/src/pages/CheckIntentsPage.tsx`
- Create: `frontend/src/components/OntologyResolutionCard.tsx`
- Modify: `backend/app/services/field_binding_service.py`
- Create: `tests/test_ontology_resolution_feedback.py`

**动作**：

- 合并为推荐概念；
- 作为新概念 provisional；
- 拒绝并保留 tombstone；
- 请求补样例；
- 冲突字段绑定选择适用范围/例外。

人工动作写 Resolution，服务生成 alias/binding 数据；UI 不提供裸别名表编辑作为主流程。

>
> **完成记录（2026-11-23）**：前端 C4/C5 已补齐，本 Task 完成。commit `7225c7f`（后端 C1）、`132fc05`（后端 C2）、`7a3b934`（后端 C3）、`6582ee1`（前端 C4）、`c65abf8`（前端 C5）。**`[x]` 即五动作与铁律均已落地。**
> commit `7225c7f`（C1 服务与八处缺陷）、`132fc05`（C2 字段绑定例外）、`7a3b934`（C3 契约与闸门）。
> 改 `ontology_resolver.py`、`check_intent_service.py`、`field_binding_service.py`、`exception_inbox_service.py`、
> `review_judge.py`、`routers/ontology_candidates.py`、`routers/exceptions.py`、`schemas/exception_inbox.py`；
> 新增 `tests/test_ontology_resolution_feedback.py`（24 用例）。**零 schema 迁移、零新表/列/mode 键/KNOB/提示词键**；
> **`frontend/**` 零改动**（C4/C5 归下一轮）。
> 全量 `pytest tests -q` → **2068 passed / 15 skipped**（E6.3 前 2044/15）。
> 独立 Reviewer 结论：**有条件通过**（2 项阻塞已修）。
>
> **现状取证（含一处必须限定的口径）**：别名表 UI **早已不可编辑**（E2.6 拆净：只读 Tag + `handleEdit` 剔除别名字段 +
> 4 个 DTO `extra="forbid"` + S1/S2/S3 三重 AST 守卫 + `OntologyAliasReadonly.test.tsx`）。
> **但有一处遗留裸别名编辑**：`UploadPage` 合同号"归一化"弹窗 → `PUT /api/contracts/{id}/aliases`（`alias_list`），
> 而 S2 按字段名 `{aliases, field_aliases}` 拦截**抓不到 `alias_list`** ⇒ **本轮只登记 E8.2**，
> 且完成记录的口径**严格限定为"本体注册表别名无裸编辑入口"，绝不声明"全系统无裸别名编辑"**。
> tombstone 今天**已存在**（`status='rejected_tombstone'`，**状态值不是表**）⇒ 不建表、不建列。
>
> **修掉八处既有缺陷 —— 其中两处直接让本任务的目标失效**：
> - **D2（最重要）**：发布门允许集只有 `("matched_existing","active","provisional_active")`，而 `RESOLVED_STATUSES`
>   （含 `merged`/`new`）**零消费者** ⇒ 人工 `provide_term` 后该 run **仍被判阻塞发布** ⇒
>   **"合并为推荐概念"对流水线完全无效（直接违背红线 2）**。已对齐，且**未裁决的 `observed` 仍阻塞**（**不整体放水**）。
> - **D1**：`merge_intent` 无条件 INSERT 撞唯一约束 ⇒ 合并**已被编译器观测过**的检查项（**正是本页要治的场景**）**500**。已改走幂等收据。
> - D3 写字段别名**静默丢 `aggregate=SUM`**／D4 可并入非 active 概念／D8 field 的 undo **没删别名却显示已撤销**／
>   D5 例外列**读侧有语义、零写者**／D6 `promote_bindings` 三处静默路径**不可观测**／
>   D7 本体 resolution **无 mode 闸门**（shadow 档仍写 live 注册表，**违反 §1.3**）。
>
> **计划外另修三处同族既有缺陷**（不修则本任务目标不成立）：`self_canonical`/`self_registry_id` 与 `prior_observations`
> **从规划循环泄漏到落库循环** ⇒ 把**别的概念名**写到候选、把**别人的计数**写到 `observation_count`
> ⇒ **概念过早晋升 `active` 并建出 live 注册行**（实测：只被观察 **2 次**的概念因被写入别人的 **9** 而在下一 run 变 active）。
> **修法不是逐个补变量，而是把逐 ref 状态量钉进一条冻结记录**（`_PlannedRef`）⇒ **消除这一整类缺陷**，
> 并新增**同口径 AST 扫描 + 植入探针反证**的守卫。第三处：`_load_registry` 跳过 rejected 行 ⇒ INSERT 撞唯一键（500/502）。
>
> **审查打回的 2 项阻塞**：① 同类陈旧泄漏 `prior_observations`（**已消除整类**）；
> ② **C3 给 `revalidate` 挂 `response_model` 静默丢掉了既有字段 `undo_resolution_id`（回归）** ——
> 审查者用 FastAPI **真实序列化路径** `route.response_field.validate(body)` 证明该键消失，而现有测试未覆盖
> ⇒ **2061 全绿也照样丢字段**；已补声明（**不用 `extra="allow"` 兜底**）并加断言。
> 另修 6 项：`undo` 可点到失败 + 撤销后赢家状态不自洽／③ 的 undo 委派异常类型不一致／
> `_fail` 直通面过宽／`new_provisional` 复用非 active 行／⑤ 收据不复用联动 Finding 不收敛（**"第二次不再需要人"有缝**）。
>
> **Lead 裁决（①b 目标可用性）**：发布门除状态外**还要求注册目标存在且 `active`` —— **保留，方向正确**
> （**解锁到引擎用不了的目标比阻塞更糟**），但它是**未登记的行为变更**（field ref 的归属文档类型缺失/停用时，
> `provisional_active` 由放行变为阻塞，**可能让原本可发布的 run 变红**）⇒ 已改 docstring 与行为一致、
> **两侧都补测**（目标可用 ⇒ 放行／不可用 ⇒ 阻塞／恢复 ⇒ 再次放行），并在本记录登记该行为变更与风险。
>
> **登记给后续 Task**：**C4/C5（前端，下一轮）**：卡片与两页嵌入、`ExceptionInboxPage` 的 `source_ref_digest` + `rule_field` 选择器、
> ⑧ 的语义拉伸注记、以及 Q7 第四层"**面枚举断言**"；**E7.1** `scope` 只支持 `doc_type`；
> **E7.2** `request_sample` **不自动闭环** 与 tombstone 重复命中告警；**E8.2** 合同号 `alias_list` 遗留入口；
> **E8** `off` 档仍可写本体（与 shadow 的不对称）与 `audit_logs` 无索引。
> **如实登记的边界**：`existing_mapping_differs` **生产不可达**（与 `conflict_group` 同源同一次 DB 状态，先被后者命中；
> **该情形现在进 ③ 收件箱，更好**）⇒ docstring 已改为**不再宣称"三处静默路径全部生产可达"**；

>
> **前端补充（C4/C5，`6582ee1`/`c65abf8`）**：新增 `components/OntologyResolutionCard.tsx`（嵌入 `DocTypesPage` 可展开行 + `CheckIntentsPage` 页面级）
> 与"**面枚举断言**"（Q7 第四层）；收件箱 ③ 补 `source_ref_digest` + `rule_field` 选择器；⑧ 语义拉伸注记两处逐字。
> `npm --prefix frontend test -- --run` → **21 files / 200 passed**（E6.3 前 19/160）；`npm run build` 通过；`git diff --stat -- backend` = **0 个文件**。
> 前端独立 Reviewer 结论：**通过（未发现阻塞问题）**（12 条自建探针）。2 项已修：
> **面枚举的"防空转"原是全局计数 ⇒ 删掉整面仍全绿**（已改**逐面非空 + 面名逐字固定**，**删面即红**）；
> 边界口径原写"无论在哪一面"**偏宽**（已扩面 5→9 并**如实收窄声明**）。
> 另修 4 项：`scope` 改为**读后端 `allowed_scopes`**（**让数据决定可选项**）、`promoted_alias` **真的渲染**（Q1 的产物视图）、
> `readOnly` 死参数真的用上 / `destroyOnClose` 废弃 API / `rowKey` 撞 key、脆弱断言改 **ARIA/键盘语义**（不依赖 rc-select 内部 class）。
>
> **`reject` 前端必填理由（后端可空）—— 有意从严，登记为偏离**：动作仍在 `allowed_actions` 内、未被隐藏 ⇒ **不构成红线 1**；
> 但"**拒绝一条知识却不写理由**"正是日后最会后悔的那种负知识，故从严。后端 `reason` 可空的兜底行为未被前端依赖。
>
> **`testTimeout` 20000→30000 —— Lead 接受，登记为环境放宽而非掩盖**：审查者实测 20s 下**恰好 1 条超时**
> （`OntologyAliasReadonly.test.tsx` 的检查项用例，逐字符 `userEvent.type`），卡片成本 ≈1.7s，
> 且**证明无多余请求、无重渲染风暴、无重挂载**。**后续**：把该用例改为一次性 `change`/paste 夺回余量，**不再加超时**（登记）。
>
> **残留风险（如实登记）**：② 的身份串 `wi1:ontology_collision:<candidate.id>` 在**前端与后端测试里各只钉一次字面量**
> ⇒ **后端改格式不会让这两条测试变红**（跨页一致性目前靠约定而非机械联动）。
> 键口径三套（写入 `normalize_field_name`／判据**原始 `doc_key`**／索引 `fold_name`）在 doc_key 含大小写/标点时可能漏判。
## Task E6.4：拆开规则内容、执行态、缺陷和 waiver

**目标**：删除“确认即全部缺陷 resolved”的风险语义。

**主要文件**：

- Modify: `backend/app/services/rule_service.py`
- Modify: `backend/app/services/rule_defects.py`
- Modify: `frontend/src/pages/RulesPage.tsx`
- Create: `tests/test_rule_confirmation_axes.py`

**规则**：

- 接受内容：候选语义正确；
- 启用执行：必须属于 published version；
- 缺陷关闭：必须 verified_resolved；
- waiver：必须有理由、范围、操作者、有效期/退出条件；
- blocking Finding 不得由普通确认关闭。

**兼容**：旧接口先标 deprecated；开关关闭保持旧行为，V2 页面不再调用旧批量确认。

>
> **完成记录（2026-11-23）**：前端 C3 已补齐，本 Task 完成。commit `a6ecaae`（后端 C1+C2）、`85d8ac6`（前端 C3-1）、`61fe9a5`（前端 C3-2）。**五条规则与兼容要求均已落地。**
> 改 `rule_service.py`、`rule_defects.py`、`routers/rules.py`、`schemas/rule.py`、`rule_lifecycle_service.py`、
> `exception_inbox_service.py`、`routers/rule_versions.py`；新增 `tests/test_rule_confirmation_axes.py`（47 用例）。**前端零改动**。
> 全量 `pytest tests -q` → **2115 passed / 15 skipped**（基线 2068/15，**+47 全部新增**）。
> **`git diff -- tests/` 为空 ⇒ 零既有断言被改写**（本任务整个兼容性论证都建立在这一点上）。
> 独立 Reviewer 结论：**有条件通过**（未发现阻塞性代码缺陷；3 处陈述已改准）。
>
> **为什么 C1+C2 合成一个提交**：审查者实测**C1 单独提交会有 7 条红**（测试文件整体已存在而 C2 未到）⇒ 拆开只会制造一个红的中途态。
>
> **现状取证（决定性）**：今天"确认"**同时完成 4 件事**，**"确认即 resolved"的唯一写入点是 `rule_defects.py:148`**；
> **`verified_resolved` 零生产生产者** ⇒ 对已升级到人的阻塞 Finding，**今天唯一的关闭方式就是 `human_resolved`/`rejected`**
> —— 正是要删的风险语义；且 **`resolve_finding` 完全不看 `blocking`**。
>
> **关键设计**：四轴拆成四个独立端点/落点；`off` **逐字节旧行为**、`shadow` **写行为与 `off` 完全一致**（只多上报 `would_refuse`）、`live` 生效；
> 旧接口 **OpenAPI 可机械断言的 `deprecated`** + 四响应头 + live 档 409（**不再假装能一次做完四轴**）；
> ⑤ 分层（**人类普通确认路径零调用** + blocking + 非豁免动作 ⇒ 409 且**零处置行**）+ 收件箱 blocking 项 `allowed_actions` **收敛为 `("waive",)`**（**避免死按钮**）；
> waiver 第 5 要素（live 下所有 scope 要 `expires_at`）；**明确否决 `exit_condition` 自由文本**（**写了没人读的假数据**）；
> `defects` **不迁移**（零迁移，四条理由见提交说明）；**AST 登记表守卫双向**。
>
> **审查者证明的三处"陈述与事实不符"（已全部改准，结论未改 ⇒ 但这是本轮最有价值的产出）**：
> - **① 阻塞谓词并没有收敛**：`rule_import_service` 两处与 `rule_shadow_adapter` 一份各自实现、**不含冲突类判据**
>   ⇒ **冲突类 + `info` 级缺陷在 live 档会被导入链路写成 `resolved`**（LLM 可产出该形状）。
>   故"live 档一次都不调用"与"谓词只有一个定义"**两句都不成立**；`test_a2`（名为 `only_one_definition`）**只扫一个文件**。
>   **Lead 裁决**：Q8-a 的**意图**是"**人类的普通确认**不得关闭阻塞缺陷"，导入链路是**系统**路径（Q7 视其为合法写者）
>   ⇒ 计划那句**写宽了**，正确口径是"**人类普通确认路径零调用**"；但**分歧本身是真实缺陷** ⇒
>   已改准 docstring、`test_a2` 改名并扩到**全仓双向登记表**、**补端到端用例如实钉住分歧**（**不掩盖**），并**登记后续收敛**。
> - **② `execution_disabled_by_published_version` 不是漂移防护所需**：`projection_documents()` 的键**不含 `enabled`**，
>   漂移判据**看不见它**（已实测）⇒ 闸门作为**策略**保留（执行态事实源必须是版本，且这是唯一机械保护），
>   但**理由已改写**并**登记 E2.7 补 `enabled` 的版本一致性检查**。
> - **③ 给 `RuleOut` 加 `would_refuse` 不会让既有用例变红**（实测 243 条全绿）⇒ 放进 `RuleMutationOut` 是**更好的设计**
>   （`RuleOut` 是资源契约），但属"**选择**"而非"**被迫的兼容处理**"，记录已改写。
>
> **登记给后续 Task**：
> - **N1（后续任务）**：**收敛阻塞谓词**（导入链路 2 处 + 影子适配器 1 份）；后果已由 `test_a7` 端到端钉住。
> - **C3（前端，下一轮）**：**两个入口的错误码不同** —— 收件箱入口实际是 **422 `action_not_allowed`**，
>   而 `_dispatch_rule_finding` 的 `verified_only` 分支对 blocking 项**不可达**（`allowed_actions=["waive"]` 先拦）⇒ **纵深防御**；
>   **409** 只对 `POST /api/rule-findings/{id}/resolve` 字面成立（实测 409 + 0 行）。**C3 必须按此区分两个入口。**
> - **N7（加性/签名变更，如实登记）**：`confirm_rules_batch` 返回 `int → BatchConfirmOutcome`；
>   `POST`/`PUT` 响应体**所有档**多 `would_refuse`（off 恒 `[]`）；`/confirm` 响应体加 5 键 ——
>   **落库逐字节不变已证，但响应体不是逐字节旧**。
> - **R6**：`verified_resolved` **仍无生产生产者** ⇒ live 档阻塞 Finding 的**人类出口目前只有带有效期的 waiver**；
>   **明确否决"revalidate 通过即提升 `verified_resolved`"**（`FindingResolution.patch` 不落到 AST ⇒ **会把"验证通过"变成橡皮图章**）。
> - **R7** waiver 第 5 要素**无 DB CHECK**（极端 raw SQL 可绕过，兜底是发布门复核）；**R8** `undo` 仍缺（不造第二套撤销）；
>   **R10** `golden_schema` 的 3 值词表与模型 7 值不一致、`update_rule` 的 `enabled is True` 分支口径微妙。
>
> **环境披露（如实）**：实现者的独立取证脚本里 `TestClient(app)` 触发 lifespan 的 Neo4j 回填，**连上了开发库**（`bolt://localhost:17687`）。
> 审查者**独立核实**：事务日志 `neostore.transaction.db.0` 的 **mtime 仍是 `2026-11-22 07:18:54`**（此后**没有任何提交过的事务**）、
> 开发库相关表**全 0**、且回填的写分支要求 `rule_snapshots.graph_id IS NOT NULL` 而两库该计数均为 **0** ⇒ **确认只读、零写入**。
> 实现者随后在脚本里**封死 `GraphDatabase.driver`** 重跑。**但这已是该项目第三次触碰开发 Neo4j**——

>
> **前端补充（C3，`85d8ac6`/`61fe9a5`）**：新增 `components/RuleConfirmationAxes.tsx`（四行一卡、**四个独立操作、不是向导**）、
> `pages/rulesConfirmSurface.test.ts`（**源扫描双向登记表**）、`pages/RulesPage.axes.test.tsx`；
> 改 `RulesPage.tsx`（**三档分派**）、`api/client.ts`、`types.ts`、`utils/defects.ts`、`ExceptionInboxPage.tsx`。
> `npm --prefix frontend test -- --run` → **24 files / 258 passed**（E6.4 前 21/200）；`npm run build` 通过；**0 个 `backend/**`** 文件。
> 前端独立 Reviewer 结论：**有条件通过**（未发现阻塞问题），2 项已修 + 3 项弱断言已改真。
>
> **③④ 一律只读事实 + 收件箱链接、零写按钮** ⇒ 规则页**不新增任何关闭缺陷/授予豁免的写路径**（**避免第二套写路径**）。
> **"V2 不再调用旧批量确认"的双层证明**：组件测试（live 不渲染旧按钮 + `confirmBatch` 零调用，**并用同一 mock 在 off 档反向自证确实被调用**，防断言空转）
> + **源扫描双向登记表**（未登记命中即红、登记了没命中也红；V2 面零命中）。**旧文案"缺陷已标记为已处理"共 5 处全部按档分派。**
>
> **前端审查打回并已修的两项（都是真问题）**：
> ① **源扫描守卫的正则只认单引号** ⇒ 植入双引号写法**不红**（已扩为单/双引号 + 模板串，并补恒可失败断言）；
> ② **切规则集 + 取档失败 ⇒ 上一规则集的 `live` 残留**（**真 bug**）⇒ **off 档用户的 Switch 会走 `/execution`** 而未投影 legacy 行一律 409
> ⇒ **off 档开关失效**；已改为 `ds ?? null` **并清空 `wouldRefuseByRule`**，补 H1/H2 用例（**含承重反证**）。
>
> **前端审查者指出我的实现违反了 Q7 的裁决（已修）**：原实现对 finding 豁免**无条件**要求 `expires_at`，
> 而后端**只在 live 档要求** ⇒ **`off` 档 + non-blocking + 用户要永久豁免** 本可提交、**后端会接受**，却被前端拦下
> —— 用户只能编远期日期 = **反向假数据**（审查者探针实测 `resolve` **零调用**）。
> 已改为**按档位决定**（live 必填；off/shadow 允许不设期限；**取档失败 ⇒ 从严并逐字说清"读不到档位所以从严"**，**不说"读失败"这种假话**），
> 并做**承重反证**（把判据改回"一律必填" ⇒ 该用例复现 `resolve_calls=0`）。`scope='rule_set'` 任何档位都必填（对齐后端第二处判据）。
>
> **如实登记的缺口与边界**：
> - **waiver 无 HTTP 读面**（`effective_waivers` 只在发布门内部用，`FindingOut`/`ExceptionWorkItem` 都无 waiver 字段）
>   ⇒ 轴④ 渲染**如实说明 + 收件箱链接**、**绝不编造数据**（组件已预留 `waivers` prop）；**登记"waiver 读面"缺口**。
> - `scope`/`expires_at` 只对 `source==='rule_finding'` 收集（后端**只有该派发分支消费这两键**）⇒ 不做"**写了没人读的假数据**"。
> - **live 档编辑弹窗不再提交 `enabled`**（后端 live 下 PUT 带 `enabled` 即 409 ⇒ 不做则**每次编辑都失败**，是**真实回归**）。
> - 三处小偏差**均为安全方向**：`utils/defects.ts` 的阻塞集合用原始 `severity`（后端会 lower/strip、未知归 info）⇒ 前端集合是**后端子集**
>   （顶多按钮可点、由真实 409 兜底）；`projectionFacts` 只读顶层 `provenance.source_version_id`（后端还认别名，**投影器两键都写 ⇒ 暂不可达**）；
>   `RuleAxesMode | string` 塌缩为 `string`（字面量保护为零，运行时按 `=== 'live'` 显式判断）。**均不新增第二套判据。**
> - `EXECUTION_REFUSAL_CODES` 的注释已**降级为"逐字登记 + 人手同步"**（**后端新增第 4 码时前端不会自动红**）。
> 交接说明需重申：**独立脚本里若用 `TestClient`，必须自己封死 driver（conftest 的守卫不覆盖独立脚本）**。
## Task E6.5：产品化 review escalation 与 awaiting_evidence

**目标**：只向人显示真正需要决策的审查项。

**主要文件**：

- Modify: `frontend/src/pages/ResultsPage.tsx`
- Modify: `backend/app/services/review_service.py`
- Create: `frontend/src/components/ReviewEscalationCard.tsx`
- Create: `tests/test_review_escalation_projection.py`

**UI 分类**：

- `awaiting_evidence`：补材料/重跑；
- `evidence_conflict`：选择/解释证据；
- `judge_verification_failed`：查看验证失败和模型原输出；
- `human_override_required`：改判并填写适用范围；
- 普通 verified 结果不进入人工队列。

业务问题状态 `open/acknowledged/fixed/verified_closed` 与判定 verdict 分轴展示。

---

>
> **完成记录（2026-11-23）**：commit `a70906c`（后端）、`9357a4b`（前端）。
> 改 `exception_inbox_service.py`、`review_service.py`、`result_meta.py`、`schemas/review.py`、`schemas/exception_inbox.py`、
> `routers/reviews.py`、`routers/exceptions.py`；新增 `tests/test_review_escalation_projection.py`（48）。
> 前端新增 `components/ReviewEscalationCard.tsx` 与两个测试文件。
> **零 schema 迁移、零新表/列/索引、零新 mode 键、零新提示词键、零新依赖**。
> 全量：后端 **2163 passed / 15 skipped**（E6.5 前 2115/15，**+48 全部新增**）；前端 **283 tests**；`npm run build` 通过。
> **`git diff --name-only -- tests` = 0 ⇒ 既有测试文件零改动**（本任务把它当成硬约束，从而保住了"off 逐键冻结"的可信度）。
> 独立 Reviewer 结论：**有条件通过**（1 项阻塞已修）。
>
> **现状取证（含两处任务书口径更正 + 一个真 bug）**：① `_UNEXTRACTABLE_PATTERN` **在后端**不在前端；
> ② 仓库**没有 `ResultStatusFlow` 类**；③ **"分轴"今天已经存在** —— `result` 与 `status` 是**两根独立列 + 两个独立 PATCH 参数**，
> **缺的只是展示**；④ **五分类与 E6.1 收件箱三桶的实际归属是 ①=⑤、②③=⑦、④=⑥**。
>
> **关键设计**：**分类只有一份定义**（与 `review_signal` 同文件同词表）；**只做"同一投影的第二视图"**（写通道仍唯一一条，
> **本页零新增关闭入口**）；**`pass` 也能入队**（`escalate_result` 保留确定性 `pass` 并标复核 ⇒ **这正是"需人复核"，不能一并过滤掉**）；
> **不改存储词表**，**`acknowledged`/`verified_closed` 本轮不出现**（**没有可如实映射的数据，硬映射就是撒谎**，
> 与 E6.4 否决 `exit_condition` 同一理由），**绝不把 `closed` 显示成"已验证关闭"**。
> **④ 的 `applicability` 逐字放在纠正 context 最前** —— 因为 `judge_corrections_digest` **默认只取 60 字符**，
> 放末尾会被截掉 ⇒ **那就是死数据**（审查者**独立证实**该截断）。
>
> **审查打回的 1 项阻塞 —— 正是我在 Q7/R7 里点名要防的乐观化场景**：
> **`queue_size=0` 时 R7「未入队 ≠ 已自动处理」横幅整块消失**（早返回在横幅之前）⇒ 审查者探针实测
> `queue_size=0 / unverifiable_not_queued=5` 时正文只有「本任务没有需要人决策的审查项」，
> **而 legacy 缺件任务极常见**。已把横幅移到早返回之前，并让**默认轴在"有队列或有未入队 unverifiable"时也落在该轴**，
> 补 `queue_size=0` 用例。
> 另修 5 项：**拼错的 `applicabilty` 被静默忽略（200 且零写入）⇒ 请求体 `extra="forbid"` ⇒ 422**；
> **删掉零消费者的 item 级 `escalation_class` 副本**；`unverifiable_not_queued` **计数口径与文案改为同义**；
> **卡片不再做任何"类名 == …"判断**（只信后端 `writable`，**承重反证**：换成不认识的类名 + `writable=true` ⇒ 表单照样渲染）；
> 用户可见文案里的**字面反引号与 `**`** 已去。
> **顺手修一个真 bug（R10）**：局部 `const statusLabel` **遮蔽**模块级任务状态表 ⇒ **任务状态恒显示英文**；
> 审查者给出修前/修后对照（`completed` → **已完成**），问题状态未被改坏。
>
> **如实登记**：两页"成员集合双向一致"**只在小数据下成立**（`_filter_results` 的去重/合并发生在**投影之前**
> ⇒ 本页是**可见行**、收件箱是 **DB 行**，**同一行身份也会漏**；已在投影 docstring 注明前置过滤）；
> **`MODE_BRANCH_ALLOWED` 守卫清单不完整**（`exception_inbox_service.py` **从 HEAD 起就不在该表内**，
> 非绕过，但需补 ⇒ 登记 **E8/一次允许改既有测试的任务**）；
> `applicability` 放最前**挤掉了规则摘要**（取舍正确：人的输入优先于模型上下文，建议 **E7.1** 评估独立一行或放大 `context_chars`）；
> **R1 只完成一半**（API 已有 `applicability`，收件箱 `manual_ast_patch` 表单**尚未收集** ⇒ 从收件箱改判仍丢适用范围）；
> `rulesConfirmSurface.test.ts` 里指向 **E6.5** 的退役登记**已过期**（E6.5 **正确地未执行**：Sunset `2026-12-31` 未到 + 默认 `off`）；
> 前端全量存在**已知超时型 flake**（`OntologyAliasReadonly` 单跑 26.4s 通过，余量仅 12%；E6.3 已登记"改为一次性 change/paste"）。
>
> **本任务消除了一处本可登记的偏离**：前端原会"切任务重置轴"，实现者已改回 HEAD 行为（**只有用户从未点过轴时才由数据决定默认轴**）⇒ 无需登记。
# Epic E7：修正知识生命周期

## Task E7.1：升级 Correction Event 数据模型

**目标**：解决 before/after 方向相同但业务原因不同被粗粒度合并的问题。

**主要文件**：

- Create: `backend/app/models/correction_knowledge.py`
- Create: `backend/app/migrations/correction_knowledge_v2.py`
- Modify: `backend/app/services/correction_ledger.py`
- Create: `tests/test_correction_knowledge_models.py`

**字段建议**：

- source event、rule_set_version、rule revision、doc type、subject/predicate/object；
- before/after；
- context/evidence refs；
- applicability：本条/同规则/同类型/同语义簇/租户；
- exceptions/counterexamples；
- human rationale；
- semantic fingerprint；
- status：captured/clustered/candidate/validated/active/monitored/effective/ineffective/retired。

**要求**：旧 LlmCorrection 保留兼容读取，不直接迁移成 active knowledge。

>
> **完成记录（2026-11-23）**：commit `d448b26`（C1 三张表与迁移）、`869207d`（C2+C3 双写与 digest）。
> 新增 `models/correction_knowledge.py`、`migrations/correction_knowledge_v2.py`、`tests/test_correction_knowledge_models.py`（67）；
> 改 `models/__init__.py`、`database.py`、`services/result_meta.py`、`correction_ledger.py`、
> `review_service.py`、`rule_service.py`、`graph_builder_service.py`。前端零改动。
> 全量 `pytest tests -q` → **2230 passed / 15 skipped**（E7.1 前 2163/15，**+67 全部新增**）；
> **`git diff --name-only -- tests` 除新文件外为空**（本任务验收硬指标）。独立 Reviewer 结论：**通过**（未发现阻塞问题）。
>
> **现状取证（"粗粒度合并"的确切位置）**：`_signature(scope, rule_set_id, field, before, after)` **只 hash 这 5 项**，
> 不含 `doc_type`/`target_id`/`context`/`applicability`/人工理由；review_judge 路径 **`rule_set_id=None`**
> ⇒ **完全不同的业务原因得到同一个 `654fcd62…`**（审查者用旧公式独立复算证实）；合并时**首写者胜** ⇒ **后续原因全部被丢弃**。
> 另：context 126 字时 `_short(ctx,60)` 只留规则摘要**前 30 字**，**`模型原判：…` 100% 丢失**（比 E6.5 登记更重）。
>
> **关键设计**：三张表（事件不可变/知识状态机/成员归属）；**两个指纹绝不建唯一约束**（**唯一约束＝把粗粒度合并换个字段复活**，
> 且 PG 唯一冲突会**毒化调用方事务**）；9 值 status **生成式 CHECK**；`applicability` **单一真源**移进模型（`result_meta` re-export，零读者改动）；
> **`evaluation` 形状约束禁止"没有结论的评测"**；触发器含**语句级 `BEFORE TRUNCATE`**。
>
> **我计划里的一个真实错误（实现者发现、审查者独立验证）**：我写的 `'{}' OR jsonb_typeof(...)='string'`
> **在三值逻辑下无效** —— 缺 `verdict` 键时求值为 **NULL**（不是 FALSE）⇒ **CHECK 放行**，`{"samples":3}` 可写入。
> 审查者**精确界定边界**：漏洞是"**缺键**"而非"类型错"（`{"verdict":3}` 实测**被拒**）；修法实测四类非法**全拒**。
>
> **唯一真实地雷（已避开）**：既有测试会 **`DROP TABLE … rule_set_versions …` 且无 CASCADE**
> ⇒ 新表**一律不建**指向生命周期表的外键（审查者做**敏感性反证**证明承重用例不空转）。
>
> **审查打回的四项（前两项是真回归/真变更）**：① **`corrections_digest` 事件路径完全丢弃 `rule_set_id`（真回归）**
> ⇒ A 集修正在 B 集 20 条面前**被挤出**；已恢复"同规则集优先"。② **旧行被新事件遮蔽是按租户而非按行（真行为变更）**
> ⇒ 某租户一旦有任意一条事件，其**全部**升级前旧行立刻停止回灌；已改为**按行并集**（旧行是真实发生过的修正，
> **不该因为系统换了记账方式就再也不出现**）。③ 行级触发器对 `TRUNCATE` 不触发 ⇒ `CASCADE` 可绕过不可变；已加语句级守卫。
> ④ 零 DML 扫描器抓不到 `TRUNCATE`/`CREATE TABLE … AS SELECT`/`COPY`，**后两者正是"把旧数据搬进新表"的结构性通道**；已补齐 + 9 条植入反证。
>
> **⚠️ 一条重要的环境事实（必须写进交接说明）**：**开发库 `doc_review` 现在有 E7.1 的 3 张空表 + 2 个触发器 + 1 个守卫函数**。
> 根因已定位：仓库里跑着一个**常驻开发后端**（`backend/.venv/bin/python run.py`，周五启动，本轮实测 **PID 37394 仍在**），
> `backend/.env` 的 `APP_DEBUG=true` ⇒ `reload=True` ⇒ **每改一次 `backend/app/**`，它自动重启并执行 `init_db()`**，
> 于是 `create_all` 把新表建到了**开发库**。**验证**：本任务所有脚本均 `bind_test_database()` 并打印掩码 DSN ⇒ **DDL 不是脚本发的**；
> 只读核对：开发库三张新表 **零数据行**、`llm_corrections` 仍 **0 行**、Neo4j 仍 **734** ⇒ **零数据改动**。
> **处置：不删**（删是破坏性 DDL，且下次 reload 会重建；开发环境跑的就是新代码）。**但这条纪律必须改**：
> 后续任务**在改后端源码前应先停开发后端或把 `APP_DEBUG` 置 false**，否则"零 DDL 触碰开发库"**无法靠脚本纪律保证**。
>
> **登记给后续 Task**：**E7.2** —— ORM `before_flush` 守卫随第一个写者落地；`subject_ref` 索引随真实查询形状定
> （`@>` 走 GIN vs `->>` 走表达式索引；现在硬建有变冗余的风险，且加删索引都要再发迁移）；**必须挂 `learning.knowledge_promotion_v2_mode`**
> （该键**早已在 `MODE_KEYS` 内**，本任务零 mode 分支）。**E7.3** 消费 `evaluation` 与 `exceptions`。**E8.4** 删旧表
> （前置=晋升闭环 on + 影子期无回退 + 双写观测达标）。**如实清单**：**9 个状态零生产者、两张知识表零行、零写者列零写者**，
> 已被测试钉住；**绝无为让表"看起来活"而写入任何知识行或状态行**。
## Task E7.2：LLM 聚类与知识候选生成

**目标**：人工只作业务决定，LLM 把决定泛化为可复用知识候选。

**主要文件**：

- Create: `backend/app/services/correction_clusterer.py`
- Create: `backend/app/services/knowledge_candidate_service.py`
- Create: `tests/test_correction_clustering.py`

**流程**：

- [x] 先按结构 fingerprint/适用范围候选聚类。
- [x] LLM 判断同类/不同类，生成 applicability、例外、反例和建议知识类型。
- [x] 知识类型：ontology alias、field binding、parser instruction data、evidence query pattern、rule correction example、judge precedent。
- [x] 不允许 LLM 自动生成 Python 代码分支。
- [x] 人工原决策不被覆盖；泛化失败保留原 event。

>
> **完成记录（2026-11-23）**：commit `43bc662`（C1 确定性聚类 + ORM 守卫 + 登记）、`a50072e`（C2+C3 LLM 契约 + 候选写入 + CLI）。
> 新增 `services/correction_clusterer.py`、`services/knowledge_candidate_service.py`、`models/correction_knowledge_guards.py`、
> `scripts/cluster_corrections.py`、`tests/test_correction_clustering.py`（95）；改 `models/correction_knowledge.py`、
> `models/__init__.py`、`database.py`、`prompt_templates.py`、`services/refactor_metrics.py`、
> `models/refactor_metric_event.py`（1 行注释）、`tests/test_correction_knowledge_models.py`（**仅 a14/e3/e4/e5 四处登记断言**）。
> **零 API、零前端、零迁移、零 DDL、零新 mode 键**；前端源码零改动。
> 全量 `pytest tests -q` → **2325 passed / 15 skipped**（基线 2230/15，**+95 全部新增**）。
> 独立 Reviewer 结论：**有条件通过**（1 项阻塞已修）。**流程前置**：按用户裁决，Lead 已停掉常驻开发后端（原 PID 37394）。
>
> **两处任务书前提为假（按现实处理）**：
> ① **`correction_events` 没有 status 列** ⇒ 任务书的"事件保持 `captured`"**是伪命题**；正确语义 = "**该事件仍未被归属**"，
>    由 `NOT EXISTS(SELECT 1 FROM correction_knowledge_events …)` **机械表达**，**下一轮自然重试**（幂等、无需状态列、无需补偿任务）。
> ② **`decided_by_kind` 不存在** ⇒ 人/LLM 产物**靠分表区分**（不加列）。
>
> **关键设计**：桶键 `cl1|<scope>|<field>|<doc_type|*>|<check_category|*>` **不含 `before`/`after`、不含 `applicability`、不含时间窗**
> —— 因为 `applicability` 在语义指纹内，**若进桶键则"人已声明"与"人未声明"永远不同簇，LLM 就无从*生成* applicability**（而那正是本任务职责）；
> 时间只用于排序与预算（进键会让键不稳定、幂等难做、把跨月复发切碎）。**同指纹组＝确定性同类，无需 LLM**。
> **两阶段**：阶段一纯只读零 LLM（四不变量：只读／已归属不进 plan／**触顶＝延后不是丢失**／**最旧优先单调收敛**）；
> 阶段二一簇一次调用。
>
> **四条限制的机械保证**：**不许生成代码**（响应模型无代码落点 + `extra="forbid"` + 单行约束 + **AST 节点种类**判据、
> **不用关键词表**、**只判 LLM 散文不判 `before`/`after`**）；**人工原决策不被覆盖**（触发器 + ORM 守卫 + 对事件表零写 + 内容哈希逐字）；
> **泛化失败保留原 event**（**零写入 = 归属缺失 = 下轮自然重试**）；**组覆盖强制**（漏/多/重复/越簇/未知或已退役 target ⇒ 零写入）。
> **`shadow` 唯一写面 = 候选行**（审查者对 **9 张生效面表**做行数 + `to_jsonb` 内容哈希前后比对**逐字相同**，**同时断言候选行确实写了**防空转）。
>
> **审查打回的 1 项阻塞 —— 它直接反驳了我 Q5/R7 的说法**：人工否决后**同指纹复发被静默并入退役行**，
> **新修正永远不会被重新泛化**；我写的"再改一次原决策 → 下轮重新泛化"与"**人工否决 + 新事件可绕过**"**实测都不成立**。
> 且同文件对**显式** target 指向 retired **会拒** ⇒ **同一函数两种相反行为**；`test_c8` 只覆盖显式路径 ⇒ 90 条全绿。
> 已修：归并排除 `MERGE_BLOCKING_STATUSES=("retired","ineffective")`，**显式路径用同一判据**。审查者探针实测退役后复发**新建候选行**、旧行仍 `retired`。
> 另修 5 项：**`retired` 被登记为"零生产者"但实际有写者（常量撒谎）**／`deferred_members` 把**不可重试**事件算成延后／
> **`AnnAssign` 残洞**（`字段: 值` 与 **`x: int = 1`** 都是 `AnnAssign` ⇒ 真赋值被放行）／**`--dry-run --retire-knowledge-id` 会真的写库**／
> 提示词取值截断无记账。
>
> **登记：一处既有 bug（现象真、因果被审查者纠正）** —— `rule_compiler_prompts.render_template` 的 `format_map` **确实是真 bug**
> （含 JSON 契约的模板**抛错并整体回退成原文**），**但 `{operators}` 未替换不是它造成的**：
> 编译器的 **6 个 `*_system` 模板根本不过任何渲染器**（`rule_compiler` 直接把它们交给 `_messages`），`render_template` **只服务 user 模板**。
> **实测未渲染**：`parser/splitter/repair.system` 的 `{operators}`、`critic.system` 的 `{dimensions}`/`{verdicts}`
> ⇒ **三阶段 LLM 从未看到算子闭集**（表现为**更多修复轮次/编译失败，不是脏数据**）；含 JSON 的**租户覆盖 user 模板**会整体丢占位符。
> **本任务不顺手修**（会动提示词快照/哈希与编译验收面）⇒ **登记独立任务**。
>
> **登记给后续 Task**：**E7.3** —— `subject_ref` 索引随查询形状定；并发同桶会各建一行候选（指纹**有意无唯一约束**）；
> R1 连续失败退避（需状态列）；R7 重判/撤销。**E7.4** —— UI 与 E6.1 收件箱 ⑧ 的真实生产者。
> **如实清单**：`clustered` 状态仍零生产者（**一步写 `candidate`，不造中间状态行**）；
> `subject`/`predicate`/`evaluation`/`human_rationale`/`promoted_*` 零写者。**绝无为"看起来有产出"而绕过组覆盖校验或跳过代码形状检测。**
## Task E7.3：黄金集验证与知识晋升

**目标**：修正知识先评测，再生效；避免错误修正污染全租户。

**主要文件**：

- Create: `backend/app/services/knowledge_evaluator.py`
- Create: `backend/app/services/knowledge_promotion.py`
- Create: `tests/test_knowledge_promotion.py`

**晋升门**：

- 相关历史样本变好；
- 既有关键样本不退化；
- 无 alias/binding 冲突；
- 适用范围明确；
- 高风险知识需人工批准；
- 发布版本可回滚。

**监测**：同类修正再次发生时增加 recurrence，不是简单 hit_count；触发“知识 ineffective”告警。

>
> **完成记录（2026-11-23）**：commit `a4db29c`。新增 `services/knowledge_evaluator.py`、`services/knowledge_promotion.py`、
> `scripts/promote_knowledge.py`、`tests/knowledge_world.py`、`tests/test_knowledge_promotion.py`（67）；
> 改 `models/correction_knowledge.py`（**零列/零约束/零索引**）、`models/__init__.py`、`services/refactor_metrics.py`、
> `prompt_templates.py`，以及三处**登记同步**的既有测试。
> **零迁移、零 DDL、零新索引、零新 mode 键、零 API、前端零改动。**
> 全量 `pytest tests -q` → **2392 passed / 15 skipped**（基线 2325/15，**+67 全部新增**）；`test_golden_manifest.py` **32 passed / exit 0**。
> 独立 Reviewer 结论：**有条件通过**（1 项阻塞已修）。**环境前置**：开发后端全程停止（Lead 已按用户裁决 kill）。
>
> **现状取证**：**任务书写的 `promoted_version_id` 不存在**；**今天没有任何"知识生效"的写面**；
> **真实数据全为零** ⇒ **评测在真实数据上不可能产出任何绿**（如实登记，不假装）。
> 黄金集离线门 = **结构+内容门（32 项），不含任何语义评测**；live 面今天不可用（13 条 SKIP）。
>
> **六门**：① 相关历史样本（无反向成员 ∧ **逐成员重算指纹须等于列** ∧ LLM `improved` 且 `improved_basis` **越界整条拒收**）；
> ② 既有关键样本（K2 内容哈希 + **同语义相反结论**扫描）；③ 无 alias/binding 冲突（`audit_alias_mutation` **纯函数试算** + 只读索引 + `conflict_groups`/`registry_claims`）；
> ④ 适用范围明确；⑤ 高风险需人工批准；⑥ 三级回滚锚。
> **③ 一律跑同一套检查，禁 `kind → 检查` 分派**（红线 1），且**误报方向安全**（只导致不晋升）；
> **④ 无任何按值分支**（**明确排除"非 `tenant` 才算明确"这种需要值排序＝人手映射表的写法**）；
> **⑤ 高风险 = 纯数据谓词 OR**，**零迁移**停在 `validated`（⇒ `validated` 从零生产者变为有可观察生产者）；
> **⑥ 今天 `rule_set_versions=0` ⇒ 一切知识必然走第三级（"无版本锚"），但第二级有实测牙齿 ⇒ 门没被降成纸老虎**。
>
> **Q2b（最重要的诚实性要求）**：无成员／无 LLM／输出非法 ⇒ `insufficient_evidence`、**保持 `candidate`、不写 `promoted_*`、不进 ⑧**
> ⇒ **绝不把"没数据"写成"评测通过"**。审查者**承重反证**：植入"无成员⇒improved"后 `test_c1` **变红**。
> **`shadow` ⇒ 只写 `evaluation`**（审查者对 9 张生效面表做行数 + 内容哈希比对**逐字不变**，**同时断言 evaluation 确实写了**防空转）。
>
> **审查打回的 1 项阻塞 —— 它否定了本任务的头号不变量"红色＝不许晋升"**：
> **复评路径绕过六门**（`PURPOSE_REEVALUATION` 分支**只查 `can_transition_knowledge`**，没读 ①–④ 与 ⑥；且 ⑥ 用**现状**而非**落点**状态）
> ⇒ 审查者探针实测 **`monitored` + ③红 + `improved` ⇒ `monitored → effective`**。
> **旁证很说明问题**：`gates_ok`（docstring 就写"①–④ 与 ⑥ 是否全绿"）**全仓零消费者** ⇒ **判据写出来却没接线**。
> 修法：新增 **`gates_all_ok(gates)` 作为"全绿"的唯一判据**，`gates_ok` 改为**调用它**，**晋升与复评共用同一条 `all_ok`**
> ⇒ "没接线"**结构性不可能再发生**；**降级方向 `worsened → ineffective` 有意不设门**（**止损优先，越红越该降**）。
> 另修 5 项：**原因码常量当 verdict 用**（只因两串恰好相同才对）／**元组防漂移是空话**（声称存在的断言**不存在**，已补 + 三个反例）／
> **提示词正文硬编码闭集**（与"单一真源注入"矛盾，已改注入）／补 **②非空基线绿** 与 **⑥第二级绿**（仓库里**零覆盖**）。
>
> **登记给后续 Task**：**E7.4** —— ⑧ 的**条目生产者**（读者 = `correction_knowledge WHERE status='ineffective'`；
> 条目身份 `wi1:knowledge_promotion_failure:knowledge\|<id>`）+ 订正 `KNOWLEDGE_PROMOTION_SEMANTIC_STRETCH` 注记 + 移出 `WRITE_CHANNEL_PENDING_SOURCES`；
> **生效面接入**（别名/绑定/规则/证据查询/判定先例的**生效**，且**消费方必须再过写路径闸门**）；`subject_ref` 索引（**第三次顺延，本任务仍无该查询形状**）。
> **E8.3** 版本级回滚端点；**E8.4** 旧表删除前置。**E7.4/E8** `status` 的分类遗留（被归进结构列但两个服务都在写它 ⇒ 列级登记说不出主要效果列的写者）。
> **如实登记**：`plan_canonical_knowledge` 允许 `active` 作 canonical ⇒ **晋升之后**出现的同指纹候选被**永远**标 `duplicate_of`；
> `MAX_MEMBERS_PER_EVALUATION=24` ⇒ **成员 >24 的知识永不可晋升**（如实不截断）；**R1 熔断仅登记设计未实现**；**R7 重判**保留不变量。
## Task E7.4：关闭重复的人工作业入口

**目标**：一个修正只需做一次。

**主要文件**：

- Modify: `frontend/src/pages/RulesPage.tsx`
- Modify: `frontend/src/pages/SkillTab.tsx`
- Modify: `frontend/src/pages/DocTypesPage.tsx`
- Modify: `frontend/src/pages/ResultsPage.tsx`

**实现步骤**：

- [x] 规则保存后不再二次询问“是否写入 Skill”；自动 captured。
- [x] Skill 管理降级为兼容/只读或高级诊断入口。
- [x] 别名、OCR 增强点、检查项编辑不再作为新场景必经流程。
- [x] 所有修正显示知识生命周期和生效范围。

---

>
> **完成记录（2026-11-23）**：commit `4aff74b`（后端读面/索引/⑧ 真生产者）、`10ba525`（前端）。
> 新增 `services/knowledge_read_service.py`、`routers/knowledge.py`、`schemas/knowledge.py`、
> `components/KnowledgeLifecycle.tsx`、`tests/test_knowledge_read_api.py`（38）、`E74Surfaces.test.tsx`（21）、`E74ManualEntryPoints.test.ts`（12）；
> 改 **6 个前端文件**（`RulesPage`/`SkillTab`/`DocTypesPage`/`ResultsPage`/**`CheckIntentsPage`**/**`AppLayout`** —— **任务书的 4 文件清单与现实不符，已显式扩展**）。
> **零新 mode 键、零新依赖**；**不删任何表/列/端点**。
> 全量 `pytest tests -q` → **2431 passed / 15 skipped**（基线 2392/15，**+39**）；`test_golden_manifest.py` **32 passed**；
> 前端 **28 files / 317 tests**（1 failed = **既有 flake** `OntologyAliasReadonly.test.tsx:124`，与基线逐字同一个用例）；`npm run build` 通过。
>
> **① 是纯重复入口（决定性取证）**：同一次保存**早已**由后端自动记账（`rule_service.py:531` → `correction_ledger` **无条件**追加 `correction_events`，
> `grep mode` **0 命中** ⇒ **不受任何开关控制**），且该修正**早已在回灌**（`rule_import_service.py:923` 读 `corrections_digest`，**与 Skill 无关**）
> ⇒ **删对话框零回灌损失**，① 的真实内容是**删除多余询问**而非新增自动化。
> **承重断言防"删了对话框等于不记"**：保存一次 ⇒ `correction_events` **恰好 +1 行**；三次改文本后 `rule_parse_skills` 的长度/版本**逐字不变**（**不复现第二张表**）。
>
> **② 不删 Skill 的理由（重要）**：它的结构化内容是**今天唯一真正生效**的解析纠偏面，而 knowledge 生效面**尚未接入**
> ⇒ 删掉会造成"**修正无处生效**"。故降级为折叠+默认只读+登记退役的兼容分区；**删掉「纠偏引导」**（人手维护别名/映射表的主入口，红线 1/3）；
> **保留 `consolidate`**（LLM 维护通道，红线 4）。
>
> **④ 的诚实性处置**：**"生效范围"拆两个字段、分列两行** —— `applicability`（五值 = 适用**范围**）与 **`effective_surface: []`**（= **是否已生效**）
> ⇒ **今天恒空数组**，UI **逐字**显示"**生效面尚未接入（登记 E8.2/E8.3）**"、渲染文本**无"已生效"**。
> 这是对 `KNOWLEDGE_PROMOTION_SEMANTIC_STRETCH` 同类病的**正面处置**；⑧ 有真生产者后该注记**必须消失**（**双向测试**）。
>
> **⑧ 终于有真生产者**（E6.1 起一直零生产者）：读者 = `correction_knowledge WHERE status='ineffective'` ∪ 失败指标；
> 条目身份 `wi1:knowledge_promotion_failure:knowledge|<id>`；动作闭集 `('retire',)`。
> **移出挂起表的正确方式是"删除常量"而非"置空元组"**（空集合会被 `module_string_collections` 跳过 ⇒ **双向登记表必红**）。
> **`subject_ref` 索引在三次顺延后终于落地**（本轮终于有了真实查询形状，`EXPLAIN` 实测走索引）。
>
> ---
>
> ## ⚠️ 事故记录（2026-11-23 18:53，必须读）
>
> **开发库 `doc_review` 被清空。** 经过：实施者做一次"复现 fixture 序列"的排查时，用
> `backend/.venv/bin/python -c "..."` 执行了 `DROP SCHEMA public CASCADE; CREATE SCHEMA public` + `init_db()`，
> **没有先调 `tests/db_safety.bind_test_database()`**；该 shell 里只有 `TEST_DATABASE_URL`、**没有 `DATABASE_URL`**
> ⇒ `Settings` 回落到 `backend/.env` 的 `PG_DB=doc_review` ⇒ **破坏性 DDL 落在开发库**。
>
> **根因是"绕过闸门"，不是"闸门失灵"**：`bind_test_database()` 的存在就是为了这件事，而**手写脚本没有调它** ⇒
> **这不是 `db_safety` 的缺陷**。（且脚本自己发的 raw `DROP SCHEMA` 任何应用层守卫都拦不住。）
>
> **真实增量损失（不夸大也不缩小）**：开发库的**业务数据在此前第一次事故中就已丢失**
> （Lead 在此前多轮独立读数一直全 0：`rules`/`contracts`/`documents`/`review_tasks`/`review_results`/`correction_events`/
> `llm_corrections`/`rule_findings`/`rule_set_versions`/`ontology_candidates`/`field_bindings` 全为 0）。
> **本次增量损失** = ① `audit_logs`（此前独立读数 **1 行**，现 0）；② **`system_settings` 的用户覆写**
> （**无法证明曾有什么，但不能说"没丢"**）；③ E7.1 经开发后端 auto-reload 建进开发库的 3 张空表/2 触发器/1 守卫函数（`init_db()` 已重建）。
> 现状（Lead 独立核实，只读）：53 张表、`tenants=1 rule_sets=1 doc_types=18 check_intents=4`（`init_db` 重新播种），其余业务表 **0**；
> `.dev/recovery/` 资产**完好**（`neo4j_nodes.txt` 123KB / `neo4j_edges.txt` 75KB / `uploads_inventory.txt` 18KB / `README.md`）；
> `backend/uploads` 仍有 **551** 个条目；Neo4j **734**（全程零写入）。
> 容器 `archive_mode=off`、无 dump、Time Machine 仅 OS-update 快照 ⇒ **无 PITR、无备份可恢复**。
>
> **⚠️ 硬纪律（升级，立即对所有后续人与 Agent 生效）**：
> **任何触碰 `app.database` 的脚本（含 `python -c`、一次性排查脚本）必须在第一行 `tests/db_safety.bind_test_database()`**，
> 并在执行任何 DDL 前打印掩码 DSN 自证；**未绑定即禁止执行**。
> pytest 与显式走 `TEST_DATABASE_URL` 的路径不受影响（`conftest` 已有闸门）。
> 只读核对**只用** `docker exec … psql -tAc "SELECT …"`（**只读**）或 pytest/conftest。
>
> **登记**：**E8.2/E8.3** 生效面接入（别名/绑定/规则/证据查询/判定先例的**生效**，且**消费方必须再过写路径闸门**）；
> **E8.4** 删旧事实源（`llm_corrections`/`rule_parse_skills`/遗留别名表/`/skills/learn`）与 `UploadPage` 合同号 `alias_list` 弹窗；
> `KNOWLEDGE_COLUMN_WRITERS` 仍缺 `status`（E7.1 分类遗留）；E7.2 候选生成与人工否决**未写审计行** ⇒ `audit_trail` **不完整**（响应里已逐字说明）。
> **如实登记未做**：生效面接入未做（`effective_surface` **恒 `[]`**）；`document_type` 的修正事件**生产者今天不存在** ⇒ 该实例类型返回空 + `producer: "none"`；
> 全租户历史修正列表页不做。
# Epic E8：切流、历史硬编码退役与最终验收

## Task E8.1：增加 legacy 分支命中观测与退出清单

**目标**：知道哪些历史分支仍在使用，不能凭感觉删除。

**主要文件**：

- Modify: `backend/app/services/graph_review_service.py`
- Modify: `backend/app/services/review_service.py`
- Modify: `backend/app/services/file_classifier.py`
- Modify: `backend/app/services/doc_normalizer.py`
- Modify: `backend/app/services/seed_rules.py`
- Create: `tests/test_legacy_branch_metrics.py`

**要求**：只加通用计数和原因码，不新增业务分支。记录：旧 fallback、关键词分类、constants alias、seed rule、check_category dispatch 命中。

>
> **完成记录（2026-11-23）**：commit `b58a5d8`。新增 `services/legacy_branch_probe.py`（884 行）、`tests/test_legacy_branch_metrics.py`（18 用例）；
> 改 8 个生产文件（`+80/-0`，**不含新建模块**）+ `tests/test_golden_e55_guards.py`（登记行号 916→919）。
> **零 DDL、零迁移、零新 mode 键、零新依赖、零前端改动**。
> 全量 `pytest tests -q` → **2449 passed / 15 skipped**（基线 2431/15，**+18**）；`test_golden_manifest.py` **32 passed**。
> 独立 Reviewer 结论：**通过**（未发现阻塞问题）。
>
> **任务书的 5 文件清单只能覆盖 3/5 类命中** ⇒ **显式扩到 9 个生产文件**：② 关键词分类的**唯一生产调用方**在
> `contract_service.upload_contract_folder`；⑤ `check_category` 分派**本体**在 `graph_builder_service.build_graph`。
> 若为守 5 文件而把 ②⑤ 登记为"无生产者"，**等于没完成"记录 5 类"这条要求**（**任务书前提为假**，同 E7.2/E7.4 先例）。
>
> **现状取证**：**5 类今天全部零指标观测**。⚠️ 两处口径为假：① `graph_review_service` 的"旧四类**边**检查"
> 对 legacy 图与 V2 图**都会跑** ⇒ **不能当作 legacy 回退计数**；② 计划书说的 "`legacy_graph.branch_hits` 四键位已建好"
> —— **该符号在代码里根本不存在**（全仓 grep 无 `branch_hits`）。
>
> **关键设计**：插桩一律是**既有分支体内的裸语句**（**本任务的红线：只加通用计数，不新增业务分支**）；
> `REF_KEYS`/`MAX_REF_KEYS`/`STAGES`/`MODE_KEYS` **全部不变** ⇒ `test_refactor_metrics.py` 冻结断言**一字未改**；
> **"零命中 vs 没插桩 vs 没流量"三分**（**这正是 E6.x 反复出现的"零生产者却无人知道"教训的正面处置**）：
> 没插桩 = `instrumented=False` + 双向守卫；没流量 = **心跳分母**（`probe_runs==0` **不可删**）；覆盖不全 = **具名 `coverage_gap`** ⇒ 不可删。
> **④ `seed_rules` 明确不造生产者**（它生产**零消费者**，唯一导入者是仓库根 `acceptance_run.py`）——
> **造一个调用点就是造假命中，还会污染 E8.4 的删除判据**。`flush()` **只 `db.add`**、**绝不抛**、
> **无活动窗口时 `note()` 立即丢弃**（fail-closed）。
>
> **审查者的独立验证**：**AST 等价证明**（8 文件抹掉 probe 裸语句/导入/docstring 后与 HEAD **逐节点相等 8/8**）
> ⇒ **机械证明零新增业务分支**；**4635 例 I/O 对照 sha256 相同** ⇒ 行为零变更；`/tmp` 副本**植入 12 变异全部变红**；
> **逐键抽查 24/24 真的按响**（22/24 走真实 owner 入口；2/24 因**生产确实没有 flush owner** 而只在手工窗口下按响 ⇒ **不可删**，**不是自证**）。
>
> **审查打回 4 项（已全修）**：① **残余风险应登记为具名缺口而非只在报告里说** —— `probe.flush()` 与 `record_review_summary()`
> **同一个 `try`**，后者抛错 ⇒ `db.rollback()` 把该次命中**连同心跳**一起丢弃 ⇒ 部分 run 成功/部分失败时**低估命中**（**危险方向**）
> ⇒ 已挂具名缺口到 **10 条** review 侧条目，**`coverage_complete` 由 24 诚实降为 7**；② T0 在**部分子集下假红**（`--lf` 会踩）⇒ 改为仅在
> 全部生产者用例被收集时校验 + 全集内**就地反向断言**（**双向取证**）；③ `test_t1b` 的幽灵半边**是恒真断言** ⇒ 改为可失败的双向比较；
> ④ golden docstring 行号 916→919。
>
> **⚠️ 如实登记的守卫边界（E8.4 必须知道）**：**`known_call_sites` 的完备性无法机械验证** ——
> 现有守卫只验"**登记了却不存在**"，**不验"存在却没登记"** ⇒ **不得把它当作"调用点已穷尽"的证明**。
> 另有 `graph_projection_compare.py:2379/2382`（真实生产调用方，但**显式传 `graph_id`** ⇒ 不可能触发，**不构成缺口**）未登记，属登记口径不一致。
> **当前 `coverage_gap` 明细**：③ 非 owner 路径 + ④ 未插桩 + ⑤ 构图失败路径 + ① 回滚路径 ⇒ **17 条不可删**（只有 ② 七个分类键与业务写入同事务、覆盖完整）。
>
> **实现者如实自首（值得保留）**：中途在后台全量 pytest 仍在跑时又起了一次子集 pytest（**违反"同一时刻只允许一个 pytest"**），
> 当即 `job_kill` 并**作废该次结果**，随后单进程重跑；报告里全量与单文件数字均来自**单进程、最终树**。
## Task E8.2：将分类、别名和历史规则迁到 LLM 维护的数据

**目标**：历史规则从代码搬进数据，并有 LLM 维护通道。

**实现顺序**：

1. 文件分类：基础 OCR/文件内容 → LLM 类型候选 → ontology resolver；文件名只作弱证据。
2. 别名：迁移为 ontology alias/binding，并记录来源 `legacy_seed`。
3. seed rules：迁移成系统内置 RuleSourceArtifact + published RuleSetVersion，不再从 Python 定义。
4. suggestion 模板：LLM 失败只给领域中立提示，不保留贸易专用建议分支。
5. check_category dispatch：新发布版本完全不使用；旧版本只读兼容。

每迁移一个文件，必须新增黄金集覆盖并证明新路径通过后再删旧字面量。

>
> ## ⏳ 进度与范围裁决（2026-11-23）—— **E8.2 按轮切分，未完成**
>
> **目标上限 40 轮，现在第 37 轮 ⇒ 剩 4 轮**，而 E8.2 的真实工作量是 **≥7 个子项**（任务书写 5 项，另登记 ⑥`effective_surface` + ⑦容差关键词），
> 且每迁移一项**必须新增黄金集覆盖并证明新路径通过后再删旧字面量**。**E8.2 不可能在剩余轮次内整体完成。**
>
> **Lead 裁决：切成按轮可交付的增量，本轮执行 P0（I3），并显式把 ①/⑥/⑦ 移出 E8.2 范围。**
> | 优先级 | 增量 | 轮数 | 状态 |
> | --- | --- | --- | --- |
> | **P0** | **I3 = ④ suggestion 去领域化 + ⑤ dispatch 边界守卫** | 0.5 | ✅ **本轮完成**（commit `674c93c`、`487a4c0`） |
> | P1 | I1+I2 = ② 别名注册表成唯一写入 + 主读；常量只作被计数的兜底 | 1.5 | ❌ **未做** |
> | P2 | I4 = ③ 30 条 seed → `RuleSourceArtifact(seed_builtin)` + published 版本 | 1.0 | ❌ **未做** |
> | 延期 | **① 文件分类**（需新 LLM 通道 + 16 类逐类黄金集覆盖，**2.5–3 轮**）、**⑥ 生效面**（依赖 E8.3）、**⑦ 容差关键词**（动 V1 主路径） | — | **显式移出 E8.2 范围** |
>
> ### ⛔ **E8.4 今天不可执行（Lead 明令）**
> 实测 **`refactor_metric_events=0`** ⇒ `zero_hit_report` 对 25 条键**全部**返回 `not_instrumented`(1) / `coverage_incomplete`(17) / `no_traffic`(7)
> ⇒ **没有一条满足删除判据**。在**清空后的库**上删东西 = 违反 §1.2"禁止在没有迁移回滚/兼容读取方案时删除列、表、旧接口"，且**不可逆**。
> ⇒ **E8.4 只做"前置登记 + 采集窗口开启"，不删任何东西。**
>
> ### 三条任务书/先前口径的更正（本轮取证）
> ① **`_KEYWORD_RULES` 是 16 组 / 38 条关键词**，不是 17 组；
> ② **开发库 `doc_review` 不是空库** —— 53 表、1 租户、**18 条 `document_types` 且别名数据与常量表 100% 对齐**、`rule_sets=1`（我先前"空库"的说法不准确），
>    但 `rules=0`/`rule_set_versions=0`/`rule_source_artifacts=0`/**`refactor_metric_events=0`**/`audit_logs=0`；
> ③ ④ 的贸易专用子分支是 **10 条**（accuracy 6 + time_logic 4），**任务书写的"9 条"是错的**。
>
> ---
>
> ## 完成记录：E8.2 增量 I3（P0）—— 2026-11-23
> **提交**：`674c93c`（④）、`487a4c0`（⑤）。生产 3 文件 `+50/-73`；新增测试 2 文件（21 用例）。
> **零 DDL、零迁移、零新 mode 键、零新依赖、零前端改动。**
> 全量 `pytest tests -q` → **2470 passed / 15 skipped**（基线 2449/15，**+21**）；`test_golden_manifest.py` **32 passed**。
> 独立 Reviewer 结论：**通过**（未发现阻塞问题）。
>
> **④ 去领域化（消红线 5）**：删 4 个 `check_category` 分派 + **10 条字段名子分支**（旧 AST **14 `if`/15 `return`/19 判据键**
> → 新 AST **0 `if`/1 `return`/0 读取/0 判据键**），换成 **1 条中立模板 + 运行时数据占位符**；
> `SUGGESTION_SYSTEM` 的"你是**贸易单证**审查助手"→ **中立指令**（"…一律以用户消息给出的内容为准，**不要预设**"）。
> **中立性实测**：6 类取值输出集合 = 1；19 键 × 6 类 = **0 变化**；**旧 10 组合 × 4 类 = 40 次回放变化 0**。
>
> **⑤ 的性质澄清（必须读）**：**⑤ 什么也没迁** —— 该执行链在 HEAD 就是 **0 读取**（审查者独立复算确认）。
> 本增量交付的是"**回归守卫 + 边界登记（28 文件/35 条）+ E8.3 开关前置序**"。**绝不能写成"⑤ 已迁移完成"。**
> **判据选择**："读取 0 次"而非"字面量 0 次" —— 因为 `check_category` **必须允许被提到**（docstring 要说明删除落点、
> `check_category_omitted` 是"**类别不是事实源**"的**证据**），写成"字面量 0 次"等于**逼后来者删掉证明分派已删的文字**。
> **⑤ 的诚实边界**：`graph_builder_service` 的四条分派**原地保留**（旧图仍要跑）⇒ **E8.1 的四条 `graph_build_dispatch_*` 键永不可删**；
> ⑤ 的 DoD **只是"新版本不用"，不是"零命中"**。
>
> **审查者独立验证**：**`LEGACY_OUT_OF_SCOPE` 不是纸老虎** —— 它只用于**加强**断言与**防腐烂**断言，
> **从不参与** `scan_domain_literals`（该函数**无任何 exclude/skip/whitelist 参数**）⇒ 零命中宣告**零放行能力**；
> 注释面**单独有牙**；注入 **6 种 `check_category` 读取形态全红**。
>
> **审查打回 4 项已全修**：① **⑤ 的边界登记不全** ⇒ 建 `LEGACY_READERS_OUT_OF_SCOPE`（**28 文件/35 条**，与实测读取文件集**双向相等**，
> 含审查者点名的全部消费者；**特别点名 `result_meta.py:72` 是真分派**，类别为 `None` 时的分级后果属 **⑥ 未决项**，**本次不修只登记**）；
> ② ④ 的 needle 集**漏两条旧分支片段**（`违反收≤付原则`/`未检测到`）⇒ 补登记并把口径写死在常量上
> （**needle = 完整片段；短共享词单列；绝不给扫描器加排除参数**）；③ **三处弱断言**（其中一处**恒真**）⇒ 改为"**键存在 + 运行时取值判据**"，
> 且**不绑排版**；④ **"数据"措辞过头**（`SUGGESTION_NEUTRAL_TEMPLATE` 是**模块常量、无租户覆盖通道**）⇒ 改准。
>
> **如实登记**：**"零命中"仅指 `backend/app/**/*.py`** —— `backend/app/rule_parse_skills/10_贸易单证.yaml` 亦含"贸易单证"但**未登记**（属 ① 范围），
> **不得读成全仓库零命中**；**偏离 4 是特征化测试**（钉 E3.1 既有设计"没被改回"，**不是**本次迁移的新证据）。
> **E8.3 runbook 输入（三条）**：① `rules.publish_v2_mode` **先于** `graph.projection_v2_mode`；
> ② `LEGACY_READERS_OUT_OF_SCOPE`（28 文件/35 条）切换前须确认**全在"旧版本只读兼容"范围**；
> ③ `result_meta.compute_severity` 在类别为 `None` 时的分级后果 = **⑥ 未决项**。
> **E8.2 未做的部分（②③①⑥⑦）与 E8.3/E8.4/E8.5 全部如实登记为未完成。**
>
> ## 完成记录：E8.2 增量 I1+I2（② 别名）—— 2026-11-24
> **提交**：`08e9975`。生产 6 改 + 2 新（含新迁移模块与数据文件）；新增测试 2 文件，改 3 个既有测试文件。
> **零 DDL**（迁移模块只做 ORM 数据回填、`models/` 零改动）、零前端改动、零新 mode 键、零新依赖。
> 全量 `pytest tests -q` → **2490 passed / 15 skipped**（基线 2470/15）；`test_golden_manifest.py` **32 passed**。
> 独立 Reviewer 结论：**有条件通过**（1 项阻塞已修）。
>
> **落点**：本体注册表成为**唯一写入目标**（经唯一写入器 `apply_alias_mutation`，`origin="legacy_seed"`）；
> `backfill_legacy_alias_registry` **幂等**（跑两次第二次 `added=={}`）+ 只读 `registry_parity_report`；
> 常量两张表**逐字**落到 `app/data/legacy_alias_seed.json`（**数据而非代码**）；
> **S1 豁免面由 3 文件收紧为 1 文件**，且 `_migrate_canonical_types` 与 `seed_tenant_defaults`（**租户 provisioning 主路径**）**直写改走闸门**。
> **读取侧**：三处读**注册表优先**，常量分支**收窄为兜底且仍被 `probe.note` 计数**（**不是删除**）；
> 完备世界三键 **`hits==0` 且 `probe_runs>0`**（**区分"零命中"与"没流量"**），零注册行租户三键照常 ≥1 命中。
> **来源留痕三处**：审计（每次**真实新增 1 条**）/ `document_types.source=="seed"` /
> **`doc_type_alias_sources()` 的"零生产调用方"已消除**（接进 `routers/tenant_audit.py::list_audit_logs`，审查者用**真 HTTP** 确认它真的在响应里）。
> **常量表本轮不删**（删除归 E8.4）；`frozen_alias_scale_violations()==[]`、`(2,5)`/`(3,14)` **一字未改**（它正是"删表那一步"的绊线）。
> **黄金集覆盖形态**（Lead 裁决）：输入取自 `gs.load_manifest()`、期望为机械判据 —— **用黄金集的数据、不用黄金集的 live 语义**。
>
> **实现者修掉两个既有缺陷（审查者在 HEAD 树上对照复现，确认为真）**：
> ① `_field_alias_payload` 对**新增**条目会丢 `aggregate` ⇒ 首次回填即破坏装箱单聚合语义（HEAD 生产调用方全传元组形态 ⇒ **潜伏缺陷被新路径激活**，**不是"修线上缺陷"**）；
> ② `aliases` 为列表形态时别名**指向自身** ⇒ `added` **永久误判为新增**，**幂等与"1 条审计"双双不成立**（`_migrate_canonical_types` 会**每次启动写 5 条审计**）。
>
> **⚠️ 审查打回的 1 项阻塞 —— 本增量*新引入*的语义回退，方向与红线 1/2/4 相反**：
> `database.py` 的 **HEAD 守卫被删** + 回填对每租户**无条件**执行 + `init_db()` **每次启动都跑**
> ⇒ **种子每次启动"重 assert"，静默回滚 LLM/人工对别名的删除与改指**（复现：删掉的别名**被复活**、`币种` 的改指**被改回**）。
> **裁决按"只补从未写过的条目"修**（不用 tombstone，那归 E8.4）：已存在（含被 `resolution` 改指）⇒ **保留**；
> **迁移账里有、当前却不在**（被删除）⇒ **不复活**；两者都没有 ⇒ **补** + 1 条审计。
> "迁移账"复用**既有审计表**的 `legacy_seed` 印记 ⇒ **不建新表、不引 tombstone**；**分歧不静默**（对账报 `missing`/`mismatch` 红）。
> 补 4 条回归用例，其中 `test_restart_guard_has_teeth` 是**反向探针**（抹掉迁移账 = 旧行为 ⇒ 别名**被复活**）⇒ 证明前一条**不是恒真**。
> 另修 4 项：`mismatch` 对 doc_type 的**结构性不可达**已写明并补跨行改指覆盖；**登记措辞改准**
> （`registry_parity_report` **只被 CI/测试触达，不是生产调用点** ⇒ 从 `known_call_sites` 删除）；
> 两条**弱断言**改成**行为探针**；**偏离 6 的先例不实 ⇒ 改写为"本次是首例"**（`git log -S` 查无先例；动作本身可接受：两份清单都是**等值断言**，加一行仍等值）。
>
> **⚠️ 交接必须带上的三条残余风险**：
> ① **共存期最危险失效模式 = 常量/种子被当成不可动摇的权威** —— 若哪天有人把"保留"改回"设值"，下次重启就会**静默回滚 LLM 的删除与改指**，
>    而**对账没有运行期调用方 ⇒ 零运行期信号**（本轮缓解是"迁移账 + 对账"，**不是运行期守卫**）；
> ② 审计读侧 `alias_sources` 是**读取时现算**且**只覆盖 `DOC_TYPE_ALIASES`** ⇒ **字段别名 100% 落 `unknown`**（信息量为零）；
> ③ 若 `audit_logs` 的 legacy_seed 印记被清理、或注册行被删除重建（新 id），"曾被种过"无从知道 ⇒ 删除的别名会**再补一次**（此后永久尊重人的决定）。
> 另：doc_type/field 空值口径已**对齐**（空容器**不遮蔽**兜底，避免 HEAD 能解析的别名静默失效）。
>
> **E8.2 仍未做**：**③ 30 条 seed → `RuleSourceArtifact(seed_builtin)`**、**① 文件分类 LLM 通道**（已移出范围）、
> **⑥ 生效面**、**⑦ 容差关键词**（均已移出范围）。**E8.3 / E8.4 / E8.5 全部未做**（E8.4 今天不可执行，见上文明令）。
## Task E8.3：主链路切换与回滚演练

**切换前硬门**：

- [ ] 新场景不新增 Python/YAML/关键词/人工别名。
- [ ] 规则来源覆盖 100%。
- [ ] 所有黄金集 atomicity/subject/condition/exception 正确。
- [ ] 发布版本可重建同 hash 图谱。
- [ ] ReviewTask 规则与图谱版本一致率 100%。
- [ ] 非空 CanonicalFact 的 citation 可解析率 100%。
- [ ] “共计美元”无预设字段通过。
- [ ] 黄金集错误 pass 数为 0。
- [ ] 同类人工修正复发率相对基线显著下降。
- [ ] shadow failure、projection diff、manual escalation 原因均可查看。

**切换步骤**：

1. 单租户白名单开启 publish/evidence/review V2；
2. 双跑但只展示旧结论；
3. 对比无阻断差异后展示 V2、旧结果留审计；
4. V2 成为主结果，旧链路只 shadow；
5. 观察一个完整发布周期；
6. 关闭旧写入；
7. 再观察一个周期后删除旧业务分支。

**回滚**：关闭 V2 入口，恢复最近 published legacy-compatible version；不删除 V2 数据，不回滚数据库 schema。

## Task E8.4：删除旧事实源与兼容代码

只有满足以下条件才执行：

- 旧分支连续两个发布周期零业务命中；
- 无历史任务需要其可执行代码，或历史任务已有封存运行镜像/可重放替代；
- 所有 API 客户端切换完成；
- 数据导出和审计需求已确认。

删除对象包括：

- 导入直接写 mutable live rules；
- 普通确认批量关闭缺陷；
- 构图时自动确认/清旧图；
- 旧四类 review fallback；
- 人工维护关键词/别名/场景分支的主入口；
- 图谱直接编辑作为规则维护方式。

## Task E8.5：最终端到端验收与文档

**测试命令基线**：

```bash
backend/.venv/bin/python -m pytest tests -q
npm --prefix frontend test -- --run
npm --prefix frontend run build
```

涉及真实服务时单独运行：

```bash
backend/.venv/bin/python tests/rule_loop_live.py
backend/.venv/bin/python tests/expense_golden.py --live
backend/.venv/bin/python tests/run_graph_rule_tests.py
```

**最终交付文档**：

- 架构和数据字典；
- Rule AST schema；
- 生命周期状态机；
- Feature Flag 与退役记录；
- 迁移、回滚和灾难恢复；
- 黄金集维护规范；
- 例外收件箱操作说明；
- 版本重放与审计说明；
- LLM-First 基线趋势报告。

---

## 3. 每个开发 Task 的标准验收模板

后续开发智能体完成任一 Task 时，必须按以下格式报告：

```markdown
## Task Ex.y 完成报告

### 实现
- 改了什么
- 为什么是通用解
- 哪些旧行为保持兼容

### 数据与接口
- 新增/修改模型
- 迁移是否幂等
- API/事件契约
- Feature Flag

### 测试
- 新增失败测试
- 局部测试命令与结果
- 回归测试命令与结果
- 未运行项及原因

### 观察与回滚
- 新指标
- 回滚方式
- 旧路径退役条件

### 风险
- 已知限制
- 后续依赖

基线自审：通过
```

代码审查智能体必须额外检查：

- 是否新增了客户/单据/规则专用字面量；
- 是否把人工确认当正常流程；
- 是否把无 key 错当不存在；
- 是否在新图成功前删除旧图；
- 是否混用当前规则和旧版本图谱；
- 是否把模型自评分当唯一质量门；
- 是否没有 provenance/citation；
- 是否绕过租户过滤；
- 是否迁移不可重复或不能回滚；
- 是否为了省 Token 减少必要的 LLM 语义判断。

---

## 4. 建议的智能体执行方式

不建议把本文一次性喂给一个“超级开发智能体”连续改完整个仓库。推荐采用比传统 superpowers 单计划更稳妥的四角色循环：

1. **Planner**：只领取一个 Task，读取实际代码后补充该 Task 的精确文件和测试计划；不改代码。
2. **Implementer**：按测试先行实施；只完成该 Task，不顺手扩范围。
3. **Reviewer**：独立检查 diff、基线、迁移、并发、租户隔离、回滚和测试遗漏。
4. **Verifier**：在干净环境运行局部测试、相关回归和必要的黄金集，确认可观察指标。

推荐执行单位：

```text
一个 Task
→ Planner 子计划
→ Implementer
→ Reviewer 修正
→ Verifier
→ 独立 commit
→ 更新本文 checkbox/完成记录
```

并行规则：

- 可并行：E1 规则数据底座与 E4 证据数据底座；后端模型设计完成后，测试夹具和只读 UI 可并行。
- 不可并行：同一迁移文件、`models/__init__.py`、`database.py`、`review_service.py`、`RulesPage.tsx` 的并发修改。
- E5 不得早于 E2/E3/E4 的最低可用版本。
- E8 删除任务必须最后执行，且需要项目所有者明确确认切换指标。

---

## 5. 总体成功指标

### 规则智能化

- 新场景接入时人工新增 Python/YAML/关键词/别名数量：0。
- 来源 block 最终归类覆盖率：100%。
- 发布原子规则可执行或显式 semantic 的比例：100%。
- open blocking Finding 发布数：0。
- 语义重复误合并、跨 scope 冲突漏检：黄金集 0。

### 证据与审查质量

- 页面处理完整率：100%。
- 每个 evidence need 终态覆盖率：100%。
- 非空事实具备 document revision + page + span/bbox + run id：100%。
- 判定 citation 解析成功率：100%。
- 黄金集错误 pass：0。
- provider 故障时错误确定性结论：0。
- “共计美元”无需预设字段即可正确判定。

### 人工负担与学习闭环

- 每 100 条规则/本体/判定的人工触达数持续下降。
- 同语义簇批量决策覆盖率持续上升。
- `escalated` 中真正改变系统推荐的比例可观测。
- 同类修正第二次出现率持续下降。
- reject/merge/override/waiver/correction 进入知识生命周期比例：100%。
- 人手写业务规则和字面量只减不增。

---

## 6. 基线自审

- Q1：规则、别名、本体、抽取计划和修正知识由 LLM 产出并数据化；Python 只实现领域中立原语。
- Q2：新增第 462 条规则、新客户、新单据、新场景不要求改代码或人工配置。
- Q3：人工仅处理多轮自修复与验证后仍无法决定的 Finding；所有决定沉淀。
- Q4：确定性引擎保留并加强验证，不通过削减 LLM 换速度。
- Q5：reject、merge、override、waiver 和 correction 都进入版本化知识闭环。
- Q6：LLM 职责扩大到条款识别、原子拆分、本体归一、冲突检测、证据规划、语义判定和知识演进。

**基线自审：通过**
