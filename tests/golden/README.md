# 黄金集（tests/golden/）——数据资产维护规范

> Task E0.2：**没有黄金集不得切换主链路**。本目录是重构的验收基准：
> 规则导入、证据抽取、审查判定三条链路都必须在这批数据上表现一致。

## 1. 三条铁律（Lead 裁决 D1–D4）

| 决策 | 含义 | 在本目录的体现 |
| --- | --- | --- |
| **D1 样本全部合成** | 不引入脱敏真实样本（脱敏工具链与授权另开任务） | 所有 `origin: synthetic`；`policy.contains_pii_allowed: false` |
| **D2 二进制不入库** | 仓库只提交文本源；PDF/DOCX/XLSX/图片由脚本运行时确定性生成 | `rules/*.md`、`rules/*.spec.yaml`、`evidence/specs/*.yaml`、`review/*.yaml`、`manifest.yaml` 入库；产物写入 `.generated/`（已 gitignore） |
| **D3 manifest 是唯一预期真相源** | 规则/证据/审查的全部"预期"内联在 `manifest.yaml` | `rules/`、`evidence/`、`review/` **只放输入**，不含任何预期 |
| **D4 live 双层门禁** | 显式 `--live` + `live.requires_capabilities` 能力门；能力未就绪 **SKIP 而非 FAIL** | `tests/test_golden_live.py` + `live_gate.py` |

唯一例外：`rules/edge_rules.xlsx` 是**规则源文档**（E0.2 要求规则源同时给 `.md` 与
含合并单元格/多级表头的 `.xlsx` 变体），按 D2 属"文本源"，因此提交入库；
它由 `rules/edge_rules.spec.yaml` 经脚本确定性生成，`--check` 会校验两者一致。

## 2. 目录结构

```
tests/golden/
├── manifest.yaml              ★ 唯一索引 + 全部预期（schema_version 1.0）
├── golden_schema.py           领域中立：枚举/加载/校验器/覆盖矩阵/PII 扫描/哈希
├── generate_samples.py        确定性样本生成器（--check / --out / --update-manifest）
├── fonts.py                   跨平台 CJK 字体发现（失败码 GOLDEN_FONT_MISSING）
├── live_gate.py               live 开关判定纯函数（可离线单测）
├── rules/                     规则源文档（输入）：*.md + edge_rules.spec.yaml → edge_rules.xlsx
├── evidence/specs/            证据样本的文档内容 spec（输入）
├── review/                    审查案件的文档内容 spec（输入，即"案卷"）
└── .generated/                运行时产物（不入库）
```

## 3. 运行方式

```bash
# 离线结构测试（唯一离线入口，零 DB / 零网络 / 零 LLM；退出码 0/1）
backend/.venv/bin/python tests/test_golden_manifest.py

# pytest 入口（沿用 tests/conftest.py 的 TEST_DATABASE_URL 约定）
backend/.venv/bin/python -m pytest tests/test_golden_manifest.py -q

# 生成物 hash + 内容门校验：0=全过 / 1=有差异 / 2=环境不一致或存在 SKIP（2 不是通过）
backend/.venv/bin/python tests/golden/generate_samples.py --check

# 生成到默认位置 tests/golden/.generated/（人工检视；committed 的 spec 产物会同步重写）
backend/.venv/bin/python tests/golden/generate_samples.py

# 生成到指定目录（按仓库布局镜像，含 committed 的 spec 产物，便于逐字节比对）
backend/.venv/bin/python tests/golden/generate_samples.py --out /tmp/golden-out

# live 用例：默认全 skip；显式开启后仍需能力门就绪
backend/.venv/bin/python -m pytest tests/test_golden_live.py -q                 # 13 skipped
GOLDEN_LIVE_CAPABILITIES=rule_compiler_v2,clause_map_v2 \
    backend/.venv/bin/python -m pytest tests/test_golden_live.py -q --live
```

## 4. manifest 结构

顶层：`schema_version` / `generator_version` / `policy` / `coverage` / `projection_gate` / `cases`（按 `id` 升序）。

