# -*- coding: utf-8 -*-
"""Task E2.2 / C1：文档级来源块与覆盖率内核（**确定性、零 DB 连接 / 零 LLM / 零网络**）。

依赖面（如实声明，勿再写成"零 DB 依赖"）：本模块只 import stdlib + pydantic + E1.1 哈希；
但经 :mod:`app.schemas.rule_clause` 词表常量会**间接加载** ``app.models.rule_lifecycle``
⇒ ``sqlalchemy`` / ``app.database`` 会进 ``sys.modules``（``create_engine`` 是惰性的）。
**不建连接、不触库、不发请求**：用例⑤ 用子进程断言 ``app.llm_client`` / ``openai`` 未被加载
且 ``engine.pool.checkedout() == 0``。

本模块解决"2000 字符独立 chunk 导致的跨段丢失与无法证明完整覆盖"的**确定性一半**：

1. :func:`build_source_blocks`：把提取器的 ``BlockMaterial`` 升成带稳定 id（``b{order}``）、
   规范化文本与 ``text_sha256`` 的 :class:`~app.schemas.rule_clause.SourceBlock`；
2. :func:`detect_duplicate_blocks`：同 artifact 内 ``text_sha256`` 完全相等 → ``duplicate_of``
   指向文档顺序最靠前的同哈希块（**位置 / bbox 只作证据不参与判定**；部分重叠与近重复都不是
   重复，近重复交 E2.5）；重复块**仍计入 ``blocks_total``**，绝不静默丢弃；
3. :func:`assign_destinations`：每个块必须有**最终去向** —— LLM 只给 5 个分类，
   ``uncovered`` 由引擎判定（无分类 / 是候选但没有任何条款引用）；重复块跟随其来源块；
4. :func:`compute_source_coverage` / :func:`merge_source_coverages`：口径**逐字复刻**
   ``tests/golden/golden_schema.compute_source_coverage``（分母是块数、``key=f"{source}#{id}"``、
   ``duplicate_of`` 传递覆盖、``total==0 → 1.0``），并按 §5 的公式给出发布门；
5. finding 工厂：``source_uncovered``（阻塞）、``source_ref_unknown`` /
   ``classifier_duplicate_block`` / ``sheet_skipped`` / ``clause_text_partial`` /
   ``source_block_promoted``（非阻塞）与 ``llm_*``（阻塞）。**evidence 只放 locator / hash /
   结构坐标，绝不放块正文**。

哈希与指纹一律复用 E1.1 的 :mod:`app.services.rule_lifecycle_hash`（与黄金集同源），
本模块不自己实现哈希，也不读设置、不写库（Q3：E2.2 **不落库**，键名由 E2.3 持久化）。

``source`` = artifact 的 ``content_hash``（``hash_artifact_bytes``，Q1）：零 DB 可复现，
与黄金集 ``artifact_sha256`` 一一对应；``page/sheet/row`` 只进 ``locator`` 与 evidence，
**不进** AST 引用（E2.1 硬契约只允许 ``source|block|text_sha256|artifact_id|run_id|chunk_index``）。
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..schemas.rule_clause import (
    BLOCK_KINDS,
    BLOCK_REF_ROLES,
    CLAUSE_MAP_MODES,
    CLAUSE_MAP_STATUSES,
    CLAUSE_SPANS,
    CLASSIFICATION_CATEGORIES,
    COVERAGE_GATE_REASONS,
    SOURCE_BLOCK_DESTINATIONS,
    BlockClassification,
    ClauseBlockRef,
    ClauseMapFinding,
    SourceBlock,
    SourceCoverage,
)
from .rule_lifecycle_hash import canonical_text_block, hash_text_block

__all__ = [
    "BLOCK_KINDS",
    "BLOCK_REF_ROLES",
    "CLAUSE_MAP_MODES",
    "CLAUSE_MAP_STATUSES",
    "CLAUSE_SPANS",
    "CLASSIFICATION_CATEGORIES",
    "COVERAGE_GATE_REASONS",
    "SOURCE_BLOCK_DESTINATIONS",
    "BlockMaterial",
    "BlockMaterialItem",
    "assign_destinations",
    "block_key",
    "build_classifier_duplicate_finding",
    "build_clause_text_finding",
    "build_coverage_findings",
    "build_llm_failure_finding",
    "build_promotion_finding",
    "build_sheet_skipped_finding",
    "build_source_blocks",
    "build_unknown_ref_finding",
    "compute_source_coverage",
    "detect_duplicate_blocks",
    "duplicate_origins",
    "build_extraction_failure_finding",
    "merge_source_coverages",
    "source_block_ref",
]

#: 覆盖门 1e-9 容差（浮点比较；与计划 §5 逐字一致）。
_RATIO_EPSILON = 1e-9

#: ``source_uncovered`` 的两类原因码（§5）：无分类 / 候选无条款引用。
REASON_BLOCK_UNCOVERED = "source_block_uncovered"
REASON_BLOCK_UNMATCHED = "source_block_unmatched"


# ============================================================================
# 提取器 → 建块层的输入（提取器只写事实，不写 id / 哈希 / 去向）
# ============================================================================


@dataclass(frozen=True)
class BlockMaterialItem:
    """提取器给出的一个**块素材**（没有 id / 哈希 / 分类 —— 那些由本模块与 LLM 决定）。

    坐标为介质专有：md/txt 用 ``line_start/line_end``，xlsx 用 ``sheet/row/merged_from``，
    pdf 用 ``page/line_*/bbox``，docx 用 ``paragraph/table_index/row``。
    """

    kind: str
    locator: str
    text: str
    page: int | None = None
    sheet: str | None = None
    row: int | None = None
    col: int | None = None
    paragraph: int | None = None
    line_start: int | None = None
    line_end: int | None = None
    bbox: tuple[float, float, float, float] | None = None
    table_index: int | None = None
    parent_id: str | None = None
    merged_from: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class BlockMaterial:
    """一次 ``extract_block_material`` 的结果（**不含**块 id / 哈希 / 覆盖率）。

    ``excluded_title_lines`` / ``excluded_header_rows`` 是"被判为文档标题或表头带而没有变成
    数据块"的行数——它们是**可观测事实**（用例 ①③ 断言），不是静默丢弃：
    md 的 H1 标题与 xlsx 的横幅行 + 多级表头行都在这里计数。
    """

    file_type: str
    materials: tuple[BlockMaterialItem, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    excluded_title_lines: int = 0
    excluded_header_rows: int = 0


# ============================================================================
# 建块 / 重复 / 去向
# ============================================================================


def block_key(source: str, block_id: str) -> str:
    """覆盖率的 key 形态：``{source}#{block_id}``（黄金集同口径）。"""

    return f"{source}#{block_id}"


