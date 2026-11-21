# -*- coding: utf-8 -*-
"""Task E2.2：文档级 Clause Map 的**结构契约**（``SourceBlock`` / ``Clause`` / 覆盖率 / Finding）。

本模块只做三件事，全部是**数据契约**，不含任何业务字面量、不建 DB 连接、不调 LLM、不发网络请求。
**依赖面如实声明**：词表常量取自 :mod:`app.models.rule_lifecycle`（E1.1 唯一真源），因此会加载
``sqlalchemy`` / ``app.database`` 模块（``create_engine`` 惰性，不建连接、不触库）。

1. **词表**：来源块去向（``SOURCE_BLOCK_DESTINATIONS``，与
   ``tests/golden/golden_schema.SOURCE_BLOCK_DESTINATIONS`` 逐字同源）、LLM 可给的分类词表
   （``CLASSIFICATION_CATEGORIES`` = 去向去掉 ``uncovered`` —— **``uncovered`` 由引擎判定**，
   见 :mod:`app.services.rule_source_blocks`）、块种类、块引用角色、条款片段口径与门原因码；
2. **模型**：``SourceBlock`` / ``ClauseBlockRef`` / ``Clause`` / ``ClauseMap`` /
   ``SourceCoverage`` / ``BlockClassification`` / ``ClauseMapFinding``，以及给 LLM 出参用的
   ``ClassificationResponse`` / ``ClauseMapResponse``（全部 ``extra="forbid"``，枚举用
   ``field_validator`` 校验词表，**不写 ``Literal[...]``**，与 ``schemas/rule_lifecycle.py`` 同约定）；
3. **E2.1 硬契约的投影口**：``ClauseBlockRef.to_ast_source_ref()`` 只吐
   ``app.rule_ir.schema.SOURCE_REF_KEYS`` 里的键，且**永不写 ``source_key``**（那是 legacy 专有词）。

为什么词表定义在本模块而 ``rule_source_blocks`` 再导出：``rule_source_blocks`` 的算法函数要
消费这些模型，若把词表放在服务层就会形成"服务 ↔ 契约"环；契约是**唯一真源**，服务层只再导出
同名常量（``rule_source_blocks.SOURCE_BLOCK_DESTINATIONS is SOURCE_BLOCK_DESTINATIONS``）。

定位符（``SourceBlock.locator``）的形态见 :mod:`app.services.rule_document_import_service`
的 ``extract_block_material``：md/txt 为 ``md:L{start}-L{end}``、xlsx 为 ``xlsx:{sheet}!r{row}``、
pdf 为 ``pdf:p{page}#L{i}`` / ``pdf:p{page}#t{i}``、docx 为 ``docx:para{n}`` /
``docx:table{t}!r{r}``。**定位符只进 ``SourceBlock.locator``**，不进 AST 引用。
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..models.rule_lifecycle import (
    FINDING_SEVERITIES,
    FINDING_TARGET_KINDS,
    FINDING_TYPES,
    PROPOSAL_KINDS,
    REASON_CODE_PATTERN_TEXT,
)
from ..rule_ir.schema import SOURCE_REF_KEYS

_STRICT = ConfigDict(extra="forbid")

_REASON_CODE_RE = re.compile(REASON_CODE_PATTERN_TEXT)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_BLOCK_ID_RE = re.compile(r"^b[0-9]+$")
_CLAUSE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")

# ============================================================================
# 词表（唯一真源）
# ============================================================================

#: 每个来源块的**最终去向**（E2.2 计划 §5；与黄金集 ``SOURCE_BLOCK_DESTINATIONS`` 同源）。
SOURCE_BLOCK_DESTINATIONS: tuple[str, ...] = (
    "rule_candidate",
    "context",
    "non_rule",
    "definition",
    "example",
    "uncovered",
)

#: LLM 能给的分类词表：去向去掉 ``uncovered``（**无分类 / 候选未被引用由引擎判为 uncovered**）。
CLASSIFICATION_CATEGORIES: tuple[str, ...] = tuple(
    destination for destination in SOURCE_BLOCK_DESTINATIONS if destination != "uncovered"
)

#: 来源块种类（按介质区分，定位符与之一一对应）。
BLOCK_KINDS: tuple[str, ...] = (
    "section",
    "paragraph",
    "comment",
    "declaration",
    "table_row",
    "cell",
    "sheet",
    "page_line",
    "page_table_row",
    "docx_paragraph",
    "docx_table_row",
)

#: 条款引用来源块时的角色：``primary`` = 条款正文所在块；``referenced`` = 被条款引用的块
#: （条件 / 例外 / 跨段引用）。
BLOCK_REF_ROLES: tuple[str, ...] = ("primary", "referenced")

#: ``Clause.text`` 与所属块原文的关系：必须是子串（``exact``），否则 ``partial``（Q11）。
CLAUSE_SPANS: tuple[str, ...] = ("exact", "partial")

#: 门失败原因码（``gate_passed=False`` 时必填）。
#: ``run_failed`` 是**前置**原因码：本次 run 有 LLM / 提取 / IO 失败时数值再高也不放行
#: （审查修订 R3；E2.7 必须把 ``gate_passed`` 与 ``status == "ok"`` 合取使用）。
COVERAGE_GATE_REASONS: tuple[str, ...] = (
    "no_source_blocks",
    "run_failed",
    "ratio_below_target",
    "uncovered_present",
)

#: 模式四态（``rules.parser_v2_mode`` 的生效形态；E2.2 只吃快照，绝不读设置）。
CLAUSE_MAP_MODES: tuple[str, ...] = ("off", "shadow", "live")

#: 运行状态：跳过（off）/ 正常 / 降级（LLM 不可用或输出不可用）/ 失败（提取或 IO 失败）。
CLAUSE_MAP_STATUSES: tuple[str, ...] = ("skipped", "ok", "degraded", "failed")


def is_valid_clause_id(value: Any) -> bool:
    """``clause_id`` 形态（ASCII 标识符）：LLM 给中文/带空格的 id 时由服务层回落为 ``c{index}``。"""

    return bool(_CLAUSE_ID_RE.fullmatch(str(value or "").strip()))


def _one_of(name: str, value: Any, vocabulary: tuple[str, ...]) -> str:
    text = str(value or "").strip()
    if text not in vocabulary:
        raise ValueError(f"{name} 必须是 {vocabulary} 之一，实际 {value!r}")
    return text


def _short_text(name: str, value: Any, *, limit: int) -> str:
    text = str(value or "")
    if len(text) > limit:
        raise ValueError(f"{name} 超过 {limit} 字符（{len(text)}）")
    return text


# ============================================================================
# 来源块
# ============================================================================


class SourceBlock(BaseModel):
    """一个文档级来源块（块的粒度由提取器决定，见 ``extract_block_material``）。

    ``id`` 与 ``order`` 必须一致（``id == f"b{order}"``）：同字节 + 同提取器版本 ⇒ 同 id，
    因此可以跨运行复现（Q10）。**Q10 的后果**：提取器升级会改 id（id 由顺序派生），但
    ``RuleSourceArtifact.extractor_version`` 参与唯一键 ⇒ 旧 AST 的 ref 仍指向**旧 artifact**，
    不会因新块 id 变化而错指。定位符各字段**按介质取值**，介质没有的坐标为 ``None``：

    - ``page`` / ``bbox``：pdf；
    - ``sheet`` / ``row`` / ``merged_from``：xlsx（``merged_from`` 为 ``{表头: 合并锚点}``）；
    - ``paragraph``：docx 段落序号；``table_index`` / ``row``：docx / pdf 表格；
    - ``line_start`` / ``line_end``：md/txt 行区间（1-based 闭区间）或 pdf 页内行号；
    - ``col`` / ``parent_id``：为 ``cell`` 级子块保留（E2.2 只产出块级块，恒为 ``None``）。
    """

    model_config = _STRICT

    id: str
    order: int = Field(ge=1)
    kind: str
    text: str
    text_sha256: str
    locator: str
    page: int | None = Field(default=None, ge=1)
    sheet: str | None = None
    row: int | None = Field(default=None, ge=1)
    col: int | None = Field(default=None, ge=1)
    paragraph: int | None = Field(default=None, ge=1)
    line_start: int | None = Field(default=None, ge=1)
    line_end: int | None = Field(default=None, ge=1)
    bbox: tuple[float, float, float, float] | None = None
    table_index: int | None = Field(default=None, ge=1)
    parent_id: str | None = None
    merged_from: dict[str, str] = Field(default_factory=dict)
    duplicate_of: str | None = None
    chunk_index: int | None = Field(default=None, ge=1)
    chunk_last_index: int | None = Field(default=None, ge=1)
    category: str | None = None
    destination: str = "uncovered"

    @field_validator("id")
    @classmethod
    def _block_id(cls, value: str) -> str:
        text = str(value or "").strip()
        if not _BLOCK_ID_RE.fullmatch(text):
            raise ValueError(f"block id 必须是 b<order> 形态，实际 {value!r}")
        return text

    @field_validator("kind")
    @classmethod
    def _kind(cls, value: str) -> str:
        return _one_of("kind", value, BLOCK_KINDS)

    @field_validator("text")
    @classmethod
    def _text(cls, value: str) -> str:
        text = str(value or "")
        if not text.strip():
            raise ValueError("block.text 不能为空（空块不是块）")
        return text

    @field_validator("text_sha256")
    @classmethod
    def _text_sha256(cls, value: str) -> str:
        text = str(value or "").strip()
        if not _SHA256_RE.fullmatch(text):
            raise ValueError("text_sha256 必须是 64 位小写十六进制")
        return text

    @field_validator("locator")
    @classmethod
    def _locator(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("locator 不能为空")
        return text

    @field_validator("category")
    @classmethod
    def _category(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _one_of("category", value, CLASSIFICATION_CATEGORIES)

    @field_validator("destination")
    @classmethod
    def _destination(cls, value: str) -> str:
        return _one_of("destination", value, SOURCE_BLOCK_DESTINATIONS)

    @field_validator("duplicate_of")
    @classmethod
    def _duplicate_of(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if not _BLOCK_ID_RE.fullmatch(text):
            raise ValueError(f"duplicate_of 必须是 block id，实际 {value!r}")
        return text

    @field_validator("merged_from")
    @classmethod
    def _merged_from(cls, value: dict[str, str]) -> dict[str, str]:
        return {str(key): str(item) for key, item in (value or {}).items()}

    @model_validator(mode="after")
    def _identity_consistent(self) -> "SourceBlock":
        if self.id != f"b{self.order}":
            raise ValueError(f"block id 与 order 必须一致：{self.id} vs b{self.order}")
        if self.duplicate_of == self.id:
            raise ValueError("duplicate_of 不能指向自己")
        if self.line_start is not None and self.line_end is not None and self.line_end < self.line_start:
            raise ValueError("line_end 不能小于 line_start")
        if self.bbox is not None and len(self.bbox) != 4:
            raise ValueError("bbox 必须是 (x0, y0, x1, y1)")
        return self


class BlockClassification(BaseModel):
    """一次 block 分类结果（**LLM 出参**，只给 ``CLASSIFICATION_CATEGORIES`` 里的 5 个值）。"""

    model_config = _STRICT

    block: str
    category: str
    confidence: float | None = None
    rationale: str = ""

    @field_validator("block")
    @classmethod
    def _block(cls, value: str) -> str:
        text = str(value or "").strip()
        if not _BLOCK_ID_RE.fullmatch(text):
            raise ValueError(f"block 必须是 block id，实际 {value!r}")
        return text

    @field_validator("category")
    @classmethod
    def _category(cls, value: str) -> str:
        return _one_of("category", value, CLASSIFICATION_CATEGORIES)

    @field_validator("confidence")
    @classmethod
    def _confidence(cls, value: float | None) -> float | None:
        if value is None:
            return None
        number = float(value)
        if not 0.0 <= number <= 1.0:
            raise ValueError("confidence 必须在 [0,1]")
        return number

    @field_validator("rationale")
    @classmethod
    def _rationale(cls, value: str) -> str:
        return _short_text("rationale", value, limit=240)


class ClassificationResponse(BaseModel):
    """分类 LLM 的**出参模型**（``{"blocks": [...]}``）。"""

    model_config = _STRICT

    blocks: list[BlockClassification] = Field(default_factory=list)


# ============================================================================
# 条款与引用
# ============================================================================


class ClauseBlockRef(BaseModel):
    """条款 → 来源块的引用（``role`` 区分正文块与条件/例外引用块）。

    **进 AST 只能走** :meth:`to_ast_source_ref`：E2.1 硬契约只允许
    ``source | block | text_sha256 | artifact_id | run_id | chunk_index``，
    ``source_key`` 是 legacy 专有词，``role`` 只是本引擎的内部角色，都不进 AST。
    """

    model_config = _STRICT

    source: str
    block: str
    text_sha256: str
    role: str = "primary"
    chunk_index: int | None = Field(default=None, ge=1)
    artifact_id: str | None = None
    run_id: str | None = None

    @field_validator("source")
    @classmethod
    def _source(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("source 不能为空")
        return text

    @field_validator("block")
    @classmethod
    def _block(cls, value: str) -> str:
        text = str(value or "").strip()
        if not _BLOCK_ID_RE.fullmatch(text):
            raise ValueError(f"block 必须是 block id，实际 {value!r}")
        return text

    @field_validator("text_sha256")
    @classmethod
    def _text_sha256(cls, value: str) -> str:
        text = str(value or "").strip()
        if not _SHA256_RE.fullmatch(text):
            raise ValueError("text_sha256 必须是 64 位小写十六进制")
        return text

    @field_validator("role")
    @classmethod
    def _role(cls, value: str) -> str:
        return _one_of("role", value, BLOCK_REF_ROLES)

    def to_ast_source_ref(self) -> dict[str, Any]:
        """投影成 E2.1 允许的 AST ``source_refs`` 条目（白名单过滤，绝不写 ``source_key``）。"""

        payload: dict[str, Any] = {"source": self.source, "block": self.block, "text_sha256": self.text_sha256}
        if self.chunk_index is not None:
            payload["chunk_index"] = self.chunk_index
        if self.artifact_id:
            payload["artifact_id"] = self.artifact_id
        if self.run_id:
            payload["run_id"] = self.run_id
        return {key: value for key, value in payload.items() if key in SOURCE_REF_KEYS}


class ClauseSegment(BaseModel):
    """条款的条件 / 例外片段（``text`` + 它引用的来源块）。"""

    model_config = _STRICT

    text: str
    source_refs: list[ClauseBlockRef] = Field(default_factory=list)

    @field_validator("text")
    @classmethod
    def _text(cls, value: str) -> str:
        text = str(value or "")
        if not text.strip():
            raise ValueError("条件/例外片段 text 不能为空")
        return text


class Clause(BaseModel):
    """一条可独立判定的条款（可跨来源块、跨页、跨 chunk）。

    - ``text`` 必须是所属块原文的**连续片段**；引擎确定性校验后落 ``span``
      （``exact`` / ``partial``，Q11）；
    - ``source_refs`` 是全部正文块引用（按文档顺序，角色 ``primary``），
      ``block_ids`` 是它们的 block id（便于比对与测试）；
    - ``contiguous`` = 正文块在文档顺序里**相邻**（跨页、跨 chunk 但只要相邻即为真；
      中间夹了别的块则为假）；
    - ``unknown_block_ids`` 记录 LLM 引用了但输入里不存在的 block id（**不静默截断**）。
    """

    model_config = _STRICT

    clause_id: str
    text: str = ""
    block_ids: list[str] = Field(default_factory=list)
    source_refs: list[ClauseBlockRef] = Field(default_factory=list)
    span: str = "partial"
    contiguous: bool = True
    condition: list[ClauseSegment] = Field(default_factory=list)
    exceptions: list[ClauseSegment] = Field(default_factory=list)
    unknown_block_ids: list[str] = Field(default_factory=list)

    @field_validator("clause_id")
    @classmethod
    def _clause_id(cls, value: str) -> str:
        text = str(value or "").strip()
        if not _CLAUSE_ID_RE.fullmatch(text):
            raise ValueError(f"clause_id 不合规: {value!r}")
        return text

    @field_validator("text")
    @classmethod
    def _text(cls, value: str) -> str:
        # 原文可以为空（LLM 没抄原文）：此时 span 必为 partial 且由服务层出非阻塞 Finding，
        # **绝不改写原文、也绝不因为缺 text 丢掉条款的块引用**（引用关系到覆盖率）。
        return str(value or "")

    @field_validator("block_ids")
    @classmethod
    def _block_ids(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for item in value or []:
            text = str(item).strip()
            if not _BLOCK_ID_RE.fullmatch(text):
                raise ValueError(f"block_ids 含非法 block id: {item!r}")
            if text not in out:
                out.append(text)
        return out

    @field_validator("span")
    @classmethod
    def _span(cls, value: str) -> str:
        return _one_of("span", value, CLAUSE_SPANS)

    @field_validator("unknown_block_ids")
    @classmethod
    def _unknown(cls, value: list[str]) -> list[str]:
        return [str(item).strip() for item in (value or []) if str(item).strip()]

    @model_validator(mode="after")
    def _has_content(self) -> "Clause":
        if not self.text.strip() and not self.block_ids:
            raise ValueError("条款必须至少有原文或至少一个来源块引用")
        return self


class ClauseSpec(BaseModel):
    """条款切分 LLM 的**出参**条目（块只给 id，由引擎解析成 :class:`ClauseBlockRef`）。"""

    model_config = _STRICT

    clause_id: str
    text: str
    blocks: list[str] = Field(default_factory=list)
    condition: list["ClauseSegmentSpec"] = Field(default_factory=list)
    exceptions: list["ClauseSegmentSpec"] = Field(default_factory=list)

    @field_validator("clause_id")
    @classmethod
    def _clause_id(cls, value: str) -> str:
        # 出参层只要求"非空且不过长"：不合形的 id 由 ``map_clauses`` 回落为 ``c{index}``
        # （一个 id 写法不应让整份 Clause Map 失去全部块引用）。
        text = str(value or "").strip()
        if not text or len(text) > 64:
            raise ValueError(f"clause_id 必须非空且不超过 64 字符: {value!r}")
        return text

    @field_validator("text")
    @classmethod
    def _text(cls, value: str) -> str:
        return str(value or "")


class ClauseSegmentSpec(BaseModel):
    """条件 / 例外片段的 LLM 出参。"""

    model_config = _STRICT

    text: str = ""
    blocks: list[str] = Field(default_factory=list)


class ClauseMapResponse(BaseModel):
    """条款切分 LLM 的**出参模型**（``{"clauses": [...]}``）。"""

    model_config = _STRICT

    clauses: list[ClauseSpec] = Field(default_factory=list)


# ============================================================================
# 覆盖率与门
# ============================================================================


class SourceCoverage(BaseModel):
    """来源覆盖率（口径逐字复刻 ``tests/golden/golden_schema.compute_source_coverage``）。

    - 分母 = **块数**（重复块也计入）；``key = f"{source}#{block.id}"``；
    - ``covered = 非 uncovered 且（非 rule_candidate 或已被条款引用）``；
    - 重复块随其来源块一起计入覆盖（``duplicate_of`` 传递）；
    - ``ratio = round(covered/total, 6)``，``total == 0 → 1.0``；
    - 门：``blocks_total > 0`` 且 ``ratio + 1e-9 >= target_ratio``，且
      ``target_ratio < 1.0`` 时不额外要求（=1.0 时还要求零未覆盖、零未引用候选、全覆盖）；
    - ``run_failed``（LLM / 提取 / IO 失败）是门的前置：为真时 ``gate_passed=False``、
      ``gate_reason="run_failed"``，避免"降级 run 恰好过数值门"被误读成可发布。
    """

    model_config = _STRICT

    source: str
    target_ratio: float = 1.0
    blocks_total: int = Field(ge=0)
    blocks_covered: int = Field(ge=0)
    ratio: float
    covered_keys: list[str] = Field(default_factory=list)
    uncovered_allowed: list[str] = Field(default_factory=list)
    unreferenced_candidates: list[str] = Field(default_factory=list)
    duplicate_blocks: list[str] = Field(default_factory=list)
    run_failed: bool = False
    gate_passed: bool = False
    gate_reason: str | None = None

    @field_validator("target_ratio")
    @classmethod
    def _target_ratio(cls, value: float) -> float:
        number = float(value)
        if not 0.0 < number <= 1.0:
            raise ValueError("target_ratio 必须在 (0,1]")
        return number

    @field_validator("ratio")
    @classmethod
    def _ratio(cls, value: float) -> float:
        number = float(value)
        if not 0.0 <= number <= 1.0:
            raise ValueError("ratio 必须在 [0,1]")
        return number

    @field_validator("gate_reason")
    @classmethod
    def _gate_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _one_of("gate_reason", value, COVERAGE_GATE_REASONS)

    @field_validator(
        "covered_keys",
        "uncovered_allowed",
        "unreferenced_candidates",
        "duplicate_blocks",
    )
    @classmethod
    def _deterministic_keys(cls, value: list[str]) -> list[str]:
        keys = [str(item) for item in (value or [])]
        if len(set(keys)) != len(keys):
            raise ValueError("覆盖率 key 列表不得有重复")
        return keys

    @model_validator(mode="after")
    def _consistent(self) -> "SourceCoverage":
        if self.blocks_covered > self.blocks_total:
            raise ValueError("blocks_covered 不能大于 blocks_total")
        if self.blocks_total == 0 and self.ratio != 1.0:
            raise ValueError("空文档的 ratio 必须是 1.0")
        if self.gate_passed and self.gate_reason is not None:
            raise ValueError("门通过时 gate_reason 必须为空")
        if not self.gate_passed and self.gate_reason is None:
            raise ValueError("门失败时必须给出 gate_reason")
        if self.run_failed and (self.gate_passed or self.gate_reason != "run_failed"):
            raise ValueError("run_failed 时门必须失败且原因码为 run_failed")
        return self


class ClauseMapFinding(BaseModel):
    """一条 Clause Map Finding（纯数据；落库由 E2.3/E2.7 负责）。

    ``evidence`` **不得含块正文**：只放 locator / hash / 结构坐标（正文可凭
    ``text_sha256`` 回查来源块）。
    """

    model_config = _STRICT

    finding_type: str
    reason_code: str
    target_kind: str
    target_ref: str
    severity: str = "warning"
    blocking: bool = False
    discriminator: str | None = None
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    impact: dict[str, Any] = Field(default_factory=dict)
    recommended_action: str | None = None

    @field_validator("finding_type")
    @classmethod
    def _finding_type(cls, value: str) -> str:
        return _one_of("finding_type", value, FINDING_TYPES)

    @field_validator("reason_code")
    @classmethod
    def _reason_code(cls, value: str) -> str:
        text = str(value or "").strip()
        if not _REASON_CODE_RE.fullmatch(text):
            raise ValueError(f"reason_code 必须是 {REASON_CODE_PATTERN_TEXT}（小写蛇形）")
        return text

    @field_validator("target_kind")
    @classmethod
    def _target_kind(cls, value: str) -> str:
        return _one_of("target_kind", value, FINDING_TARGET_KINDS)

    @field_validator("target_ref")
    @classmethod
    def _target_ref(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("target_ref 不能为空")
        return _short_text("target_ref", text, limit=255)

    @field_validator("severity")
    @classmethod
    def _severity(cls, value: str) -> str:
        return _one_of("severity", value, FINDING_SEVERITIES)

    @field_validator("recommended_action")
    @classmethod
    def _recommended_action(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _one_of("recommended_action", value, PROPOSAL_KINDS)

    @property
    def fingerprint(self) -> str:
        """Finding 稳定指纹（E1.1 口径；不含租户 / 运行，可跨运行去重与 reopen）。"""

        from ..services.rule_lifecycle_hash import compute_finding_fingerprint

        return compute_finding_fingerprint(
            finding_type=self.finding_type,
            reason_code=self.reason_code,
            target_kind=self.target_kind,
            target_ref=self.target_ref,
            discriminator=self.discriminator,
        )

    def to_upsert_input(self, *, rule_set_id: uuid.UUID, run_id: uuid.UUID) -> Any:
        """转成 E1.2 的落库入参（``extra="forbid"``：多一个键就失败）。"""

        from .rule_lifecycle import FindingUpsertInput

        return FindingUpsertInput(
            rule_set_id=rule_set_id,
            run_id=run_id,
            finding_type=self.finding_type,
            reason_code=self.reason_code,
            target_kind=self.target_kind,
            target_ref=self.target_ref,
            severity=self.severity,
            blocking=self.blocking,
            discriminator=self.discriminator,
            fingerprint=self.fingerprint,
            proposals=[],
            recommended_action=self.recommended_action,
            impact=dict(self.impact),
            evidence=[dict(item) for item in self.evidence],
        )


# ============================================================================
# Clause Map 结果
# ============================================================================


class ClauseMap(BaseModel):
    """一个 artifact 的文档级 Clause Map（块 + 条款 + 覆盖率）。"""

    model_config = _STRICT

    source: str
    file_name: str = ""
    file_type: str = ""
    blocks: list[SourceBlock] = Field(default_factory=list)
    clauses: list[Clause] = Field(default_factory=list)
    coverage: SourceCoverage
    unknown_block_ids: list[str] = Field(default_factory=list)
    promoted_block_ids: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _blocks_ordered(self) -> "ClauseMap":
        orders = [block.order for block in self.blocks]
        if orders != sorted(orders) or len(set(orders)) != len(orders):
            raise ValueError("blocks 必须按 order 升序且不重复")
        clause_ids = [clause.clause_id for clause in self.clauses]
        if len(set(clause_ids)) != len(clause_ids):
            raise ValueError("clause_id 在同一个 ClauseMap 内必须唯一（E2.3 以它为键）")
        return self


class ClauseMapResult(BaseModel):
    """一次 Clause Map 构建的完整结果（**E2.2 不落库**，由调用方决定持久化，Q3）。"""

    model_config = _STRICT

    mode: str
    status: str
    clause_map: ClauseMap | None = None
    findings: list[ClauseMapFinding] = Field(default_factory=list)
    stats: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)

    @field_validator("mode")
    @classmethod
    def _mode(cls, value: str) -> str:
        return _one_of("mode", value, CLAUSE_MAP_MODES)

    @field_validator("status")
    @classmethod
    def _status(cls, value: str) -> str:
        return _one_of("status", value, CLAUSE_MAP_STATUSES)

    @model_validator(mode="after")
    def _status_matches_payload(self) -> "ClauseMapResult":
        if self.status == "skipped" and (self.clause_map is not None or self.findings):
            raise ValueError("skipped 结果不得携带 clause_map / findings（零工作零写入）")
        if self.status == "failed":
            if self.clause_map is not None:
                raise ValueError("failed 结果不得携带 clause_map（块未知）")
            if not self.findings:
                raise ValueError("failed 结果必须带一条 run 级阻塞 Finding（绝不静默失败）")
        return self


ClauseSpec.model_rebuild()
ClauseMapResponse.model_rebuild()

__all__ = [
    "BLOCK_KINDS",
    "BLOCK_REF_ROLES",
    "CLAUSE_MAP_MODES",
    "CLAUSE_MAP_STATUSES",
    "CLAUSE_SPANS",
    "CLASSIFICATION_CATEGORIES",
    "COVERAGE_GATE_REASONS",
    "SOURCE_BLOCK_DESTINATIONS",
    "BlockClassification",
    "ClassificationResponse",
    "Clause",
    "ClauseBlockRef",
    "ClauseMap",
    "ClauseMapFinding",
    "ClauseMapResponse",
    "ClauseMapResult",
    "ClauseSegment",
    "ClauseSegmentSpec",
    "ClauseSpec",
    "SourceBlock",
    "SourceCoverage",
    "is_valid_clause_id",
]