`projection_gate`（Task E3.4 / Q3b，位于 `cases:` **之前**）是**双图对比切换门禁**的数据：
分母来源（`kind: rule` case 的 `expect.atomic_rules[].atomic_id` 全集，键空间
`v2.<atomic_id>`）、`legacy_expressible_false[]`（旧引擎不可表达的豁免清单，**今天 15 条**）、
`semantic_expected[]` / `non_executable_expected[]`（已声明的例外）、Tier A 判定对比配置与
Tier B 的 E5 登记。**该块由 `scripts/update_projection_gate.py` 按实测产出，不得手写**
（`--check` 报漂移，退出码 0/1）；`--check` 与 `tests/test_golden_projection_gate.py` 会做
**双向对账**（census 有而清单无 ⇒ `exemption_missing_in_manifest`；清单有而 census 已可
表达 ⇒ `exemption_stale`，两者都 blocking）。键名**不得**落在 5 个 hash 键
（`artifact_sha256` / `content_sha256` / `params_sha256` / `text_sha256` / `artifact_env`）里，
否则会污染 `generate_samples.py --update-manifest` 的行级重写。

case 公共字段：`id`（`kind.xxx`，`kind` 必须等于 id 首段）、`title`、`scenario`、`tags`、
`live{required,stages,model_class,requires_capabilities}`、`sources[]`。

`sources[]`（每条来源）：`id` / `role`(`rule_document|business_document`) /
`origin`(`synthetic|redacted_real`) / `license` / `contains_pii`（必须 false） / `media_type` /
`render` / `builder`(`committed_text|spec_render`) / `committed` / `materialized` /
`artifact_path` / `artifact_sha256` / `artifact_env` / `content_sha256` / `params_sha256` /
`spec_ref{file,doc}` / `pages` / `requires{fonts:[cjk]}` /（规则源）`blocks[]`。

`blocks[]`（E2.2 的 SourceBlock）：`id` / `locator` / `destination` / `duplicate_of?` / `text_sha256`。
locator 形式：

- `md:L<起>-L<止>`：markdown 行区间（1 基，含端点，LF 归一后取行）；
- `xlsx:<sheet 名>!<行 id>`：表格某数据行（单元格按 ` | ` 连接）；
- `spec:<block id>`：spec 中具名 block 的规范化文本。

`destination` ∈ `rule_candidate|context|non_rule|definition|example|uncovered`：
`rule_candidate` 必须被至少一条原子规则引用；`uncovered` 计入 `uncovered_allowed`
并产出 `source_uncovered` Finding。

`expect` 按 `kind` 分三套（rule / evidence / review），字段见 `golden_schema.py`
顶部枚举与校验器；关键点：

- rule：`source_coverage{target_ratio,blocks_total,blocks_covered,uncovered_allowed,duplicate_blocks}`、
  `atomic_rules[]`（Canonical Rule AST v2 最低字段 + `evidence_requirements`）、
  `findings[]`、`dedup_conflict{duplicate_pairs,distinct_pairs,conflict_pairs}`；
- evidence：`needs[]?`、`pages[]`、`spans[]`、`facts[]`、`tables[]`、`quality_anomalies[]`、
  `legacy_field_absence?`；
- review：`evidence_scenario`、`documents[]`、`verdicts[]`（带 `citation`）、`metrics`。

### hash 模型

| 字段 | 含义 | 平台相关性 |
| --- | --- | --- |
| `content_sha256` | **写了什么**：spec 的内容模型（blocks/sheets）或提交文本的规范化全文 | 无关 |
| `params_sha256` | **怎么渲染**：render/media_type/pages/params（字号、模糊、缩放、种子…） | 无关 |
| `artifact_sha256` | 产物字节：提交文件按 LF 归一（文本）或原始字节（二进制）；生成物为实测字节 | 与字体/库版本有关 |
| `artifact_env` | 生成环境指纹（platform/python/pymupdf/pillow/字体 sha256/生成器版本），JSON 字符串 | — |
| `blocks[].text_sha256` | block 原文（规范化文本）哈希 | 无关 |