def build_source_blocks(
    materials: Iterable[BlockMaterialItem],
    *,
    source: str,
    chunk_index_of: Callable[[str], tuple[int | None, int | None]] | None = None,
) -> list[SourceBlock]:
    """把块素材升为 :class:`SourceBlock`（``source`` 参与 key 与引用，不参与 id）。

    - ``id = f"b{order}"``（1-based 文档顺序）。**Q10 的稳定性边界与后果**：同字节 + 同提取器
      版本 ⇒ 同 id；提取器升级会改 id（id 由顺序派生），但 ``extractor_version`` 参与
      ``RuleSourceArtifact`` 唯一键，旧 AST 里的 ref 仍指向**旧 artifact**，不会错指到新块；
    - ``text`` 走 :func:`canonical_text_block`，``text_sha256 = hash_text_block(text)``；
    - ``destination`` 默认 ``uncovered``：**没被分类 / 没被引用的块就是未覆盖**（fail-closed，
      "LLM 没返回 ≠ 没有内容"）；
    - ``chunk_index_of`` 只在调用方传入旧链路 chunk 时使用：按块文本**精确子串**定位，
      找不到填 ``None``（Q2：chunk 是块序列的派生视图，**绝不猜**）。
    """

    blocks: list[SourceBlock] = []
    order = 0
    for item in materials:
        text = canonical_text_block(item.text)
        if not text.strip():
            continue
        order += 1
        first_chunk: int | None = None
        last_chunk: int | None = None
        if chunk_index_of is not None:
            located = chunk_index_of(text)
            if located:
                first_chunk, last_chunk = located
        blocks.append(
            SourceBlock(
                id=f"b{order}",
                order=order,
                kind=item.kind,
                text=text,
                text_sha256=hash_text_block(text),
                locator=item.locator,
                page=item.page,
                sheet=item.sheet,
                row=item.row,
                col=item.col,
                paragraph=item.paragraph,
                line_start=item.line_start,
                line_end=item.line_end,
                bbox=item.bbox,
                table_index=item.table_index,
                parent_id=item.parent_id,
                merged_from=dict(item.merged_from or {}),
                chunk_index=first_chunk,
                chunk_last_index=last_chunk,
                category=None,
                destination="uncovered",
            )
        )
    return blocks


