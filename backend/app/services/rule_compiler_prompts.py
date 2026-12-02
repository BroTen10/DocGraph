# -*- coding: utf-8 -*-
"""Task E2.3 / C2（E2.5 加厚）：编译阶段的**提示词装配**（不读设置、不落库、不调模型）。

十二个模板键（租户可覆盖，默认值来自 :mod:`app.prompt_templates`）::

    rule_compiler.parser.{system,user}
    rule_compiler.splitter.{system,user}
    rule_compiler.critic.{system,user}
    rule_compiler.repair.{system,user}
    rule_compiler.dedup.{system,user}      # E2.5 语义去重（成对裁决）
    rule_compiler.ontology.{system,user}   # E2.6 本体歧义带裁决（四值闭集）

三条约束：

1. **只存哈希与计数**：:meth:`CompilerPrompts.snapshot` 只输出每个模板的 ``sha256`` 与
   ``chars``（进 stage 行 / run 快照），**绝不**输出提示词正文；
2. **失败信息只有一条通道**：:func:`build_repair_issues` 是唯一把校验失败信息送进提示词的
   入口，且 ``rule_id`` / ``field_path`` / ``message`` **逐字复制**（代码不改写校验器的措辞）；
3. **领域中立**：算子清单从 ``rule_ir.OPERATORS`` **注入**（数据驱动），
   本模块不写任何业务字面量、不写黄金集标识符。
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..prompt_templates import get_prompt_default
from ..rule_ir import OPERATORS
from ..rule_ir.canonicalize import canonical_json
from .rule_compiler_stages import (
    COMPILER_PROMPT_KEYS,
    CRITIC_DIMENSIONS,
    CRITIC_VERDICTS,
)
from .ontology_resolver import ONTOLOGY_VERDICTS

#: 十个模板键（顺序固定；真源在 ``rule_compiler_stages``）。
PARSER_SYSTEM_KEY, PARSER_USER_KEY, SPLITTER_SYSTEM_KEY, SPLITTER_USER_KEY = (
    COMPILER_PROMPT_KEYS[0],
    COMPILER_PROMPT_KEYS[1],
    COMPILER_PROMPT_KEYS[2],
    COMPILER_PROMPT_KEYS[3],
)
CRITIC_SYSTEM_KEY, CRITIC_USER_KEY, REPAIR_SYSTEM_KEY, REPAIR_USER_KEY = (
    COMPILER_PROMPT_KEYS[4],
    COMPILER_PROMPT_KEYS[5],
    COMPILER_PROMPT_KEYS[6],
    COMPILER_PROMPT_KEYS[7],
)
DEDUP_SYSTEM_KEY, DEDUP_USER_KEY = COMPILER_PROMPT_KEYS[8], COMPILER_PROMPT_KEYS[9]
ONTOLOGY_SYSTEM_KEY, ONTOLOGY_USER_KEY = COMPILER_PROMPT_KEYS[10], COMPILER_PROMPT_KEYS[11]

#: 注入提示词的算子清单（数据驱动：新增算子只改 ``rule_ir``）。
OPERATOR_HINTS: str = ", ".join(OPERATORS)

#: 注入提示词的 critic 维度 / 判定（数据驱动）。
DIMENSION_HINTS: str = ", ".join(CRITIC_DIMENSIONS)
VERDICT_HINTS: str = ", ".join(CRITIC_VERDICTS)

#: 注入提示词的本体裁决闭集（数据驱动：新增取值只改 ``ontology_resolver``）。
ONTOLOGY_VERDICT_HINTS: str = ", ".join(ONTOLOGY_VERDICTS)

#: 单条候选渲染进提示词时的 AST 截断长度（防超长提示词；只影响展示，不影响落库）。
MAX_RENDER_CHARS = 4000


class _SafeFormat(dict):
    """缺占位符渲染为空串（租户模板可能少写/多写占位符，但**不得因此中断编译**）。"""

    def __missing__(self, key: str) -> str:
        return ""


def render_template(template: str, values: Mapping[str, Any]) -> str:
    """渲染模板；模板非法时退化为原样返回（绝不抛）。"""

    try:
        return template.format_map(_SafeFormat(values))
    except (IndexError, ValueError, TypeError):  # pragma: no cover - 防御异常模板
        return template


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CompilerPrompts:
    """十个提示词（默认值来自 :mod:`app.prompt_templates`；租户覆盖由调用方注入）。"""

    parser_system: str = get_prompt_default(PARSER_SYSTEM_KEY)
    parser_user: str = get_prompt_default(PARSER_USER_KEY)
    splitter_system: str = get_prompt_default(SPLITTER_SYSTEM_KEY)
    splitter_user: str = get_prompt_default(SPLITTER_USER_KEY)
    critic_system: str = get_prompt_default(CRITIC_SYSTEM_KEY)
    critic_user: str = get_prompt_default(CRITIC_USER_KEY)
    repair_system: str = get_prompt_default(REPAIR_SYSTEM_KEY)
    repair_user: str = get_prompt_default(REPAIR_USER_KEY)
    dedup_system: str = get_prompt_default(DEDUP_SYSTEM_KEY)
    dedup_user: str = get_prompt_default(DEDUP_USER_KEY)
    ontology_system: str = get_prompt_default(ONTOLOGY_SYSTEM_KEY)
    ontology_user: str = get_prompt_default(ONTOLOGY_USER_KEY)

    @classmethod
    def resolve(cls, overrides: Mapping[str, str] | None = None) -> "CompilerPrompts":
        """用租户覆盖值合并默认模板（空值 / 缺失 / 非法键一律回落默认）。"""

        values = {key: get_prompt_default(key) for key in COMPILER_PROMPT_KEYS}
        for key, value in (overrides or {}).items():
            if key in values and isinstance(value, str) and value.strip():
                values[key] = value
        return cls(
            parser_system=values[PARSER_SYSTEM_KEY],
            parser_user=values[PARSER_USER_KEY],
            splitter_system=values[SPLITTER_SYSTEM_KEY],
            splitter_user=values[SPLITTER_USER_KEY],
            critic_system=values[CRITIC_SYSTEM_KEY],
            critic_user=values[CRITIC_USER_KEY],
            repair_system=values[REPAIR_SYSTEM_KEY],
            repair_user=values[REPAIR_USER_KEY],
            dedup_system=values[DEDUP_SYSTEM_KEY],
            dedup_user=values[DEDUP_USER_KEY],
            ontology_system=values[ONTOLOGY_SYSTEM_KEY],
            ontology_user=values[ONTOLOGY_USER_KEY],
        )

    def body(self, key: str) -> str:
        return {
            PARSER_SYSTEM_KEY: self.parser_system,
            PARSER_USER_KEY: self.parser_user,
            SPLITTER_SYSTEM_KEY: self.splitter_system,
            SPLITTER_USER_KEY: self.splitter_user,
            CRITIC_SYSTEM_KEY: self.critic_system,
            CRITIC_USER_KEY: self.critic_user,
            REPAIR_SYSTEM_KEY: self.repair_system,
            REPAIR_USER_KEY: self.repair_user,
            DEDUP_SYSTEM_KEY: self.dedup_system,
            DEDUP_USER_KEY: self.dedup_user,
            ONTOLOGY_SYSTEM_KEY: self.ontology_system,
            ONTOLOGY_USER_KEY: self.ontology_user,
        }[key]

    def snapshot(self) -> dict[str, Any]:
        """只含 ``sha256`` 与 ``chars`` 的快照（**绝不**含提示词正文）。"""

        return {
            "templates": {
                key: {"sha256": _sha256_text(self.body(key)), "chars": len(self.body(key))}
                for key in COMPILER_PROMPT_KEYS
            }
        }


# ============================================================================
# 渲染（纯字符串装配；只读入参，不改写任何业务措辞）
# ============================================================================


def _text_of(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _clamp(text: str, *, limit: int = MAX_RENDER_CHARS) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[:limit] + "\n…（已截断）"


def _blocks_of(clause: Any) -> str:
    ids = list(getattr(clause, "block_ids", None) or ())
    for ref in getattr(clause, "source_refs", None) or ():
        block = getattr(ref, "block", None)
        if block and block not in ids:
            ids.append(str(block))
    return ",".join(str(item) for item in ids)


def render_clause_block(
    clauses: Sequence[Any], *, limit: int | None = MAX_RENDER_CHARS
) -> str:
    """条款清单：``[clause_id] blocks=b1,b2`` + 原文（按输入顺序，**全量**）。"""

    lines: list[str] = []
    for clause in clauses or ():
        clause_id = str(getattr(clause, "clause_id", "") or "")
        lines.append(f"[{clause_id}] blocks={_blocks_of(clause) or '-'}")
        lines.append(_text_of(getattr(clause, "text", "")) or "（无原文，仅有块引用）")
        lines.append("")
    rendered = "\n".join(lines).strip()
    return rendered if limit is None else _clamp(rendered, limit=limit)


def render_candidate_block(
    candidates: Sequence[Any], *, limit: int | None = MAX_RENDER_CHARS
) -> str:
    """候选清单：``[no]`` + 规范化 AST JSON（+ 可选原文），供 critic / repair 使用。

    ``candidates`` 接受 ``(candidate_no, ast, text?)`` 三元组或
    :class:`~app.services.rule_compiler_stages.CandidateRef` 一类对象。
    """

    lines: list[str] = []
    for item in candidates or ():
        no: Any = None
        ast: Any = {}
        text = ""
        if isinstance(item, (tuple, list)):
            if len(item) >= 1:
                no = item[0]
            if len(item) >= 2:
                ast = item[1]
            if len(item) >= 3:
                text = _text_of(item[2])
        elif isinstance(item, Mapping):
            no = item.get("candidate_no")
            ast = item.get("canonical_ast") or item.get("ast") or {}
            text = _text_of(item.get("text"))
        lines.append(f"[{no}] {_clamp(canonical_json(ast) if isinstance(ast, Mapping) else ast)}")
        if text:
            lines.append(f"原文：{_clamp(text, limit=1200)}")
        lines.append("")
    rendered = "\n".join(lines).strip()
    return rendered if limit is None else _clamp(rendered, limit=limit)


def _field(item: Any, key: str) -> str:
    if isinstance(item, Mapping):
        value = item.get(key)
    else:
        value = getattr(item, key, None)
    return "" if value is None else str(value)


def build_repair_issues(*, issues: Iterable[Any], verdicts: Iterable[Any]) -> str:
    """把失败信息送进提示词的**唯一**通道（``rule_id/field_path/message`` 逐字复制）。

    - ``issues``：校验结论（``ValidationIssue`` 或带 ``candidate_no/rule_id/field_path/message``
      的映射）；``candidate_no`` 缺失时归到批次段。
    - ``verdicts``：critic 判定（``CriticVerdictSpec`` 或带
      ``candidate_no/verdict/dimensions/rationale`` 的映射）。

    输出按候选分组，逐条列出 ``rule_id`` / ``field_path`` / ``message`` 原文——
    代码只做排版（前缀、缩进、分组），**不改写任何校验器措辞**。
    """

    grouped: dict[str, list[str]] = {}
    order: list[str] = []

    def _bucket(candidate_no: Any) -> list[str]:
        key = str(candidate_no) if candidate_no not in (None, "") else "batch"
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        return grouped[key]

    for issue in issues or ():
        candidate_no = _field(issue, "candidate_no") or None
        rule_id = _field(issue, "rule_id")
        field_path = _field(issue, "field_path")
        message = _field(issue, "message")
        _bucket(candidate_no).append(
            f"- rule_id={rule_id} field_path={field_path} message={message}"
        )

    for verdict in verdicts or ():
        candidate_no = _field(verdict, "candidate_no") or None
        if isinstance(verdict, Mapping):
            dimensions = verdict.get("dimensions") or {}
            overall = verdict.get("verdict")
            rationale = verdict.get("rationale")
        else:
            dimensions = getattr(verdict, "dimensions", None) or {}
            overall = getattr(verdict, "verdict", None)
            rationale = getattr(verdict, "rationale", None)
        failing = [
            f"{dimension}={value}"
            for dimension, value in dict(dimensions).items()
            if str(value).strip().lower() != "pass"
        ]
        if str(overall or "").strip().lower() != "fail" and not failing:
            continue
        detail = ", ".join(failing) if failing else f"verdict={overall}"
        line = f"- critic: {detail}"
        if rationale:
            line += f" rationale={rationale}"
        _bucket(candidate_no).append(line)

    if not order:
        return "（本轮没有可用的失败信息）"
    lines: list[str] = []
    for key in order:
        lines.append(f"候选 {key}：" if key != "batch" else "批次级：")
        lines.extend(grouped[key])
        lines.append("")
    return _clamp("\n".join(lines).strip())


# ============================================================================
# 四个 user 渲染入口（占位符与 prompt_templates 的模板一一对应）
# ============================================================================


def render_parser_user(
    prompts: CompilerPrompts,
    *,
    file_name: str,
    file_type: str,
    clauses_text: str,
    document_context: str = "",
    batch_index: int = 1,
    batch_total: int = 1,
) -> str:
    return render_template(
        prompts.parser_user,
        {
            "file_name": file_name,
            "file_type": file_type,
            "clauses": clauses_text,
            "document_context": document_context,
            "batch_index": batch_index,
            "batch_total": batch_total,
            "operators": OPERATOR_HINTS,
        },
    )


def render_splitter_user(
    prompts: CompilerPrompts,
    *,
    file_name: str,
    file_type: str,
    candidates_text: str,
    clauses_text: str = "",
    document_context: str = "",
) -> str:
    return render_template(
        prompts.splitter_user,
        {
            "file_name": file_name,
            "file_type": file_type,
            "candidates": candidates_text,
            "clauses": clauses_text,
            "document_context": document_context,
            "operators": OPERATOR_HINTS,
        },
    )


def render_critic_user(
    prompts: CompilerPrompts,
    *,
    file_name: str,
    candidates_text: str,
    dimensions: str | None = None,
) -> str:
    return render_template(
        prompts.critic_user,
        {
            "file_name": file_name,
            "candidates": candidates_text,
            "dimensions": dimensions if dimensions is not None else DIMENSION_HINTS,
            "verdicts": VERDICT_HINTS,
        },
    )


def render_dedup_user(
    prompts: CompilerPrompts,
    *,
    pairs_text: str,
    pair_count: int,
) -> str:
    """⑥ 语义去重的用户提示词（``{pairs}`` 由 :func:`rule_dedup_v2.render_pairs` 有界渲染）。"""

    return render_template(
        prompts.dedup_user,
        {"pairs": pairs_text, "pair_count": int(pair_count)},
    )


def render_repair_user(
    prompts: CompilerPrompts,
    *,
    attempt: int,
    max_rounds: int,
    targets_text: str,
    issues_text: str,
) -> str:
    return render_template(
        prompts.repair_user,
        {
            "attempt": attempt,
            "max_rounds": max_rounds,
            "targets": targets_text,
            "issues": issues_text,
            "operators": OPERATOR_HINTS,
        },
    )


def render_ontology_refs(entries: Sequence[Any]) -> str:
    """歧义带逐 ref 渲染（只放结构化事实，不放提示词正文/思维链）。

    ``entries`` 形如 ``(ref_id, ObservedRef, RecallOutcome)``——候选清单来自召回结果，
    本函数只做排版，**不写任何业务字面量**。
    """

    lines: list[str] = []
    for item in entries or ():
        ref_id = str(getattr(item[0], "strip", lambda: item[0])() or "") if len(item) >= 1 else ""
        observed = item[1] if len(item) >= 2 else None
        outcome = item[2] if len(item) >= 3 else None
        lines.append(f"[{ref_id}]")
        lines.append(
            "kind={kind} owner={owner} observed={observed} normalized={normalized}".format(
                kind=_field(observed, "kind"),
                owner=_field(observed, "owner_name"),
                observed=_field(observed, "observed_name"),
                normalized=_field(observed, "normalized"),
            )
        )
        if _field(observed, "description"):
            lines.append(f"description={_clamp(_field(observed, 'description'), limit=600)}")
        if _field(observed, "context"):
            lines.append(f"context={_clamp(_field(observed, 'context'), limit=300)}")
        hits = list(getattr(outcome, "hits", ()) or ())
        lines.append("candidates:")
        for hit in hits:
            lines.append(
                "  - canonical={canonical} score={score} basis={basis} alias_hit={alias}".format(
                    canonical=getattr(hit, "canonical", ""),
                    score=round(float(getattr(hit, "score", 0.0)), 4),
                    basis=getattr(hit, "basis", ""),
                    alias=bool(getattr(hit, "alias_hit", False)),
                )
            )
        if not hits:
            lines.append("  - (none)")
        lines.append("")
    return _clamp("\n".join(lines).strip())


def render_ontology_user(
    prompts: CompilerPrompts,
    *,
    refs_text: str,
    ref_count: int,
) -> str:
    """本体歧义带的用户提示词（``{refs}`` 由 :func:`render_ontology_refs` 有界渲染）。"""

    return render_template(
        prompts.ontology_user,
        {
            "refs": refs_text,
            "ref_count": int(ref_count),
            "verdicts": ONTOLOGY_VERDICT_HINTS,
        },
    )


__all__ = [
    "PARSER_SYSTEM_KEY",
    "PARSER_USER_KEY",
    "SPLITTER_SYSTEM_KEY",
    "SPLITTER_USER_KEY",
    "CRITIC_SYSTEM_KEY",
    "CRITIC_USER_KEY",
    "REPAIR_SYSTEM_KEY",
    "REPAIR_USER_KEY",
    "DEDUP_SYSTEM_KEY",
    "DEDUP_USER_KEY",
    "ONTOLOGY_SYSTEM_KEY",
    "ONTOLOGY_USER_KEY",
    "ONTOLOGY_VERDICT_HINTS",
    "OPERATOR_HINTS",
    "DIMENSION_HINTS",
    "VERDICT_HINTS",
    "MAX_RENDER_CHARS",
    "CompilerPrompts",
    "render_template",
    "render_clause_block",
    "render_candidate_block",
    "build_repair_issues",
    "render_parser_user",
    "render_splitter_user",
    "render_critic_user",
    "render_repair_user",
    "render_dedup_user",
    "render_ontology_refs",
    "render_ontology_user",
]