`artifact_env` 不一致时，`--check` 与离线测试对**逐字节比对**改判 SKIP（并打印差异键），
内容/参数/block hash 与内容门仍然强校验；`--check` 此时退出码 **2**（不是 0），
避免"字节门静默失效"被误读为通过。

**字体指纹只绑定位图产物**：只有 `scanned_image` / `image` 来源的 `artifact_env` 记录
`font_sha256` / `font_file`；native_text / DOCX / XLSX 等与字体无关的产物换机器、换字体后
仍照常逐字节比对（离线测试 `test_artifact_env_binds_font_only_for_bitmap_sources` 会断言这一点）。

`--update-manifest` 写入后会自动重新解析 YAML 自检每个 hash 字段，若补丁打错位置
（历史上出现过：全局值替换把某条来源的环境指纹写到别的来源上）会拒绝写入并打印 `[ERROR]`。

### 内容门（N1）

`check()` 除 hash 外还会调用 `verify_layout_expectations()`，对**生成物内容**做强校验：

- `spans[].text` 必须能在产物里找到：文本 PDF 走文本层 `search_for`，扫描件/图片走版面文本项；
- `spans[].bbox` 必须在页面范围内，且与真实渲染位置在 `bbox_tolerance` 内
  （扫描件/图片按 `layout_document` 的坐标换算）；
- 观测类 fact 的 `span_text` 必须出现在被声明页/sheet 的文本面；`present` 的 `raw` 与
  `span_text` 必须互相包含（illegible/truncated 的 `raw` 是降级读数，允许与 `span_text` 不同）；
- review `citation.span_text_contains` 必须出现在**被引产物**的文本面，`citation.bbox` 同样做
  页内与容差校验；
- `tables[].rows/cols/merged` 必须与产物一致：文本 PDF 按版面分页统计，XLSX 按 spec sheet
  的数据行/列/合并区间统计。

离线测试 `test_content_gate_detects_tampering` 会注入 6 类篡改并断言门必须失败
（正例 `test_content_gate_is_clean_by_default` 断言未篡改时 0 问题）。

### bbox 单位

`bbox` 使用产物自身的坐标空间：PDF 为 **page points**（左上原点），
`image` 介质为**像素**。`bbox_tolerance` 为允许误差（默认 2–3 pt，
模糊扫描件 6–8 pt）。

## 5. 维护流程

### 5.1 新增 / 修改一个 case

1. 输入放 `rules/`、`evidence/specs/`、`review/`（**只放输入，不写预期**）；
2. 在 `manifest.yaml` 的 `cases` 里加/改 case，**保持 id 升序**；
3. 若新增 coverage 维度：加 `dimensions[]` 项并把 key 加进 `coverage.required_keys`，
   然后跑测试——测试会打印"声明 vs 实际命中"的差异，按提示补齐 `covered_by`
   （`covered_by` 必须与 match 实际命中**完全一致**，防止维度悄悄失效）；
4. `backend/.venv/bin/python tests/golden/generate_samples.py --check` 会报出所有
   `null` / 过期 hash；确认差异符合预期后执行 `--update-manifest`；
5. `--update-manifest` 的产物**必须独立提交**，提交说明里附 diff 摘要
   （哪些 hash 变了、为什么变：改文案 / 改渲染参数 / 改字体 / 改生成器），
   不要和业务改动混在一个提交里；
6. 跑 `backend/.venv/bin/python tests/test_golden_manifest.py` 必须全绿。

### 5.2 禁止事项

- **不得**为本目录新增 Python 业务判定分支：业务预期一律写进 `manifest.yaml`
  （`tests/test_golden_manifest.py::test_no_case_specific_literals_in_python_code`
  会断言 manifest 里的 case/source/atomic/need id 不出现在任何 `.py` 里）；
- **不得**提交真实单据、客户信息或未脱敏样本（`scan_committed_pii` 零命中是硬门；
  真样本路线见 D1：另开脱敏任务，落地后必须 `origin: redacted_real` 且 `committed: false`）；
- **不得**手工改 hash 让它"变绿"——先解释差异，再走 `--update-manifest`。