def detect_duplicate_blocks(blocks: Sequence[SourceBlock]) -> list[SourceBlock]:
    """标出重复块：同 artifact 内 ``text_sha256`` 完全相等 → ``duplicate_of`` 指向最早者。

    只按 **canonical 文本哈希**判定（行尾空白差异算重复；改标点属近重复，交 E2.5）。
    返回新列表（不改输入），重复块**保留原 id 与顺序**（仍计入 ``blocks_total``）。
    """

    first_seen: dict[str, str] = {}
    out: list[SourceBlock] = []
    for block in blocks:
        origin = first_seen.get(block.text_sha256)
        if origin is None:
            first_seen[block.text_sha256] = block.id
            out.append(block)
            continue
        out.append(block.model_copy(update={"duplicate_of": origin}))
    return out


def duplicate_origins(blocks: Sequence[SourceBlock]) -> dict[str, str]:
    """``block id → 归约后的来源块 id``（非重复块映射到自己；重复块一路归约到最早者）。

    重复块的去向/分类必须与来源块一致（同内容同规则），否则按 ``duplicate_of`` 归约的下游
    （E2.3 持久化、E2.5 去重）会把被提升的候选连同来源块一起丢掉。
    """

    origins: dict[str, str] = {}
    for block in blocks:
        if block.duplicate_of:
            origins[block.id] = origins.get(block.duplicate_of, block.duplicate_of)
        else:
            origins[block.id] = block.id
    return origins


def _destination_for(category: str | None, key: str, referenced_keys: Collection[str]) -> str:
    if category is None:
        return "uncovered"
    if category == "rule_candidate" and key not in referenced_keys:
        return "uncovered"
    return category


def assign_destinations(
    blocks: Sequence[SourceBlock],
    classifications: Iterable[BlockClassification],
    referenced_keys: Collection[str],
    *,
    source: str,
) -> list[SourceBlock]:
    """给每个块定**最终去向**（``uncovered`` 由引擎判定，LLM 给不出）。

    - 无分类 → ``uncovered``；分类为 ``rule_candidate`` 但没有任何条款引用 → ``uncovered``；
    - 其余分类原样成为去向（``context`` / ``non_rule`` / ``definition`` / ``example``）；
    - **重复块跟随其来源块**（``duplicate_of``）：同内容同规则，去向必须一致，
      这样覆盖率的"重复块随来源块一起覆盖"才有确定语义；
    - 同块多条分类取**第一条**（冲突由 ``classifier_duplicate_block`` 报告，见 C2）。
    """

    by_block: dict[str, BlockClassification] = {}
    for item in classifications:
        by_block.setdefault(item.block, item)

    resolved: dict[str, tuple[str | None, str]] = {}
    for block in blocks:
        if block.duplicate_of:
            continue
        item = by_block.get(block.id)
        category = item.category if item is not None else None
        resolved[block.id] = (category, _destination_for(category, block_key(source, block.id), referenced_keys))

    out: list[SourceBlock] = []
    for block in blocks:
        if block.duplicate_of:
            origin = resolved.get(block.duplicate_of)
            if origin is None:  # pragma: no cover - 重复块必然指向更早的真实块
                origin = (None, "uncovered")
            resolved[block.id] = origin
        category, destination = resolved[block.id]
        out.append(block.model_copy(update={"category": category, "destination": destination}))
    return out


