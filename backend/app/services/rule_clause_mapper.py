# -*- coding: utf-8 -*-
"""Task E2.2 / C2：文档级 Clause Map 的 **LLM 层**（分类 + 条款切分），零落库。

两次 LLM 调用（Q6 裁决，全部走 ``prompt_templates.py`` 的**租户可覆盖模板**）：

1. :func:`classify_blocks` —— 第一次 LLM **只做 block 分类**（5 个词表值，不给 ``uncovered``），
   按块数分批（Q7），漏项 / 未知 id / 同块重复条目都被记录；
2. :func:`map_clauses` —— 第二次 LLM 把**全量块**（含 context / non_rule，**不许只送候选**）
   切成可独立判定的条款，允许跨块 / 跨页 / 跨 chunk，引用的块全部保留。

"LLM 没返回 ≠ 没有内容"（Task E2.2 §4 降级矩阵）在本模块的落点：

- LLM 漏块 → 该块留在 ``blocks`` 里、``destination="uncovered"`` + 阻塞 Finding；
- 未知 block id → 忽略该条但不动任何真实块，非阻塞 ``source_ref_unknown``；
- 同块多条且冲突 → 取第一条，全部写进 evidence，非阻塞 ``classifier_duplicate_block``；
- JSON 非法 / 截断 / 超时 / ``LLMError`` → **带错误重试 1 次**，仍失败 ``status="degraded"``、
  全部块 ``uncovered``，原因码 ``llm_output_invalid`` / ``llm_output_truncated`` / ``llm_unavailable``；
- ``rules.parser_v2_mode=off`` → ``status="skipped"``：**不读文件、不建块、不调 LLM、不产 Finding**。

**开关只吃快照**：:func:`resolve_clause_map_mode` 是纯函数（``off`` / ``shadow`` / ``live``
四态：裸 ``canary`` 按 E1.3 先例降级为 shadow + warning），本模块**绝不**调用
``get_setting`` / ``get_pipeline_flags``（仓库有 AST 守卫测试；快照由任务启动时捕获，运行中不漂移）。

零落库（Q3）：本模块只返回 :class:`~app.schemas.rule_clause.ClauseMapResult`，不建表、
不写 ``run.stats``；键名由 E2.3 持久化。提示词覆盖值由调用方传入（``prompts=``），
因此本模块保持零 DB：E2.3 用 ``get_prompt(db, tenant_id, key)`` 读覆盖后传进来。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..llm_client import ERROR_INVALID_RESPONSE, LLMError
from ..prompt_templates import get_prompt_default
from ..schemas.rule_clause import (
    BlockClassification,
    ClassificationResponse,
    Clause,
    ClauseBlockRef,
    ClauseMap,
    ClauseMapFinding,
    ClauseMapResponse,
    ClauseMapResult,
    ClauseSegment,
    SourceBlock,
    is_valid_clause_id,
)
from .rule_document_import_service import build_import_context, extract_block_material
from .rule_lifecycle_hash import hash_artifact_bytes, hash_text_block
from .rule_source_blocks import (
    assign_destinations,
    block_key,
    build_classifier_duplicate_finding,
    build_clause_text_finding,
    build_coverage_findings,
    build_extraction_failure_finding,
    build_llm_failure_finding,
    build_promotion_finding,
    build_sheet_skipped_finding,
    build_source_blocks,
    build_unknown_ref_finding,
    compute_source_coverage,
    detect_duplicate_blocks,
    duplicate_origins,
    source_block_ref,
)

logger = logging.getLogger(__name__)

#: 任务标识（写进 stats，便于 E2.3/E2.7 观测与回滚圈定）。
CLAUSE_MAP_TASK_ID = "E2.2"

#: 规则解析 V2 开关（**只在常量与快照之间出现**，绝不直读设置）。
MODE_KEY = "rules.parser_v2_mode"

#: 本模块面对的开关生效形态（``on`` 在 E2.2 是 live：clause map 可用于替代分块解析）。
CLAUSE_MAP_MODES: tuple[str, ...] = ("off", "shadow", "live")

#: 分类阶段每批最多送多少个块（Q7：按**块数**分批，禁止退回按 2000 字符切文本）。
DEFAULT_CLASSIFY_BATCH_BLOCKS = 40

#: 两次 LLM 调用的固定参数（结构与温度都要稳；不保存思维链，关思考以省预算）。
LLM_CALL_PARAMS: dict[str, Any] = {
    "temperature": 0.0,
    "max_tokens": 4096,
    "disable_thinking": True,
}

#: 默认重试次数（"带错误重试 1 次"，§4）。
DEFAULT_RETRY_LIMIT = 1

#: 分类与映射的提示词 key（租户可覆盖；默认值来自 ``prompt_templates``）。
CLASSIFY_SYSTEM_KEY = "rule_clause.classify.system"
CLASSIFY_USER_KEY = "rule_clause.classify.user"
MAP_SYSTEM_KEY = "rule_clause.map.system"
MAP_USER_KEY = "rule_clause.map.user"

#: 分类说"不是规则"，但条款切分把它当规则引用 → 提为候选并留痕（"不静默"）。
PROMOTABLE_CATEGORIES: tuple[str, ...] = ("context", "definition", "example")

#: 截断类 JSON 错误的特征（``llm_client`` 只给 ``invalid_response``，截断与非法靠解码器消息区分）。
_TRUNCATION_HINTS: tuple[str, ...] = (
    "unterminated",
    "expecting ',' delimiter",
    "expecting property name",
    "expecting ':' delimiter",
    "unexpected end of json",
)


# ============================================================================
# 提示词（租户覆盖由调用方注入，本模块只做渲染与缺省）
# ============================================================================


class _SafeFormat(dict):
    """缺占位符渲染为空串（租户模板可能少写/多写占位符，但**不得因此中断解析**）。"""

    def __missing__(self, key: str) -> str:
        return ""


def _render(template: str, values: Mapping[str, Any]) -> str:
    try:
        return template.format_map(_SafeFormat(values))
    except (IndexError, ValueError, TypeError):  # pragma: no cover - 防御异常模板
        logger.warning("规则条款提示词渲染失败，退化为原样模板", exc_info=True)
        return template


@dataclass(frozen=True)
class ClauseMapPrompts:
    """四个提示词（默认值来自 :mod:`app.prompt_templates`；租户覆盖由 E2.3 注入）。"""

    classify_system: str = get_prompt_default(CLASSIFY_SYSTEM_KEY)
    classify_user: str = get_prompt_default(CLASSIFY_USER_KEY)
    map_system: str = get_prompt_default(MAP_SYSTEM_KEY)
    map_user: str = get_prompt_default(MAP_USER_KEY)

    @classmethod
    def resolve(cls, overrides: Mapping[str, str] | None = None) -> "ClauseMapPrompts":
        """用租户覆盖值合并默认模板（空值 / 缺失一律回落默认）。"""

        values = {key: get_prompt_default(key) for key in PROMPT_KEYS}
        for key, value in (overrides or {}).items():
            if key in values and isinstance(value, str) and value.strip():
                values[key] = value
        return cls(
            classify_system=values[CLASSIFY_SYSTEM_KEY],
            classify_user=values[CLASSIFY_USER_KEY],
            map_system=values[MAP_SYSTEM_KEY],
            map_user=values[MAP_USER_KEY],
        )


#: 四个提示词 key（顺序固定，便于快照与审计）。
PROMPT_KEYS: tuple[str, ...] = (
    CLASSIFY_SYSTEM_KEY,
    CLASSIFY_USER_KEY,
    MAP_SYSTEM_KEY,
    MAP_USER_KEY,
)


# ============================================================================
# 开关解析（纯函数，只吃快照）
# ============================================================================


@dataclass(frozen=True)
class ModeResolution:
    """模式解析结果：``mode`` + 声明/生效形态 + 需要向上报告的 warning。"""

    mode: str
    declared: str | None = None
    effective: str | None = None
    warnings: tuple[str, ...] = ()


def _flag_entry(payload: Any) -> Any:
    """从各种形态的快照里取出 ``rules.parser_v2_mode`` 条目（鸭子类型，不依赖 E0.1 实现）。"""

    if payload is None:
        return None
    if hasattr(payload, "flag"):  # PipelineFlagsSnapshot
        try:
            return payload.flag(MODE_KEY)
        except Exception:  # pragma: no cover - 快照实现不应抛
            return None
    if isinstance(payload, Mapping):
        for container_key in ("flags", "modes", "effective"):
            inner = payload.get(container_key)
            if isinstance(inner, Mapping) and MODE_KEY in inner:
                return inner[MODE_KEY]
        if MODE_KEY in payload:
            return payload[MODE_KEY]
    return None


def _entry_effective(entry: Any) -> str | None:
    """把条目归一为生效形态字符串（``FlagResolution`` / ``{effective:...}`` / 裸字符串）。"""

    if entry is None:
        return None
    if isinstance(entry, str):
        return entry.strip().lower() or None
    if isinstance(entry, Mapping):
        for key in ("effective", "mode", "value"):
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
        return None
    for attr in ("effective", "mode"):
        value = getattr(entry, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return None


def _entry_declared(entry: Any) -> str | None:
    """声明形态（``FlagResolution.mode``；裸字符串时与生效形态相同）。"""

    if isinstance(entry, Mapping):
        value = entry.get("mode")
        return value.strip().lower() if isinstance(value, str) and value.strip() else None
    value = getattr(entry, "mode", None)
    if isinstance(value, str) and value.strip():
        return value.strip().lower()
    return None


def _kill_switch_on(payload: Any) -> bool:
    """快照里是否显式声明了 Kill Switch（防御性二次判定，绝不读设置）。"""

    if not isinstance(payload, Mapping):
        return False
    for container_key in ("global", None):
        container = payload if container_key is None else payload.get(container_key)
        if isinstance(container, Mapping):
            value = container.get("kill_switch")
            if isinstance(value, bool) and value:
                return True
            if isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "on"}:
                return True
    return False


def describe_mode_resolution(flags_snapshot: Any) -> ModeResolution:
    """把开关快照解析为四态模式（纯函数：不读设置、不开会话、不写行、不抛异常）。

    fail-closed 顺序：

    1. Kill Switch / 快照缺失 / 缺 key / 非法值 → ``off``（默认关闭）；
    2. ``shadow`` → ``shadow``；
    3. 裸 ``canary`` → ``shadow`` + warning（E1.3 先例：V2 读路径未接入前只写影子）；
    4. ``on`` → ``live``。
    """

    entry = _flag_entry(flags_snapshot)
    declared = _entry_declared(entry)
    effective = _entry_effective(entry)
    if _kill_switch_on(flags_snapshot):
        return ModeResolution(mode="off", declared=declared, effective=effective)
    if effective in (None, "off", "disabled", "false", "0"):
        return ModeResolution(mode="off", declared=declared, effective=effective)
    if effective == "shadow":
        return ModeResolution(mode="shadow", declared=declared, effective=effective)
    if effective == "on":
        return ModeResolution(mode="live", declared=declared, effective=effective)
    if effective == "canary":
        warning = (
            "rules.parser_v2_mode=canary 未落在白名单内：按 E1.3 先例降级为 shadow，"
            "本次只产影子结果，不作解析依据"
        )
        logger.warning(warning)
        return ModeResolution(
            mode="shadow", declared=declared or "canary", effective=effective, warnings=(warning,)
        )
    # 未知声明值：fail-closed（与 get_pipeline_flags 的非法值处理一致）
    return ModeResolution(mode="off", declared=declared or effective, effective=effective)


def resolve_clause_map_mode(flags_snapshot: Any) -> str:
    """``off`` / ``shadow`` / ``live``（只吃任务启动时捕获的快照）。"""

    return describe_mode_resolution(flags_snapshot).mode


# ============================================================================
# LLM 调用（带错误重试 1 次；只留结构化结果，不存正文/思维链）
# ============================================================================


def _output_error_code(exc: Exception) -> str:
    """把 LLM 异常折成原因码：输出不可用（invalid / truncated）与调用不可用分开。"""

    if isinstance(exc, LLMError) and getattr(exc, "error_type", "") == ERROR_INVALID_RESPONSE:
        message = str(exc).lower()
        if any(hint in message for hint in _TRUNCATION_HINTS):
            return "llm_output_truncated"
        return "llm_output_invalid"
    return "llm_unavailable"


@dataclass(frozen=True)
class _CallOutcome:
    value: Any = None
    retry_count: int = 0
    error_code: str | None = None
    error_type: str | None = None
    calls: int = 0


def _call_model(
    llm: Any,
    messages: list[dict[str, str]],
    model_cls: Any,
    *,
    stage: str,
    retry_limit: int = DEFAULT_RETRY_LIMIT,
) -> _CallOutcome:
    """调一次 LLM 并把出参校验成 ``model_cls``；失败**带错误重试 1 次**后降级。"""

    last_code: str | None = None
    last_type: str | None = None
    calls = 0
    for attempt in range(retry_limit + 1):
        current = messages if attempt == 0 else _with_retry_note(messages, last_code)
        calls += 1
        try:
            payload = llm.chat_json(messages=current, **LLM_CALL_PARAMS)
        except Exception as exc:  # noqa: BLE001 - 任何调用期异常都必须降级而不是炸掉导入
            last_code = _output_error_code(exc)
            last_type = getattr(exc, "error_type", None) or type(exc).__name__
            logger.warning("规则条款 %s 第 %d 次调用失败：%s", stage, calls, exc)
            continue
        if not isinstance(payload, dict):
            last_code = "llm_output_invalid"
            last_type = type(payload).__name__
            continue
        try:
            return _CallOutcome(
                value=model_cls.model_validate(payload),
                retry_count=attempt,
                error_code=None,
                error_type=None,
                calls=calls,
            )
        except Exception as exc:  # 出参不合契约 = 输出不可用（与 JSON 非法同路）
            last_code = "llm_output_invalid"
            last_type = type(exc).__name__
            logger.warning("规则条款 %s 第 %d 次出参不合契约：%s", stage, calls, exc)
    return _CallOutcome(
        value=None, retry_count=retry_limit, error_code=last_code, error_type=last_type, calls=calls
    )


def _with_retry_note(messages: list[dict[str, str]], error_code: str | None) -> list[dict[str, str]]:
    """重试时把上一次的失败原因带给模型（"带错误重试"），正文与结构都不含思维链。"""

    note = (
        f"\n\n[上一次输出不可用：{error_code or 'llm_output_invalid'}]"
        "请严格按输出契约只输出合法 JSON，不要输出任何解释文字。"
    )
    return [*messages[:-1], {**messages[-1], "content": messages[-1]["content"] + note}]


# ============================================================================
# 渲染块清单（全量；每个 block id 恰好一次）
# ============================================================================


def _render_blocks(blocks: Sequence[SourceBlock], *, with_category: bool) -> str:
    lines: list[str] = []
    for block in blocks:
        header = f"[{block.id}] kind={block.kind} locator={block.locator}"
        if with_category:
            header += f" category={block.category or 'unknown'}"
        lines.append(header)
        lines.append(block.text)
        lines.append("")
    return "\n".join(lines).strip()


def _source_context(material: Any) -> str:
    """文档级声明（场景 / 术语 / 备注）渲染成提示词头部上下文；失败不影响解析。"""

    metadata = getattr(material, "metadata", None)
    if not isinstance(metadata, Mapping):
        return ""
    try:
        return build_import_context(dict(metadata))
    except Exception:  # pragma: no cover - 声明渲染失败不应阻断解析
        logger.warning("渲染文档级声明失败（不影响块分类）", exc_info=True)
        return ""


# ============================================================================
# 第一次 LLM：块分类
# ============================================================================


@dataclass(frozen=True)
class ClassificationOutcome:
    """分类结果 + 漏项 / 未知 id / 重复条目 / 降级信息。"""

    classifications: tuple[BlockClassification, ...] = ()
    unknown_block_ids: tuple[str, ...] = ()
    duplicate_block_ids: tuple[str, ...] = ()
    duplicate_entries: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    retry_count: int = 0
    calls: int = 0
    batches: int = 0
    error_code: str | None = None
    error_type: str | None = None


def _batched(blocks: Sequence[SourceBlock], size: int) -> list[list[SourceBlock]]:
    if size <= 0:
        size = len(blocks) or 1
    return [list(blocks[index : index + size]) for index in range(0, len(blocks), size)] or []


def classify_blocks(
    llm: Any,
    blocks: Sequence[SourceBlock],
    *,
    prompts: ClauseMapPrompts | None = None,
    source_context: str = "",
    file_name: str = "",
    file_type: str = "",
    batch_size: int = DEFAULT_CLASSIFY_BATCH_BLOCKS,
    retry_limit: int = DEFAULT_RETRY_LIMIT,
) -> ClassificationOutcome:
    """第一次 LLM：只给 5 个分类（``uncovered`` 由引擎判），按块数分批。"""

    prompts = prompts or ClauseMapPrompts.resolve()
    known = {block.id: block for block in blocks}
    batches = _batched(blocks, batch_size)
    collected: dict[str, list[BlockClassification]] = {}
    unknown: list[str] = []
    retry_total = 0
    calls = 0
    error_code: str | None = None
    error_type: str | None = None

    for index, batch in enumerate(batches, start=1):
        user = _render(
            prompts.classify_user,
            {
                "file_name": file_name,
                "file_type": file_type,
                "import_context": source_context,
                "batch_index": index,
                "batch_total": len(batches),
                "block_count": len(batch),
                "blocks": _render_blocks(batch, with_category=False),
            },
        )
        outcome = _call_model(
            llm,
            [
                {"role": "system", "content": prompts.classify_system},
                {"role": "user", "content": user},
            ],
            ClassificationResponse,
            stage="classify",
            retry_limit=retry_limit,
        )
        retry_total += outcome.retry_count
        calls += outcome.calls
        if outcome.error_code:
            error_code = outcome.error_code
            error_type = outcome.error_type
            break
        for item in outcome.value.blocks:
            if item.block not in known:
                if item.block not in unknown:
                    unknown.append(item.block)
                continue
            collected.setdefault(item.block, []).append(item)

    ordered = tuple(
        collected[block.id][0] for block in blocks if block.id in collected
    )
    duplicates = tuple(
        block.id for block in blocks if len(collected.get(block.id, ())) > 1
    )
    duplicate_entries = {
        block_id: tuple(item.category for item in items)
        for block_id, items in collected.items()
        if len(items) > 1
    }
    return ClassificationOutcome(
        classifications=ordered,
        unknown_block_ids=tuple(unknown),
        duplicate_block_ids=duplicates,
        duplicate_entries=duplicate_entries,
        retry_count=retry_total,
        calls=calls,
        batches=len(batches),
        error_code=error_code,
        error_type=error_type,
    )


# ============================================================================
# 第二次 LLM：条款切分与来源映射
# ============================================================================


@dataclass(frozen=True)
class ClauseMappingOutcome:
    """条款切分结果 + 未知引用 / 降级信息。"""

    clauses: tuple[Clause, ...] = ()
    unknown_block_ids: tuple[str, ...] = ()
    retry_count: int = 0
    calls: int = 0
    error_code: str | None = None
    error_type: str | None = None
    sanitized_clause_ids: int = 0
    clause_id_collisions: int = 0
    warnings: tuple[str, ...] = ()
    stats: Mapping[str, Any] = field(default_factory=dict)


def _unique_clause_id(preferred: str, used: set[str], reserved: set[str]) -> tuple[str, bool]:
    """返回 ``(可用 clause_id, 是否改名)``：撞名时加 ``-N`` 后缀（后缀本身合形且稳定）。"""

    if preferred not in used and preferred not in reserved:
        return preferred, False
    base = preferred[:60]
    suffix = 2
    while f"{base}-{suffix}" in used or f"{base}-{suffix}" in reserved:
        suffix += 1
    return f"{base}-{suffix}", True


def _clause_span(text: str, block_texts: Sequence[str]) -> str:
    """Q11：``Clause.text`` 必须是所属块文本的连续片段，否则 ``partial``。"""

    if not text.strip():
        return "partial"
    joined = "\n".join(block_texts)
    return "exact" if text in joined else "partial"


def _resolve_segment(
    spec: Any,
    *,
    known: Mapping[str, SourceBlock],
    source: str,
    artifact_id: str | None,
    run_id: str | None,
    unknown: list[str],
) -> ClauseSegment | None:
    refs: list[ClauseBlockRef] = []
    for block_id in spec.blocks or []:
        block = known.get(str(block_id))
        if block is None:
            text_id = str(block_id)
            if text_id not in unknown:
                unknown.append(text_id)
            continue
        refs.append(
            source_block_ref(block, source=source, role="referenced", artifact_id=artifact_id, run_id=run_id)
        )
    refs.sort(key=lambda ref: known[ref.block].order)
    if not refs and not str(spec.text or "").strip():
        return None
    return ClauseSegment(text=str(spec.text or ""), source_refs=refs)


def map_clauses(
    llm: Any,
    blocks: Sequence[SourceBlock],
    *,
    source: str,
    prompts: ClauseMapPrompts | None = None,
    source_context: str = "",
    file_name: str = "",
    file_type: str = "",
    artifact_id: str | None = None,
    run_id: str | None = None,
    retry_limit: int = DEFAULT_RETRY_LIMIT,
) -> ClauseMappingOutcome:
    """第二次 LLM：条款切分 + 跨块来源引用（**送全量块**，Q7）。

    引用按**文档顺序**排序去重；未知 block id 记进 ``unknown_block_ids``（不静默截断）。
    """

    prompts = prompts or ClauseMapPrompts.resolve()
    known = {block.id: block for block in blocks}
    user = _render(
        prompts.map_user,
        {
            "file_name": file_name,
            "file_type": file_type,
            "import_context": source_context,
            "block_count": len(blocks),
            "blocks": _render_blocks(blocks, with_category=True),
        },
    )
    outcome = _call_model(
        llm,
        [
            {"role": "system", "content": prompts.map_system},
            {"role": "user", "content": user},
        ],
        ClauseMapResponse,
        stage="map",
        retry_limit=retry_limit,
    )
    if outcome.error_code:
        return ClauseMappingOutcome(
            retry_count=outcome.retry_count,
            calls=outcome.calls,
            error_code=outcome.error_code,
            error_type=outcome.error_type,
            stats={"clauses_total": 0, "unknown_refs": 0, "partial_span": 0},
        )

    unknown: list[str] = []
    clauses: list[Clause] = []
    partial = 0
    sanitized_ids = 0
    collisions = 0
    # 合法 id 先全量保留：回落 id 不得抢占 LLM 自己给出的合法 id（审查修订 R2）
    reserved_ids = {
        spec.clause_id.strip()
        for spec in outcome.value.clauses
        if is_valid_clause_id(spec.clause_id)
    }
    used_ids: set[str] = set()
    for index, spec in enumerate(outcome.value.clauses, start=1):
        changed = False
        if is_valid_clause_id(spec.clause_id):
            clause_id, changed = _unique_clause_id(spec.clause_id.strip(), used_ids, set())
        else:  # 中文 / 带空格等不合形 id：回落为文档顺序 id，绝不因此丢掉条款与引用
            clause_id, changed = _unique_clause_id(f"c{index}", used_ids, reserved_ids)
            sanitized_ids += 1
        if changed:
            collisions += 1
        used_ids.add(clause_id)
        refs: list[ClauseBlockRef] = []
        for block_id in spec.blocks or []:
            block = known.get(str(block_id))
            if block is None:
                text_id = str(block_id)
                if text_id not in unknown:
                    unknown.append(text_id)
                continue
            refs.append(
                source_block_ref(block, source=source, role="primary", artifact_id=artifact_id, run_id=run_id)
            )
        refs.sort(key=lambda ref: known[ref.block].order)
        deduped: list[ClauseBlockRef] = []
        for ref in refs:
            if all(existing.block != ref.block for existing in deduped):
                deduped.append(ref)

        block_ids = [ref.block for ref in deduped]
        clause_unknown = [
            str(item)
            for item in (spec.blocks or [])
            if str(item) not in known
        ]
        orders = sorted(known[block_id].order for block_id in block_ids)
        contiguous = not orders or orders[-1] - orders[0] + 1 == len(orders)
        span = _clause_span(str(spec.text or ""), [known[block_id].text for block_id in block_ids])
        if span == "partial":
            partial += 1
        condition = [
            segment
            for segment in (
                _resolve_segment(
                    item,
                    known=known,
                    source=source,
                    artifact_id=artifact_id,
                    run_id=run_id,
                    unknown=unknown,
                )
                for item in spec.condition or []
            )
            if segment is not None
        ]
        exceptions = [
            segment
            for segment in (
                _resolve_segment(
                    item,
                    known=known,
                    source=source,
                    artifact_id=artifact_id,
                    run_id=run_id,
                    unknown=unknown,
                )
                for item in spec.exceptions or []
            )
            if segment is not None
        ]
        clauses.append(
            Clause(
                clause_id=clause_id,
                text=str(spec.text or ""),
                block_ids=block_ids,
                source_refs=deduped,
                span=span,
                contiguous=contiguous,
                condition=condition,
                exceptions=exceptions,
                unknown_block_ids=list(dict.fromkeys(clause_unknown)),
            )
        )

    warnings: tuple[str, ...] = ()
    if sanitized_ids or collisions:
        warnings = (
            f"clause_id 归一：{sanitized_ids} 条不合形（回落为 c{{index}}）、"
            f"{collisions} 条撞名（加 -N 后缀）；条款与块引用都保留",
        )
    return ClauseMappingOutcome(
        clauses=tuple(clauses),
        unknown_block_ids=tuple(unknown),
        retry_count=outcome.retry_count,
        calls=outcome.calls,
        error_code=None,
        error_type=None,
        sanitized_clause_ids=sanitized_ids,
        clause_id_collisions=collisions,
        warnings=warnings,
        stats={
            "clauses_total": len(clauses),
            "unknown_refs": len(unknown),
            "partial_span": partial,
            "clause_ids_sanitized": sanitized_ids,
            "clause_id_collisions": collisions,
        },
    )


# ============================================================================
# 编排：文件 → 块 → 分类 → 条款 → 覆盖率 → Finding（**不落库**）
# ============================================================================


def _referenced_maps(
    clauses: Sequence[Clause], source: str
) -> tuple[set[str], list[str]]:
    """所有条款引用（正文 + 条件 + 例外）→ ``(key 集合, 引用到的 block id 列表)``。"""

    keys: set[str] = set()
    ids: list[str] = []
    for clause in clauses:
        refs = list(clause.source_refs)
        for segment in clause.condition + clause.exceptions:
            refs.extend(segment.source_refs)
        for ref in refs:
            keys.add(block_key(source, ref.block))
            if ref.block not in ids:
                ids.append(ref.block)
    return keys, ids


def _build_findings(
    *,
    source: str,
    material: Any,
    blocks: Sequence[SourceBlock],
    classification: ClassificationOutcome,
    mapping: ClauseMappingOutcome,
    clauses: Sequence[Clause],
    promoted: Sequence[str],
    origin_duplicates: Mapping[str, Sequence[str]] | None = None,
) -> list[ClauseMapFinding]:
    """按固定顺序组装 Finding（可复现的顺序本身就是契约的一部分）。"""

    findings: list[ClauseMapFinding] = []
    if classification.error_code:
        findings.append(
            build_llm_failure_finding(
                source=source,
                stage="classify",
                reason_code=classification.error_code,
                retry_count=classification.retry_count,
                error_type=classification.error_type,
            )
        )
    if mapping.error_code:
        findings.append(
            build_llm_failure_finding(
                source=source,
                stage="map",
                reason_code=mapping.error_code,
                retry_count=mapping.retry_count,
                error_type=mapping.error_type,
            )
        )

    metadata = getattr(material, "metadata", None)
    if isinstance(metadata, Mapping):
        for sheet in metadata.get("skipped_sheets") or []:
            findings.append(build_sheet_skipped_finding(source, str(sheet)))

    by_block = {block.id: block for block in blocks}
    original_categories = {item.block: item.category for item in classification.classifications}
    for block_id in classification.duplicate_block_ids:
        entries = list(classification.duplicate_entries.get(block_id, ()))
        findings.append(build_classifier_duplicate_finding(source, block_id, entries))

    for block_id in dict.fromkeys(
        [*classification.unknown_block_ids, *mapping.unknown_block_ids]
    ):
        findings.append(build_unknown_ref_finding(source, block_id))

    for clause in clauses:
        if clause.span != "partial":
            continue
        findings.append(
            build_clause_text_finding(
                source=source,
                clause_id=clause.clause_id,
                span=clause.span,
                text_sha256=hash_text_block(clause.text),
                block_ids=clause.block_ids,
            )
        )

    # 提升只对**来源块**报一条（重复块与它同去同留，写在 evidence 里即可，避免刷屏）
    duplicates_by_origin = origin_duplicates or {}
    for block_id in promoted:
        if duplicates_by_origin and block_id not in duplicates_by_origin:
            continue
        block = by_block.get(block_id)
        if block is None:  # pragma: no cover - promoted 只可能来自真实块
            continue
        findings.append(
            build_promotion_finding(
                block,
                source=source,
                category=original_categories.get(block_id, ""),
                duplicate_ids=duplicates_by_origin.get(block_id, ()),
            )
        )

    findings.extend(build_coverage_findings(blocks, source=source))
    return findings


def _stats(
    *,
    resolution: ModeResolution,
    blocks: Sequence[SourceBlock],
    clauses: Sequence[Clause],
    classification: ClassificationOutcome,
    mapping: ClauseMappingOutcome,
    coverage: Any,
    promoted: Sequence[str],
    skipped_sheets: Sequence[str],
    unknown_ids: Sequence[str],
) -> dict[str, Any]:
    """E2.3/E2.7 要持久化的键（**本模块只返回，不写库**，Q12 登记）。"""

    omitted = sum(1 for block in blocks if block.category is None)
    return {
        "task": CLAUSE_MAP_TASK_ID,
        "mode": resolution.mode,
        "declared_mode": resolution.declared,
        "effective_mode": resolution.effective,
        "blocks_total": coverage.blocks_total,
        "blocks_covered": coverage.blocks_covered,
        "blocks_uncovered": len(coverage.uncovered_allowed),
        "blocks_duplicate": len(coverage.duplicate_blocks),
        "blocks_omitted_by_llm": omitted,
        "clauses_total": len(clauses),
        "clause_ids_sanitized": mapping.sanitized_clause_ids,
        "clause_id_collisions": mapping.clause_id_collisions,
        "clauses_partial_span": sum(1 for clause in clauses if clause.span == "partial"),
        "promoted_blocks": len(promoted),
        "unknown_block_ids": len(dict.fromkeys(unknown_ids)),
        "skipped_sheets": len(list(skipped_sheets)),
        "llm_classify_batches": classification.batches,
        "llm_classify_calls": classification.calls,
        "llm_map_calls": mapping.calls,
        "llm_retry_count": classification.retry_count + mapping.retry_count,
        "ratio": coverage.ratio,
        "target_ratio": coverage.target_ratio,
        "gate_passed": coverage.gate_passed,
        "gate_reason": coverage.gate_reason,
    }


def build_clause_map(
    *,
    flags_snapshot: Any,
    file_path: str,
    filename: str,
    llm: Any | None = None,
    prompts: Mapping[str, str] | ClauseMapPrompts | None = None,
    target_ratio: float = 1.0,
    legacy_chunks: Sequence[str] | None = None,
    source: str | None = None,
    artifact_id: str | None = None,
    run_id: str | None = None,
    batch_size: int = DEFAULT_CLASSIFY_BATCH_BLOCKS,
    retry_limit: int = DEFAULT_RETRY_LIMIT,
) -> ClauseMapResult:
    """一次文档级 Clause Map 构建（mode 为 ``off`` 时**零工作**）。

    - ``source`` 缺省 = 原始文件字节哈希（Q1：与黄金集 ``artifact_sha256`` 同源、零 DB 可复现）；
    - ``legacy_chunks`` 传入时按块文本**精确子串**定位 ``chunk_index``，找不到填 ``None``（Q2）；
    - ``prompts`` 是租户覆盖（E2.3 用 ``get_prompt`` 读出来传进来），本模块不读设置。
    """

    resolution = describe_mode_resolution(flags_snapshot)
    if resolution.mode == "off":
        return ClauseMapResult(
            mode="off",
            status="skipped",
            clause_map=None,
            findings=[],
            stats={
                "task": CLAUSE_MAP_TASK_ID,
                "mode": "off",
                "declared_mode": resolution.declared,
                "effective_mode": resolution.effective,
            },
            warnings=list(resolution.warnings),
        )

    resolved_prompts = prompts if isinstance(prompts, ClauseMapPrompts) else ClauseMapPrompts.resolve(prompts)

    try:
        with open(file_path, "rb") as handle:
            payload = handle.read()
        digest = source or hash_artifact_bytes(payload)
        material = extract_block_material(file_path, filename)
    except Exception as exc:  # noqa: BLE001 - 提取 / IO 是边界：绝不外抛（审查修订 R4）
        error_type = type(exc).__name__
        logger.warning("来源块提取失败（file=%s）：%s", filename, exc)
        failure_source = source or f"file:{filename}"
        return ClauseMapResult(
            mode=resolution.mode,
            status="failed",
            clause_map=None,
            findings=[
                build_extraction_failure_finding(
                    source=failure_source, file_name=filename, error_type=error_type
                )
            ],
            stats={
                "task": CLAUSE_MAP_TASK_ID,
                "mode": resolution.mode,
                "declared_mode": resolution.declared,
                "effective_mode": resolution.effective,
                "error_type": error_type,
                "run_failed": True,
                "gate_passed": False,
                "gate_reason": "run_failed",
            },
            warnings=list(resolution.warnings)
            + [f"提取来源块失败（{error_type}），本次运行标记为 failed，未产出 Clause Map"],
        )
    if legacy_chunks:
        chunk_texts = [str(text) for text in legacy_chunks]

        def chunk_index_of(text: str) -> tuple[int | None, int | None]:
            hits = [
                index
                for index, chunk in enumerate(chunk_texts, start=1)
                if text and text in str(chunk)
            ]
            if not hits:
                return (None, None)
            return (hits[0], hits[-1])

        blocks = build_source_blocks(material.materials, source=digest, chunk_index_of=chunk_index_of)
    else:
        blocks = build_source_blocks(material.materials, source=digest)
    blocks = detect_duplicate_blocks(blocks)

    source_context = _source_context(material)
    file_type = str(getattr(material, "file_type", "") or "")

    if llm is None:
        try:
            from ..llm_client import get_llm_client

            llm = get_llm_client()
        except Exception as exc:  # 客户端不可用 → 降级而不是炸掉（§4）
            classification = ClassificationOutcome(
                error_code="llm_unavailable", error_type=type(exc).__name__
            )
            mapping = ClauseMappingOutcome()
            return _degraded_result(
                resolution=resolution,
                material=material,
                blocks=blocks,
                source=digest,
                clauses=(),
                classification=classification,
                mapping=mapping,
                file_name=filename,
                file_type=file_type,
                target_ratio=target_ratio,
                warnings=list(resolution.warnings),
            )

    classification = classify_blocks(
        llm,
        blocks,
        prompts=resolved_prompts,
        source_context=source_context,
        file_name=filename,
        file_type=file_type,
        batch_size=batch_size,
        retry_limit=retry_limit,
    )
    if classification.error_code:
        return _degraded_result(
            resolution=resolution,
            material=material,
            blocks=blocks,
            source=digest,
            clauses=(),
            classification=classification,
            mapping=ClauseMappingOutcome(),
            file_name=filename,
            file_type=file_type,
            target_ratio=target_ratio,
            warnings=list(resolution.warnings),
        )

    mapping = map_clauses(
        llm,
        blocks,
        source=digest,
        prompts=resolved_prompts,
        source_context=source_context,
        file_name=filename,
        file_type=file_type,
        artifact_id=artifact_id,
        run_id=run_id,
        retry_limit=retry_limit,
    )
    referenced_keys, referenced_ids = _referenced_maps(mapping.clauses, digest)
    categories = {item.block: item.category for item in classification.classifications}
    # 审查修订 R1：先经 ``duplicate_of`` 把引用归约到**来源块**，再对来源块与它的**全部重复块**
    # 同时置 rule_candidate —— 否则按 duplicate_of 归约的下游（E2.3/E2.5）会把提升后的候选丢掉，
    # 也违反"重复块的去向必须与来源块一致"这条不变量。
    origins = duplicate_origins(blocks)
    promoted_origins: list[str] = []
    for block_id in referenced_ids:
        origin = origins.get(block_id, block_id)
        if categories.get(origin) in PROMOTABLE_CATEGORIES and origin not in promoted_origins:
            promoted_origins.append(origin)
    promoted_origin_set = set(promoted_origins)
    promoted = [block.id for block in blocks if origins.get(block.id, block.id) in promoted_origin_set]
    origin_duplicates = {
        origin: [
            block.id
            for block in blocks
            if block.duplicate_of and origins.get(block.id, block.id) == origin
        ]
        for origin in promoted_origins
    }
    assigned = assign_destinations(blocks, classification.classifications, referenced_keys, source=digest)
    if promoted:
        # 提升只改**分类**；去向按覆盖率的同一条规则判，且**整组（来源块 + 全部重复块）跟着
        # 来源块走**：来源块被条款引用 ⇒ rule_candidate；只有重复块被引用而来源块没人引用 ⇒
        # 整组 uncovered（与 golden 的 `key in referenced` 逐字一致，且出一条阻塞
        # source_block_unmatched Finding）。这样既守住"重复块的分类/去向必须与来源块一致"，
        # 又不会让"被提升但没人引用"的块留在 rule_candidate 里让门无解释地失败。
        promoted_destination = {
            origin: (
                "rule_candidate" if block_key(digest, origin) in referenced_keys else "uncovered"
            )
            for origin in promoted_origins
        }
        promoted_set = set(promoted)
        assigned = [
            block.model_copy(
                update={
                    "category": "rule_candidate",
                    "destination": promoted_destination[origins.get(block.id, block.id)],
                }
            )
            if block.id in promoted_set
            else block
            for block in assigned
        ]

    run_failed = bool(mapping.error_code)
    coverage = compute_source_coverage(
        assigned,
        source=digest,
        referenced_keys=referenced_keys,
        target_ratio=target_ratio,
        run_failed=run_failed,
    )
    findings = _build_findings(
        source=digest,
        material=material,
        blocks=assigned,
        classification=classification,
        mapping=mapping,
        clauses=mapping.clauses,
        promoted=promoted,
        origin_duplicates=origin_duplicates,
    )
    skipped_sheets = list((material.metadata or {}).get("skipped_sheets") or []) if isinstance(
        material.metadata, Mapping
    ) else []
    unknown_ids = [*classification.unknown_block_ids, *mapping.unknown_block_ids]
    warnings = (
        list(resolution.warnings)
        + list(mapping.warnings)
        + list(getattr(material, "warnings", ()) or ())
    )
    clause_map = ClauseMap(
        source=digest,
        file_name=filename,
        file_type=file_type,
        blocks=list(assigned),
        clauses=list(mapping.clauses),
        coverage=coverage,
        unknown_block_ids=list(dict.fromkeys(unknown_ids)),
        promoted_block_ids=promoted,
        warnings=warnings,
    )
    status = "degraded" if run_failed else "ok"
    return ClauseMapResult(
        mode=resolution.mode,
        status=status,
        clause_map=clause_map,
        findings=findings,
        stats=_stats(
            resolution=resolution,
            blocks=assigned,
            clauses=mapping.clauses,
            classification=classification,
            mapping=mapping,
            coverage=coverage,
            promoted=promoted,
            skipped_sheets=skipped_sheets,
            unknown_ids=unknown_ids,
        ),
        warnings=warnings,
    )


def _degraded_result(
    *,
    resolution: ModeResolution,
    material: Any,
    blocks: Sequence[SourceBlock],
    source: str,
    clauses: Sequence[Clause],
    classification: ClassificationOutcome,
    mapping: ClauseMappingOutcome,
    file_name: str,
    file_type: str,
    target_ratio: float,
    warnings: Sequence[str],
) -> ClauseMapResult:
    """LLM 不可用 / 输出不可用：块列表照旧，全部 ``uncovered``，门必然失败（§4）。"""

    assigned = assign_destinations(blocks, (), set(), source=source)
    coverage = compute_source_coverage(
        assigned, source=source, target_ratio=target_ratio, run_failed=True
    )
    findings = _build_findings(
        source=source,
        material=material,
        blocks=assigned,
        classification=classification,
        mapping=mapping,
        clauses=clauses,
        promoted=(),
    )
    skipped_sheets = list((material.metadata or {}).get("skipped_sheets") or []) if isinstance(
        material.metadata, Mapping
    ) else []
    unknown_ids = [*classification.unknown_block_ids, *mapping.unknown_block_ids]
    all_warnings = list(warnings) + list(getattr(material, "warnings", ()) or ())
    clause_map = ClauseMap(
        source=source,
        file_name=file_name,
        file_type=file_type,
        blocks=list(assigned),
        clauses=list(clauses),
        coverage=coverage,
        unknown_block_ids=list(dict.fromkeys(unknown_ids)),
        promoted_block_ids=[],
        warnings=all_warnings,
    )
    return ClauseMapResult(
        mode=resolution.mode,
        status="degraded",
        clause_map=clause_map,
        findings=findings,
        stats=_stats(
            resolution=resolution,
            blocks=assigned,
            clauses=clauses,
            classification=classification,
            mapping=mapping,
            coverage=coverage,
            promoted=(),
            skipped_sheets=skipped_sheets,
            unknown_ids=unknown_ids,
        ),
        warnings=all_warnings,
    )


__all__ = [
    "CLAUSE_MAP_MODES",
    "CLAUSE_MAP_TASK_ID",
    "CLASSIFY_SYSTEM_KEY",
    "CLASSIFY_USER_KEY",
    "DEFAULT_CLASSIFY_BATCH_BLOCKS",
    "LLM_CALL_PARAMS",
    "MAP_SYSTEM_KEY",
    "MAP_USER_KEY",
    "MODE_KEY",
    "PROMOTABLE_CATEGORIES",
    "PROMPT_KEYS",
    "ClassificationOutcome",
    "ClauseMapPrompts",
    "ClauseMappingOutcome",
    "ModeResolution",
    "build_clause_map",
    "classify_blocks",
    "PROMOTABLE_CATEGORIES",
    "describe_mode_resolution",
    "map_clauses",
    "resolve_clause_map_mode",
]