## 6. 确定性生成（逐字节可复现）

- PDF：PyMuPDF，固定 metadata（`creationDate/modDate/producer/creator`）+
  `tobytes(no_new_id=True, deflate=True, garbage=3)`；中文用内置 CJK 字体 `china-s`（无外部字体依赖）；
- 扫描件 / 图片：Pillow 渲染（2× 超采样后按 `scale` 缩放、`blur_radius` 高斯模糊、
  `noise_amount` 噪点，噪点随机源固定为 `random.Random(noise_seed)`）；
- DOCX / XLSX：python-docx / openpyxl 生成后统一走 `canonical_zip`
  （固定 zip 条目时间戳 + 固定 `docProps/core.xml` 时间字段），消除 OOXML 的时间戳漂移；
- 页面布局由 `layout_document()` 单一定义，PDF 文本层与位图共用同一坐标，
  因此 `spans[].bbox` 预期对文本 PDF 与扫描 PDF 都成立。

实测证据（同一机器、跨进程、间隔 > 3s 连续两次生成，sha256 前缀一致）：

| 产物 | sha256 前 16 位 | 介质 |
| --- | --- | --- |
| `media_matrix/packing_list_multipage.pdf` | 断言见 `test_generator_is_byte_deterministic` | 文本 PDF（多页表格） |
| `low_legibility/invoice_low_quality.pdf` | `61e7b2435a0a4a30` | 扫描 PDF（模糊 + 噪点） |
| `media_matrix/receipt_image.png` | `ddfcf77056cb87f5` | 图片 |
| `rules/edge_rules.xlsx` | `3f1f68336deef783` | XLSX（多级表头 + 合并单元格） |
| `media_matrix/delivery_docx_table.docx` | `4a31bd51d853af06` | DOCX 表格 |

> 说明：DOCX/XLSX 若不经 `canonical_zip`，两次生成会因 zip 时间戳与
> `core.xml` 的 `dcterms:modified` 不同而字节不同（已实测），因此该步骤是必需的。

## 7. 字体与 SKIP 语义

位图类样本（`scanned_image` / `image`）需要真实 CJK 字体：

- 发现顺序（`fonts.py`）：`GOLDEN_CJK_FONT` 环境变量 → macOS（Hiragino Sans GB /
  PingFang / STHeiti / Songti）→ Linux（Noto CJK / WQY / Droid Fallback）→ Windows（msyh/simhei/simsun）；
- 找不到时抛 `GOLDEN_FONT_MISSING`，`--check`、离线测试与 live 用例对**相关 case 判 SKIP**
  （不 FAIL、不生成乱码样本）。文本 PDF 用内置字体，因此不受影响；
- 位图样本的 `artifact_env` 记录了字体文件 sha256 ⇒ 换字体即视为环境不一致（SKIP 逐字节比对）。

## 8. live 门禁

```text
requested=false                       → SKIP（live_not_requested）
requested=true + 能力缺失             → SKIP（capabilities_missing，列出缺哪些）
requested=true + 能力就绪 + 执行器缺失 → SKIP（live_executor_missing，E2/E4/E5 之前的正常状态）
requested=true + 能力就绪 + 执行器就绪 → RUN（E2/E4/E5 落地后接入 app.services.golden_live_executor）
```

能力清单通过 `GOLDEN_LIVE_CAPABILITIES`（逗号分隔）声明，**默认空集**。
`live_gate.py` 是纯函数模块，可完全离线单测（见 §3 离线测试）。

## 9. 当前覆盖

13 个 case：规则 4（贸易 4 条勾稽 / 费用报销 3+1 / 危险货物运输申报（新场景）/ 边界情形）、
证据 4（介质矩阵 / 共计美元备注栏 / 低清晰度 / 冲突证据）、审查 5（pass / fail+citation /
unverifiable+material_missing / escalated×2）。
覆盖矩阵（42 个维度）见 `manifest.yaml` 的 `coverage`，
逐条对应 E0.2 必含项与 E2.2 / E4.1 / E5.3 / E5.4 / E5.5 的字段口径。