def source_block_ref(
    block: SourceBlock,
    *,
    source: str,
    role: str = "primary",
    chunk_index: int | None = None,
    artifact_id: str | None = None,
    run_id: str | None = None,
) -> ClauseBlockRef:
    """构造条款 → 块的引用（AST 投影走 ``ClauseBlockRef.to_ast_source_ref``）。"""

    return ClauseBlockRef(
        source=source,
        block=block.id,
        text_sha256=block.text_sha256,
        role=role,
        chunk_index=block.chunk_index if chunk_index is None else chunk_index,
        artifact_id=artifact_id,
        run_id=run_id,
    )


# ============================================================================
# 覆盖率与发布门
# ============================================================================


def _gate(
    *,
    blocks_total: int,
    blocks_covered: int,
    ratio: float,
    target_ratio: float,
    uncovered: Sequence[str],
    unreferenced: Sequence[str],
    run_failed: bool = False,
) -> tuple[bool, str | None]:
    """§5 的门公式（通过时 ``gate_reason`` 为空；失败时给最具体的原因）。

    ``run_failed`` 前置（审查修订 R3）：LLM 失败 / 提取失败 / IO 失败时，**数值再高也不放行**
    —— 否则"降级 run 恰好满足 0.9 数值门"会被误读成可以发布。原因码取根因，便于运维定位。
    """

    if run_failed:
        return False, "run_failed"
    if blocks_total <= 0:
        return False, "no_source_blocks"
    ratio_ok = ratio + _RATIO_EPSILON >= target_ratio
    strict_ok = target_ratio < 1.0 or (
        not uncovered and not unreferenced and blocks_covered == blocks_total
    )
    if ratio_ok and strict_ok:
        return True, None
    if target_ratio >= 1.0 and (uncovered or unreferenced or blocks_covered != blocks_total):
        return False, "uncovered_present"
    return False, "ratio_below_target"


def _coverage_payload(
    *,
    source: str,
    target_ratio: float,
    blocks_total: int,
    blocks_covered: int,
    covered_keys: Sequence[str],
    uncovered: Sequence[str],
    unreferenced: Sequence[str],
    duplicates: Sequence[str],
    run_failed: bool = False,
) -> SourceCoverage:
    ratio = round(blocks_covered / blocks_total, 6) if blocks_total else 1.0
    passed, reason = _gate(
        blocks_total=blocks_total,
        blocks_covered=blocks_covered,
        ratio=ratio,
        target_ratio=target_ratio,
        uncovered=uncovered,
        unreferenced=unreferenced,
        run_failed=run_failed,
    )
    return SourceCoverage(
        source=source,
        target_ratio=target_ratio,
        blocks_total=blocks_total,
        blocks_covered=blocks_covered,
        ratio=ratio,
        covered_keys=sorted(covered_keys),
        uncovered_allowed=sorted(uncovered),
        unreferenced_candidates=sorted(unreferenced),
        duplicate_blocks=sorted(duplicates),
        run_failed=run_failed,
        gate_passed=passed,
        gate_reason=reason,
    )


def compute_source_coverage(
    blocks: Sequence[SourceBlock],
    *,
    source: str,
    referenced_keys: Collection[str] = (),
    target_ratio: float = 1.0,
    run_failed: bool = False,
) -> SourceCoverage:
    """按黄金集口径算一个 artifact 的来源覆盖率与门（默认目标 100%）。

    ``referenced_keys`` 是**已被条款引用**的 block key 集合（``{source}#{block}``）；
    未被引用的 ``rule_candidate`` 块会被计入 ``unreferenced_candidates`` ——
    即使调用方忘了把它标成 ``uncovered``，1.0 门也不会误放行。

    ``run_failed``：本次 run 有 LLM / 提取 / IO 失败时置真 ⇒ 门必失败（原因码 ``run_failed``），
    下游必须把 ``gate_passed`` 与 ``status == "ok"`` 合取使用（审查修订 R3）。
    """

    covered: set[str] = set()
    uncovered: set[str] = set()
    duplicates: set[str] = set()
    unreferenced: set[str] = set()
    referenced = set(referenced_keys)
    total = 0

    for block in blocks:
        key = block_key(source, block.id)
        total += 1
        if block.duplicate_of:
            duplicates.add(key)
        if block.destination == "uncovered":
            uncovered.add(key)
            continue
        if block.destination == "rule_candidate":
            if key in referenced:
                covered.add(key)
            elif not block.duplicate_of:
                unreferenced.add(key)
            continue
        covered.add(key)

    # 重复块：其来源块被覆盖（或本身也是重复块）则视为已覆盖——同一内容不必重复计规则引用。
    for block in blocks:
        if not block.duplicate_of:
            continue
        origin = block_key(source, block.duplicate_of)
        if origin in covered or origin in duplicates:
            covered.add(block_key(source, block.id))

    return _coverage_payload(
        source=source,
        target_ratio=target_ratio,
        blocks_total=total,
        blocks_covered=len(covered),
        covered_keys=sorted(covered),
        uncovered=sorted(uncovered),
        unreferenced=sorted(unreferenced),
        duplicates=sorted(duplicates),
        run_failed=run_failed,
    )


def merge_source_coverages(
    coverages: Sequence[SourceCoverage],
    *,
    target_ratio: float | None = None,
    source: str | None = None,
    run_failed: bool | None = None,
) -> SourceCoverage:
    """把多个 artifact 的覆盖合并成**一次 run 的门**（E2.3/E2.7 的多文件规则集用）。

    合并口径：**同一 ``source`` 只计一次**（先到者为准，防止重复传参把比例算成 1.0）；
    分母相加、分子按 **key 并集**计数；未覆盖 / 未引用候选 / 重复块取并集；比例与门**重算**
    （不能直接复用子覆盖的门：一个文件 0.9、另一个 0.8 时合并门必须看总量）。
    ``run_failed`` 缺省 = 任一子覆盖失败（失败 run 的合并门必失败）。
    """

    unique: dict[str, SourceCoverage] = {}
    for item in coverages:
        unique.setdefault(item.source, item)
    items = list(unique.values())
    if target_ratio is None:
        target_ratio = items[0].target_ratio if items else 1.0
    if source is None:
        source = items[0].source if len(items) == 1 else ",".join(sorted(unique))
    if run_failed is None:
        run_failed = any(item.run_failed for item in items)

    covered = {key for item in items for key in item.covered_keys}
    uncovered = {key for item in items for key in item.uncovered_allowed}
    unreferenced = {key for item in items for key in item.unreferenced_candidates}
    duplicates = {key for item in items for key in item.duplicate_blocks}
    return _coverage_payload(
        source=source,
        target_ratio=float(target_ratio),
        blocks_total=sum(item.blocks_total for item in items),
        blocks_covered=len(covered),
        covered_keys=sorted(covered),
        uncovered=sorted(uncovered),
        unreferenced=sorted(unreferenced),
        duplicates=sorted(duplicates),
        run_failed=bool(run_failed),
    )


# ============================================================================
# Finding 工厂（全部纯函数；evidence 只放 locator / hash / 结构坐标）
# ============================================================================


def _sha256_text(text: str) -> str:
    """与 E1.1 同源的文本哈希（``hash_text_block`` = sha256(canonical_text_block)）。"""

    return hash_text_block(text)


def _block_evidence(block: SourceBlock, *, source: str, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    ref: dict[str, Any] = {
        "source": source,
        "block": block.id,
        "locator": block.locator,
        "text_sha256": block.text_sha256,
    }
    if block.page is not None:
        ref["page"] = block.page
    if block.sheet is not None:
        ref["sheet"] = block.sheet
    if block.row is not None:
        ref["row"] = block.row
    if extra:
        ref.update(extra)
    return {"kind": "source_block", "ref": ref}


def _block_finding(
    block: SourceBlock,
    *,
    source: str,
    finding_type: str,
    reason_code: str,
    severity: str,
    blocking: bool,
    recommended_action: str | None,
    impact: Mapping[str, Any] | None = None,
    extra_evidence: Mapping[str, Any] | None = None,
) -> ClauseMapFinding:
    return ClauseMapFinding(
        finding_type=finding_type,
        reason_code=reason_code,
        severity=severity,
        blocking=blocking,
        target_kind="source_block",
        target_ref=f"{block.locator}:{block.text_sha256}",
        discriminator=_sha256_text(block_key(source, block.id)),
        evidence=[_block_evidence(block, source=source, extra=extra_evidence)],
        impact=dict(impact or {}),
        recommended_action=recommended_action,
    )


def build_coverage_findings(blocks: Sequence[SourceBlock], *, source: str) -> list[ClauseMapFinding]:
    """未覆盖块 → ``source_uncovered``（阻塞，``recommended_action="recompile"``）。

    原因码区分两种情形：``source_block_uncovered``（LLM 一条分类都没给）与
    ``source_block_unmatched``（分类为候选但没有任何条款引用它）。重复块不重复报——
    它的来源块会报（去向一致）。
    """

    findings: list[ClauseMapFinding] = []
    for block in blocks:
        if block.destination != "uncovered" or block.duplicate_of:
            continue
        reason_code = REASON_BLOCK_UNCOVERED if block.category is None else REASON_BLOCK_UNMATCHED
        findings.append(
            _block_finding(
                block,
                source=source,
                finding_type="source_uncovered",
                reason_code=reason_code,
                severity="warning",
                blocking=True,
                recommended_action="recompile",
                impact={"coverage_gap": reason_code, "category": block.category},
            )
        )
    return findings


def build_unknown_ref_finding(source: str, block_id: str) -> ClauseMapFinding:
    """LLM 引用了不存在的 block id → 非阻塞 ``format_violation``（真实块一律不删）。"""

    return ClauseMapFinding(
        finding_type="format_violation",
        reason_code="source_ref_unknown",
        severity="warning",
        blocking=False,
        target_kind="source_block",
        target_ref=f"{source}#{block_id}"[:255],
        discriminator=_sha256_text(f"{source}#{block_id}"),
        evidence=[{"kind": "source_ref", "ref": {"source": source, "block": block_id, "known": False}}],
        impact={"coverage_gap": "unknown_ref"},
        recommended_action=None,
    )


def build_classifier_duplicate_finding(
    source: str, block_id: str, categories: Sequence[str]
) -> ClauseMapFinding:
    """同一块多条分类 → 取第一条，其余全部写进 evidence（非阻塞）。"""

    return ClauseMapFinding(
        finding_type="format_violation",
        reason_code="classifier_duplicate_block",
        severity="warning",
        blocking=False,
        target_kind="source_block",
        target_ref=f"{source}#{block_id}"[:255],
        discriminator=_sha256_text(f"{source}#{block_id}"),
        evidence=[
            {
                "kind": "classification",
                "ref": {"source": source, "block": block_id, "categories": list(categories)},
            }
        ],
        impact={"duplicate_entries": len(categories), "kept": categories[0] if categories else None},
        recommended_action=None,
    )


def build_sheet_skipped_finding(source: str, sheet: str) -> ClauseMapFinding:
    """启发式跳过整张工作表 → 非阻塞提示（"不静默丢弃"，§4）。"""

    return ClauseMapFinding(
        finding_type="uncertainty",
        reason_code="sheet_skipped",
        severity="info",
        blocking=False,
        target_kind="run",
        target_ref=source[:255],
        discriminator=_sha256_text(sheet),
        evidence=[{"kind": "sheet", "ref": {"source": source, "sheet": sheet, "reason": "heuristic_skip"}}],
        impact={"skipped_sheet": sheet},
        recommended_action="recompile",
    )


def build_llm_failure_finding(
    *,
    source: str,
    stage: str,
    reason_code: str,
    retry_count: int = 0,
    error_type: str | None = None,
) -> ClauseMapFinding:
    """LLM 不可用 / 输出不可用 → 阻塞 Finding（块列表仍保留，逐块报未覆盖）。"""

    finding_type = "executability_violation" if reason_code == "llm_unavailable" else "format_violation"
    return ClauseMapFinding(
        finding_type=finding_type,
        reason_code=reason_code,
        severity="error",
        blocking=True,
        target_kind="run",
        target_ref=source[:255],
        discriminator=_sha256_text(f"{stage}|{reason_code}"),
        evidence=[
            {
                "kind": "llm_call",
                "ref": {
                    "stage": stage,
                    "reason_code": reason_code,
                    "retry_count": int(retry_count),
                    "error_type": error_type,
                },
            }
        ],
        impact={"stage": stage, "retry_count": int(retry_count)},
        recommended_action="recompile",
    )


def build_clause_text_finding(
    *,
    source: str,
    clause_id: str,
    span: str,
    text_sha256: str,
    block_ids: Sequence[str],
) -> ClauseMapFinding:
    """``Clause.text`` 不是所属块原文的连续片段 → 非阻塞（Q11：避免 E2.3 拿到被改写的原文）。"""

    return ClauseMapFinding(
        finding_type="format_violation",
        reason_code="clause_text_partial",
        severity="warning",
        blocking=False,
        target_kind="run",
        target_ref=source[:255],
        discriminator=_sha256_text(f"{clause_id}|{text_sha256}"),
        evidence=[
            {
                "kind": "clause",
                "ref": {
                    "source": source,
                    "clause_id": clause_id,
                    "span": span,
                    "text_sha256": text_sha256,
                    "blocks": list(block_ids),
                },
            }
        ],
        impact={"span": span, "clause_id": clause_id},
        recommended_action="recompile",
    )


def build_promotion_finding(
    block: SourceBlock,
    *,
    source: str,
    category: str,
    duplicate_ids: Sequence[str] = (),
) -> ClauseMapFinding:
    """分类说 ``context``/``definition``/``example``，但条款切分把它当规则引用 → 提为候选。

    记录为**非阻塞提示**（"不静默"）：分类与切分不一致时以切分证据为准，但要让下游看见。
    ``duplicate_ids`` 是同一 ``text_sha256`` 的重复块（它们与源头**同时**被提升，
    否则按 ``duplicate_of`` 归约的下游会把候选丢掉）。
    """

    return _block_finding(
        block,
        source=source,
        finding_type="uncertainty",
        reason_code="source_block_promoted",
        severity="info",
        blocking=False,
        recommended_action=None,
        impact={
            "category": category,
            "promoted_to": "rule_candidate",
            "duplicates": list(duplicate_ids),
        },
        extra_evidence={"promoted_to": "rule_candidate", "duplicates": list(duplicate_ids)},
    )


def build_extraction_failure_finding(
    *, source: str, file_name: str, error_type: str
) -> ClauseMapFinding:
    """提取 / IO 失败 → run 级阻塞 Finding（`status="failed"`，绝不外抛，审查修订 R4）。"""

    ref = {"file_name": str(file_name or "")[:255], "error_type": str(error_type)[:120]}
    return ClauseMapFinding(
        finding_type="executability_violation",
        reason_code="extraction_failed",
        severity="error",
        blocking=True,
        target_kind="run",
        target_ref=(source or f"file:{file_name}")[:255],
        discriminator=_sha256_text(f"{file_name}|{error_type}"),
        evidence=[{"kind": "extraction", "ref": ref}],
        impact={"error_type": str(error_type)[:120]},
        recommended_action="recompile",
    )


def assert_finding_vocabulary() -> None:
    """自检：本模块产出的 reason_code 全部满足 ``^[a-z][a-z0-9_]{0,47}$``。"""

    for code in (
        REASON_BLOCK_UNCOVERED,
        REASON_BLOCK_UNMATCHED,
        "source_ref_unknown",
        "classifier_duplicate_block",
        "sheet_skipped",
        "llm_output_invalid",
        "llm_output_truncated",
        "llm_unavailable",
        "clause_text_partial",
        "source_block_promoted",
    ):
        ClauseMapFinding(
            finding_type="uncertainty",
            reason_code=code,
            target_kind="run",
            target_ref="self-check",
        )
