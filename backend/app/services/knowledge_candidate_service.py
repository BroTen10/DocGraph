# -*- coding: utf-8 -*-
"""Task E7.2 / C2：阶段二——LLM 判同类/不同类并生成**知识候选**（泛化）。

**一句话**：阶段一（:mod:`app.services.correction_clusterer`）给出确定性的候选簇，
本模块把"跨指纹组的划分"交给 LLM：判同类/不同类、生成 applicability / 例外 / 反例 /
建议知识类型（**6 类闭集**），并把结论写成 ``correction_knowledge``（``status='candidate'``）
与归属行 ``correction_knowledge_events``。

**四不变量（由测试机械钉住）**：

1. **人工原决策逐字不变**：本模块**只读** ``correction_events``（唯一写者仍是
   ``services.correction_ledger``；ORM 守卫禁止 UPDATE），失败路径**零写入**
   ⇒ 事件仍"未被归属" ⇒ **下一轮自然重试**（幂等，无需状态列、无需补偿任务）；
2. **组覆盖强制**：每个指纹组**恰好**放进一个类 —— 漏 / 多 / 重复 / 未知各有原因码，
   命中即**整簇拒收**（零知识行、零归属行）；
3. **不许生成代码**（Q4 三条可执行判据）：① 响应模型 ``extra="forbid"`` 且
   **结构上无处安放代码**（没有 ``code/script/branch/expression/handler`` 一类字段，
   多一个键 ⇒ 整簇 ``llm_output_invalid``）；② ``statement``/``object``/``exceptions[].summary``
   **单行约束**（拒收 ``\\n`` / ``\\r``）；③ **AST 节点种类**检测代码形状
   （``Assign/FunctionDef/Import/If/For/While/Try/With/Lambda/Raise/Assert/…`` 任一即拒，
   reason ``knowledge_candidate_code_rejected``）——**绝不用关键词表**，且
   **只判 LLM 新写的散文，绝不判 ``before``/``after``**（人工值与 ``pass`` 必须逐字保留；
   ``Pass``/``Name``/``Constant`` 不在命中集合 ⇒ ``pass`` 放行）。
4. **失败零写入 + 分簇回滚**：每簇的写库包在 ``begin_nested()`` SAVEPOINT 里
   ⇒ 失败**只回滚该簇**（其它簇照常提交），事件逐字不变。

**红线 1 隔离**：``knowledge_kind`` 是**纯标签**——本模块**绝不**有
``scope/field/doc_type → kind`` 或 ``kind → 动作`` 的确定性映射，也**绝不**调用
``apply_alias_mutation`` / ``field_binding_service`` 的任何写函数 / ``rule_lifecycle_service``
的任何发布入口（AST 守卫 + 植入探针反证见测试）。6 类知识字面量的**单一真源**在
:mod:`app.models.correction_knowledge`（``KNOWLEDGE_KINDS``）。

**零新开关 / 零新提示词键并入**：只读 ``learning.knowledge_promotion_v2_mode``
（``MODE_KEYS`` 恒 10）；两个新提示词键 ``learning.knowledge_cluster.{system,user}``
进 ``PROMPT_TEMPLATES`` / ``PROMPT_META``，**不并入** ``COMPILER_PROMPT_KEYS``（恒 12）。

**已知边界（如实登记，登记给 E7.3）**：

- **并发**：两个聚类进程同时跑同一桶时，可能都在归并②里查不到既有行而**各建一行候选**
  （``knowledge_fingerprint`` **有意无唯一约束**——唯一约束会把粗粒度合并换个字段复活，
  且 PG 唯一冲突会毒化调用方事务）。两行同源候选由 **E7.3 的评测门**裁决；
  归属行仍有 ``UNIQUE(tenant_id, event_id)`` 兜底（同一事件不会归两簇）。
- **退役行不再被吸收**（本文件 :data:`MERGE_BLOCKING_STATUSES`）：人工否决后同指纹复发
  **新建候选行**（旧行保持 ``retired``），因此"同一类修正出现第二次"的闭环不会断。
- **提示词渲染截断**只影响展示：每次截断计入 ``values_truncated``（run summary + 指标），
  落库资产始终是**原值**。
"""

from __future__ import annotations

import ast
import hashlib
import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import (
    CORRECTION_APPLICABILITY_VALUES,
    KNOWLEDGE_KINDS,
    CorrectionEvent,
    CorrectionKnowledge,
    CorrectionKnowledgeEvent,
    can_transition_knowledge,
)
from ..prompt_templates import get_prompt_default
from ..rule_ir import canonical_json
from . import correction_clusterer as clusterer
from . import refactor_metrics
from .correction_clusterer import (
    DEFAULT_MAX_CLUSTERS_PER_RUN,
    MAX_CLUSTER_MEMBERS,
    MODE_OFF,
    CandidateCluster,
    ClusterMember,
    ClusterPlan,
)
from .rule_compiler_stages import LLM_ERROR_CODES

logger = logging.getLogger(__name__)

# ============================================================================
# 常量（提示词 / LLM 参数 / 版本 / 原因码）
# ============================================================================

#: 两个提示词键（租户可覆盖，默认值在 ``app.prompt_templates``；与 E2.3/E5.1 同通道）。
KNOWLEDGE_CLUSTER_PROMPT_KEYS: Final[tuple[str, str]] = (
    "learning.knowledge_cluster.system",
    "learning.knowledge_cluster.user",
)
CLUSTER_SYSTEM_KEY: Final[str] = KNOWLEDGE_CLUSTER_PROMPT_KEYS[0]
CLUSTER_USER_KEY: Final[str] = KNOWLEDGE_CLUSTER_PROMPT_KEYS[1]

#: LLM 调用参数（与 E2.3/E5.1 同口径：确定性、关思维链）。
CLUSTER_LLM_CALL_PARAMS: Final[dict[str, Any]] = {
    "temperature": 0.0,
    "max_tokens": 4096,
    "disable_thinking": True,
}

#: 重试次数（"带错误码重试 1 次"，与 E2.3/E5.1 一致）。
CLUSTER_RETRY_LIMIT: Final[int] = 1

#: LLM 失败原因码（**与 E2.3 同源**：直接取 ``rule_compiler_stages.LLM_ERROR_CODES``，
#: 不复制第二份字面量元组 ⇒ 不可能漂移）。
CLUSTER_LLM_ERROR_CODES: Final[tuple[str, ...]] = LLM_ERROR_CODES

#: 截断类 JSON 错误的特征（``llm_client`` 只给 ``invalid_response``）。
_TRUNCATION_HINTS: Final[tuple[str, ...]] = (
    "unterminated",
    "expecting ',' delimiter",
    "expecting value",
    "unexpected end",
    "truncated",
)

#: 知识指纹版本钉（公式漂移 ⇒ 必须发新版本）。
KNOWLEDGE_FINGERPRINT_VERSION: Final[str] = "kf1"

#: 判同证据版本钉（进 ``correction_knowledge_events.match_evidence``）。
MATCH_EVIDENCE_VERSION: Final[str] = "me1"

#: 例外/反例的两种元素（共用 ``exceptions`` 数组列，用 ``kind`` 区分）。
EXCEPTION_KINDS: Final[tuple[str, ...]] = ("exception", "counterexample")

#: **不可吸收新事件的既有知识状态**（归并②与显式 target 两条路径**同一判据**）：
#: ``retired`` = 人工否决（Q5），``ineffective`` = E7.3 评测判无效。
#: 处于这两种状态的行**绝不再 +1 归属**——否则人的新决定被静默吞进一条"已经不要了"的行，
#: 且永远不再产生候选（"同一类修正出现第二次"的闭环断掉）。跳过 ⇒ 自然新建候选行。
#: 其余状态（candidate/validated/active/monitored/effective）**继续吸收**：复发本身就是
#: "这条知识还在被需要"的信号，E7.3 的监测口径依赖它。
MERGE_BLOCKING_STATUSES: Final[tuple[str, ...]] = ("retired", "ineffective")

#: 渲染预算（**只影响展示**：成员一律逐条出现，装不下就整簇拒收而不是悄悄截断）。
MAX_RENDER_CHARS: Final[int] = 48_000
MAX_CONTEXT_CHARS: Final[int] = 300
MAX_RATIONALE_CHARS: Final[int] = 300
MAX_VALUE_CHARS: Final[int] = 600
MAX_EVIDENCE_REFS: Final[int] = 32

#: 失败原因码（全部进 run summary；可观测、不静默）。
REASON_LLM_UNAVAILABLE: Final[str] = "llm_unavailable"
REASON_LLM_OUTPUT_INVALID: Final[str] = "llm_output_invalid"
REASON_LLM_OUTPUT_TRUNCATED: Final[str] = "llm_output_truncated"
REASON_LLM_OUTPUT_EMPTY: Final[str] = "llm_output_empty"
REASON_CODE_REJECTED: Final[str] = "knowledge_candidate_code_rejected"
REASON_GROUP_UNCOVERED: Final[str] = "cluster_group_uncovered"
REASON_GROUP_DUPLICATED: Final[str] = "cluster_group_duplicated"
REASON_GROUP_UNKNOWN: Final[str] = "cluster_group_unknown"
REASON_EVENT_UNKNOWN: Final[str] = "cluster_event_unknown"
REASON_TARGET_UNKNOWN: Final[str] = "cluster_target_unknown"
REASON_TARGET_RETIRED: Final[str] = "cluster_target_retired"
REASON_WRITE_FAILED: Final[str] = "cluster_write_failed"
REASON_PROMPT_TOO_LARGE: Final[str] = "cluster_prompt_too_large"
REASON_MODE_OFF: Final[str] = "mode_off"
REASON_NO_EVENTS: Final[str] = "no_unclustered_events"

CLUSTER_REASON_CODES: Final[tuple[str, ...]] = (
    *CLUSTER_LLM_ERROR_CODES,
    REASON_CODE_REJECTED,
    REASON_GROUP_UNCOVERED,
    REASON_GROUP_DUPLICATED,
    REASON_GROUP_UNKNOWN,
    REASON_EVENT_UNKNOWN,
    REASON_TARGET_UNKNOWN,
    REASON_TARGET_RETIRED,
    REASON_WRITE_FAILED,
    REASON_PROMPT_TOO_LARGE,
    REASON_MODE_OFF,
    REASON_NO_EVENTS,
)

#: **命中即拒的 AST 节点种类**（绝不用关键词表：红线 1，也绝不误伤中文散文）。
#:
#: 刻意**不含** ``AnnAssign``：它在 :func:`detect_code_shape` 里是**条件命中**
#: （``value`` 非空 = 真赋值 ⇒ 拒；``值`` 为空 = 单行散文形状 ``字段: 值`` ⇒ 放行）。
#: 刻意**不含** ``Pass``/``Name``/``Constant``/``Expr`` ⇒ ``pass`` / ``不通过`` 放行（Q4 双向反证）。
CODE_SHAPE_NODE_TYPES: Final[frozenset[str]] = frozenset(
    {
        "Assign",
        "AugAssign",
        "FunctionDef",
        "AsyncFunctionDef",
        "Lambda",
        "ClassDef",
        "Import",
        "ImportFrom",
        "If",
        "For",
        "AsyncFor",
        "While",
        "Try",
        "TryStar",
        "With",
        "AsyncWith",
        "Raise",
        "Assert",
        "Return",
        "Delete",
        "Global",
        "Nonlocal",
        "Match",
        "ExceptHandler",
        "ListComp",
        "SetComp",
        "DictComp",
        "GeneratorExp",
        "Await",
        "Yield",
        "YieldFrom",
    }
)


# ============================================================================
# 纯函数：代码形状检测与单行约束（**只判 LLM 新写的散文**）
# ============================================================================


def detect_code_shape(text: Any) -> str | None:
    """返回首个命中的 **AST 节点种类名**；不是代码（或解析不了）⇒ ``None``。

    判据是**语法结构**而不是词表：``x = 1``（``Assign``）、``import os``（``Import``）、
    ``if x: y``（``If``）、``def f(): pass``（``FunctionDef``）命中；
    中文散文、``pass``、``不通过`` **不命中**（解析失败或节点种类不在集合里）。

    ``AnnAssign`` 是**条件命中**（审查发现的残洞）：``x: int = 1`` 是**真赋值**（``value`` 非空）
    ⇒ 拒；而 ``字段: 值`` 只是"注解形状"的散文（``value is None``）⇒ 放行。
    一刀切地把 ``AnnAssign`` 整个放进命中集合会误伤后者。
    """

    value = str(text or "").strip()
    if not value:
        return None
    try:
        tree = ast.parse(value, mode="exec")
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign):
            if node.value is not None:
                return type(node).__name__
            continue
        name = type(node).__name__
        if name in CODE_SHAPE_NODE_TYPES:
            return name
    return None


def single_line_violation(text: Any) -> bool:
    """单行约束：出现 ``\\n`` / ``\\r`` 即违规（结构上排除多行代码块）。"""

    value = str(text if text is not None else "")
    return "\n" in value or "\r" in value


def _clean_line(value: Any) -> str:
    """归一成单行文本（折叠空白；空值 ⇒ 空串）。"""

    return " ".join(str(value if value is not None else "").split())


def _clamp(value: Any, limit: int) -> str:
    text = str(value if value is not None else "")
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


# ============================================================================
# LLM 出参契约（``extra="forbid"``：**结构上没有安放代码的地方**）
# ============================================================================


class KnowledgeExceptionSpec(BaseModel):
    """例外或反例（``extra="forbid"``；``summary`` 单行）。"""

    model_config = ConfigDict(extra="forbid")

    kind: str
    summary: str


class KnowledgeClassSpec(BaseModel):
    """一个知识类：恰好覆盖若干个指纹组（``group_ids``），并给出泛化结论。"""

    model_config = ConfigDict(extra="forbid")

    group_ids: list[str] = Field(default_factory=list)
    knowledge_kind: str
    applicability: str | None = None
    statement: str
    object: str | None = None
    exceptions: list[KnowledgeExceptionSpec] = Field(default_factory=list)
    #: 该结论所依据的事件（**必须在本簇成员内**；越簇 ⇒ 整簇拒收）
    evidence_event_ids: list[str] = Field(default_factory=list)
    #: 归并到的既有知识行（**必须在渲染出的既有知识里**；未知 ⇒ 整簇拒收）
    target_knowledge_id: str | None = None


class ClusterClassificationResponse(BaseModel):
    """``learning.knowledge_cluster`` 的唯一合法响应形状。"""

    model_config = ConfigDict(extra="forbid")

    classes: list[KnowledgeClassSpec] = Field(default_factory=list)


# ============================================================================
# 校验（组覆盖 / 闭集 / 单行 / 代码形状 / 越簇引用）
# ============================================================================


def validate_classification(
    cluster: CandidateCluster,
    response: ClusterClassificationResponse,
) -> tuple[str, ...]:
    """逐条机械校验；返回**去重保序**的原因码元组（空元组 = 通过）。

    拒收是"整簇"的：任何一条不合法都**不写任何行**（Q6 零写入 = 下轮自然重试）。
    """

    reasons: list[str] = []
    known_groups = set(cluster.group_ids)
    known_events = {member.event_id for member in cluster.members}
    known_targets = {item.knowledge_id: item for item in cluster.existing}

    if not response.classes:
        reasons.append(REASON_GROUP_UNCOVERED)

    covered: dict[str, int] = {}
    for spec in response.classes:
        # ---- 闭集与形状 ----
        if spec.knowledge_kind not in KNOWLEDGE_KINDS:
            reasons.append(REASON_LLM_OUTPUT_INVALID)
        if (
            spec.applicability is not None
            and spec.applicability not in CORRECTION_APPLICABILITY_VALUES
        ):
            reasons.append(REASON_LLM_OUTPUT_INVALID)
        if not _clean_line(spec.statement) or single_line_violation(spec.statement):
            reasons.append(REASON_LLM_OUTPUT_INVALID)
        if spec.object is not None and single_line_violation(spec.object):
            reasons.append(REASON_LLM_OUTPUT_INVALID)
        for item in spec.exceptions:
            if item.kind not in EXCEPTION_KINDS:
                reasons.append(REASON_LLM_OUTPUT_INVALID)
            if not _clean_line(item.summary) or single_line_violation(item.summary):
                reasons.append(REASON_LLM_OUTPUT_INVALID)

        # ---- 组覆盖（恰好一次） ----
        if not spec.group_ids:
            reasons.append(REASON_LLM_OUTPUT_INVALID)
        local_seen: set[str] = set()
        for group_id in spec.group_ids:
            if group_id not in known_groups:
                reasons.append(REASON_GROUP_UNKNOWN)
                continue
            if group_id in local_seen or group_id in covered:
                reasons.append(REASON_GROUP_DUPLICATED)
            local_seen.add(group_id)
            covered[group_id] = covered.get(group_id, 0) + 1

        # ---- 越簇引用 ----
        for event_id in spec.evidence_event_ids:
            if event_id not in known_events:
                reasons.append(REASON_EVENT_UNKNOWN)
        if spec.target_knowledge_id is not None:
            target = known_targets.get(spec.target_knowledge_id)
            if target is None:
                reasons.append(REASON_TARGET_UNKNOWN)
            elif target.status in MERGE_BLOCKING_STATUSES:
                # 与归并②**同一判据**：已退役 / 已判无效的行不能作为归并目标
                # （否则"显式 target 拒、隐式归并收"就是同一函数里的两种相反行为）。
                reasons.append(REASON_TARGET_RETIRED)

        # ---- 不许生成代码（**只判 LLM 新写的散文**） ----
        prose: list[Any] = [spec.statement, spec.object]
        prose.extend(item.summary for item in spec.exceptions)
        if any(detect_code_shape(text) is not None for text in prose):
            reasons.append(REASON_CODE_REJECTED)

    for group_id in known_groups:
        if group_id not in covered:
            reasons.append(REASON_GROUP_UNCOVERED)

    return tuple(dict.fromkeys(reasons))


# ============================================================================
# 提示词（装配 / 渲染 / 快照；正文只在默认模板里，快照只有哈希与长度）
# ============================================================================


def render_template(template: str, values: Mapping[str, Any]) -> str:
    """把**已知占位符**逐个替换为取值；模板里的其它花括号（JSON 契约）**原样保留**。

    刻意**不用** ``str.format_map``：本模块的系统提示词里既有 ``{占位符}`` 又有 JSON 契约示例，
    ``format_map`` 遇到含 JSON 花括号的模板会**抛错并整体回退成原文**（"缺键替换为空串"
    只在 ``{"a"}`` 这类无冒号形状发生）⇒ 那样"闭集注入"与"输出契约"**不可能同时成立**。
    只替换已知键 ⇒ 未知键与花括号都不受影响。

    **因果订正（独立审查指出，已实测验真）**：E2.3 编译器里 ``{operators}``/``{dimensions}``/
    ``{verdicts}`` 未被替换**不是**本函数这条路径造成的——那 6 个 ``*_system`` 模板
    **根本不过任何渲染器**（``rule_compiler`` 直接把 ``capture.prompts.*_system`` 交给
    ``_messages``），而 ``render_template`` 只服务 6 个 user 模板（实测无残留占位符、
    也不含 JSON 花括号）。该现象登记为独立任务，本任务只保证自己这条路径两者兼得。
    """

    out = str(template)
    for key, value in values.items():
        token = "{" + str(key) + "}"
        if token in out:
            out = out.replace(token, "" if value is None else str(value))
    return out


def _clamped(value: Any, limit: int, stats: dict[str, int] | None) -> str:
    """截断到 ``limit``；**每次截断都计数**（``stats["values_truncated"] += 1``）。

    计划批准的方法论是"任何截断必须结构化记账"：落库资产保留**原值**（事件不可变、
    知识行写原文），只有**提示词渲染**会截断 ⇒ 截断必须出现在 run summary 里可见。
    """

    text = str(value if value is not None else "")
    if stats is not None and len(text) > limit:
        stats["values_truncated"] = stats.get("values_truncated", 0) + 1
    return _clamp(text, limit)


def _member_payload(
    member: ClusterMember, stats: dict[str, int] | None = None
) -> dict[str, Any]:
    return {
        "event_id": member.event_id,
        "scope": member.scope,
        "field": member.field,
        "doc_type": member.doc_type,
        "check_category": member.check_category,
        "applicability": member.applicability,
        "before": _clamped(member.before, MAX_VALUE_CHARS, stats),
        "after": _clamped(member.after, MAX_VALUE_CHARS, stats),
        "context": _clamped(member.context or "", MAX_CONTEXT_CHARS, stats) or None,
        "human_rationale": _clamped(
            member.human_rationale or "", MAX_RATIONALE_CHARS, stats
        )
        or None,
        "rule_set_id": member.rule_set_id,
        "occurred_at": member.occurred_at.isoformat() if member.occurred_at else None,
    }


def render_groups(cluster: CandidateCluster, stats: dict[str, int] | None = None) -> str:
    """**逐条**渲染本簇的指纹组与成员（提示词里出现的成员 = 真的送出去的成员）。

    ``stats`` 收下**渲染期截断计数**（可选；不传则只渲染不记账）。
    """

    payload = [
        {
            "group_id": group.group_id,
            "semantic_fingerprint": group.semantic_fingerprint,
            "member_count": group.member_count,
            "members": [_member_payload(member, stats) for member in group.members],
        }
        for group in cluster.groups
    ]
    return canonical_json(payload)


def render_existing_knowledge(cluster: CandidateCluster) -> str:
    return canonical_json([item.as_payload() for item in cluster.existing])


def prompt_values(
    cluster: CandidateCluster, stats: dict[str, int] | None = None
) -> dict[str, Any]:
    """模板占位符取值（**闭集从单一真源注入**，提示词里不写第二份字面量）。"""

    return {
        "cluster_key": cluster.cluster_key,
        "member_count": cluster.member_count,
        "group_count": cluster.group_count,
        "groups": render_groups(cluster, stats),
        "existing_knowledge": render_existing_knowledge(cluster),
        "knowledge_kinds": ", ".join(KNOWLEDGE_KINDS),
        "applicability_values": ", ".join(CORRECTION_APPLICABILITY_VALUES),
        "exception_kinds": ", ".join(EXCEPTION_KINDS),
    }


@dataclass(frozen=True)
class ClusterPrompts:
    """两个提示词（默认值来自 :mod:`app.prompt_templates`；租户覆盖由调用方注入）。"""

    system: str = get_prompt_default(CLUSTER_SYSTEM_KEY)
    user: str = get_prompt_default(CLUSTER_USER_KEY)

    @classmethod
    def resolve(cls, overrides: Mapping[str, str] | None = None) -> "ClusterPrompts":
        """用租户覆盖值合并默认模板（空值 / 缺失 / 非法键一律回落默认）。"""

        values = {key: get_prompt_default(key) for key in KNOWLEDGE_CLUSTER_PROMPT_KEYS}
        for key, value in (overrides or {}).items():
            if key in values and isinstance(value, str) and value.strip():
                values[key] = value
        return cls(system=values[CLUSTER_SYSTEM_KEY], user=values[CLUSTER_USER_KEY])

    def snapshot(self) -> dict[str, Any]:
        """只含 ``sha256`` 与 ``chars`` 的快照（**绝不**含提示词正文）。"""

        return {
            "templates": {
                CLUSTER_SYSTEM_KEY: {
                    "sha256": hashlib.sha256(self.system.encode("utf-8")).hexdigest(),
                    "chars": len(self.system),
                },
                CLUSTER_USER_KEY: {
                    "sha256": hashlib.sha256(self.user.encode("utf-8")).hexdigest(),
                    "chars": len(self.user),
                },
            }
        }


def build_messages(
    prompts: ClusterPrompts,
    cluster: CandidateCluster,
    stats: dict[str, int] | None = None,
) -> list[dict[str, str]]:
    values = prompt_values(cluster, stats)
    return [
        {"role": "system", "content": render_template(prompts.system, values)},
        {"role": "user", "content": render_template(prompts.user, values)},
    ]


# ============================================================================
# LLM 调用（失败带错误码重试 1 次后才降级；绝不把失败当"同类/不同类"）
# ============================================================================


@dataclass(frozen=True)
class _LLMCallOutcome:
    value: ClusterClassificationResponse | None = None
    calls: int = 0
    error_code: str | None = None
    error_type: str | None = None


def _output_error_code(exc: Exception) -> str:
    """LLM 异常 → 原因码（与 E2.3/E5.1 同口径：输出不可用与调用不可用分开）。"""

    error_type = getattr(exc, "error_type", "") or ""
    if error_type == "invalid_response":
        message = str(exc).lower()
        if any(hint in message for hint in _TRUNCATION_HINTS):
            return REASON_LLM_OUTPUT_TRUNCATED
        return REASON_LLM_OUTPUT_INVALID
    return REASON_LLM_UNAVAILABLE


def _with_retry_note(
    messages: list[dict[str, str]], error_code: str | None
) -> list[dict[str, str]]:
    note = (
        f"\n\n[上一次输出不可用：{error_code or REASON_LLM_OUTPUT_INVALID}]"
        "请严格按输出契约只输出合法 JSON，不要输出任何解释文字。"
    )
    return [*messages[:-1], {**messages[-1], "content": messages[-1]["content"] + note}]


def _call_model(llm: Any, messages: list[dict[str, str]]) -> _LLMCallOutcome:
    last_code: str | None = None
    last_type: str | None = None
    calls = 0
    for attempt in range(CLUSTER_RETRY_LIMIT + 1):
        current = messages if attempt == 0 else _with_retry_note(messages, last_code)
        calls += 1
        try:
            payload = llm.chat_json(messages=current, **CLUSTER_LLM_CALL_PARAMS)
        except Exception as exc:  # noqa: BLE001 - 任何调用期异常都降级，绝不炸掉批处理
            last_code = _output_error_code(exc)
            last_type = getattr(exc, "error_type", None) or type(exc).__name__
            logger.warning("知识聚类第 %d 次调用失败：%s", calls, exc)
            continue
        if not isinstance(payload, Mapping):
            last_code = REASON_LLM_OUTPUT_INVALID
            last_type = type(payload).__name__
            continue
        try:
            return _LLMCallOutcome(
                value=ClusterClassificationResponse.model_validate(dict(payload)),
                calls=calls,
            )
        except Exception as exc:  # noqa: BLE001 - 出参不合契约 = 输出不可用
            last_code = REASON_LLM_OUTPUT_INVALID
            last_type = type(exc).__name__
            logger.warning("知识聚类第 %d 次出参不合契约：%s", calls, exc)
    return _LLMCallOutcome(value=None, calls=calls, error_code=last_code, error_type=last_type)


@dataclass(frozen=True)
class ClassifyOutcome:
    """一簇的分类结果 + 记账（可观察，不静默）。"""

    cluster_key: str
    response: ClusterClassificationResponse | None = None
    reason_codes: tuple[str, ...] = ()
    llm_calls: int = 0
    prompt_chars: int = 0
    #: 渲染期被截断的取值个数（**结构化记账**：截断必须可见，见 ``_clamped``）
    values_truncated: int = 0

    @property
    def ok(self) -> bool:
        return self.response is not None and not self.reason_codes


def classify_cluster(
    cluster: CandidateCluster,
    *,
    llm: Any,
    prompts: ClusterPrompts,
) -> ClassifyOutcome:
    """一簇一次调用：渲染 → 调用（失败重试 1 次）→ 机械校验。"""

    if llm is None:
        return ClassifyOutcome(
            cluster_key=cluster.cluster_key, reason_codes=(REASON_LLM_UNAVAILABLE,)
        )
    stats: dict[str, int] = {}
    messages = build_messages(prompts, cluster, stats)
    truncated = int(stats.get("values_truncated", 0))
    prompt_chars = sum(len(item["content"]) for item in messages)
    if prompt_chars > MAX_RENDER_CHARS:
        # **绝不悄悄截断成员**（那会让"提示词里的成员"与真的送出去的成员不一致）
        return ClassifyOutcome(
            cluster_key=cluster.cluster_key,
            reason_codes=(REASON_PROMPT_TOO_LARGE,),
            prompt_chars=prompt_chars,
            values_truncated=truncated,
        )
    call = _call_model(llm, messages)
    if call.value is None:
        return ClassifyOutcome(
            cluster_key=cluster.cluster_key,
            reason_codes=(call.error_code or REASON_LLM_UNAVAILABLE,),
            llm_calls=call.calls,
            prompt_chars=prompt_chars,
            values_truncated=truncated,
        )
    reasons = validate_classification(cluster, call.value)
    return ClassifyOutcome(
        cluster_key=cluster.cluster_key,
        response=call.value,
        reason_codes=reasons,
        llm_calls=call.calls,
        prompt_chars=prompt_chars,
        values_truncated=truncated,
    )


# ============================================================================
# 落库（分簇 SAVEPOINT：失败只回滚该簇）
# ============================================================================


@dataclass(frozen=True)
class PersistOutcome:
    knowledge_created: int = 0
    knowledge_updated: int = 0
    memberships_created: int = 0
    classes_written: int = 0
    failed: bool = False
    reason_codes: tuple[str, ...] = ()


def knowledge_fingerprint(
    *, cluster_key: str, knowledge_kind: str, seed_fingerprint: str
) -> str:
    """知识行身份：``(cluster_key, kind, 种子组指纹)`` 的版本化摘要。

    种子组 = 类内**最旧**的指纹组 ⇒ 同一来源的复发**累加到同一行**（"首次判定即固化"，
    R7）；``knowledge_fingerprint`` 因此可对账、可重算，且**不把粗粒度合并换个字段复活**
    （它有唯一身份语义但没有唯一约束：并发同键只会留下两行候选，由 E7.3 评测门裁决）。
    """

    payload = {
        "v": KNOWLEDGE_FINGERPRINT_VERSION,
        "cluster_key": cluster_key,
        "knowledge_kind": knowledge_kind,
        "seed": seed_fingerprint,
    }
    digest = hashlib.sha1(canonical_json(payload).encode("utf-8")).hexdigest()
    # 版本**前缀**（自描述、可对账；44 字符 ≤ 列宽 64）：换公式 ⇒ 前缀也换。
    return f"{KNOWLEDGE_FINGERPRINT_VERSION}-{digest}"


def _class_members(
    cluster: CandidateCluster, spec: KnowledgeClassSpec
) -> list[tuple[ClusterMember, str]]:
    """类里的成员（按组序展开，保持最旧优先的确定性顺序）。"""

    selected = set(spec.group_ids)
    pairs: list[tuple[ClusterMember, str]] = []
    for group in cluster.groups:
        if group.group_id not in selected:
            continue
        for member in group.members:
            pairs.append((member, group.group_id))
    return pairs


def _seed_of(pairs: Sequence[tuple[ClusterMember, str]]) -> ClusterMember:
    return min((member for member, _ in pairs), key=lambda item: item.sort_key)


def _exception_payload(spec: KnowledgeClassSpec) -> list[dict[str, str]]:
    return [
        {"kind": item.kind, "summary": _clean_line(item.summary)}
        for item in spec.exceptions
    ]


def _existing_memberships(
    db: Session, tenant_id: uuid.UUID, event_ids: Iterable[str]
) -> set[str]:
    ids = [uuid.UUID(event_id) for event_id in event_ids]
    if not ids:
        return set()
    rows = (
        db.execute(
            select(CorrectionKnowledgeEvent.event_id).where(
                CorrectionKnowledgeEvent.tenant_id == tenant_id,
                CorrectionKnowledgeEvent.event_id.in_(ids),
            )
        )
        .scalars()
        .all()
    )
    return {str(row) for row in rows}


def _resolve_knowledge(
    db: Session,
    tenant_id: uuid.UUID,
    cluster: CandidateCluster,
    spec: KnowledgeClassSpec,
    seed: ClusterMember,
) -> tuple[CorrectionKnowledge, bool]:
    """找到或新建知识行（返回 ``(行, 是否新建)``）。

    归并顺序：① LLM 明确指向的既有行（``target_knowledge_id``）→ ② 同
    ``(cluster_key, kind, 种子组指纹)`` 的既有行 → ③ 新建。

    ① 与 ② 都**跳过** :data:`MERGE_BLOCKING_STATUSES`（已退役 / 已判无效）：
    校验层会先拒收指向这类行的显式 target，这里再兜一次（计划与写库之间的并发窗口）。
    """

    row: CorrectionKnowledge | None = None
    if spec.target_knowledge_id:
        row = (
            db.execute(
                select(CorrectionKnowledge).where(
                    CorrectionKnowledge.tenant_id == tenant_id,
                    CorrectionKnowledge.id == uuid.UUID(spec.target_knowledge_id),
                )
            )
            .scalars()
            .first()
        )
        if row is not None and row.status in MERGE_BLOCKING_STATUSES:
            row = None
    if row is None:
        row = (
            db.execute(
                select(CorrectionKnowledge)
                .where(
                    CorrectionKnowledge.tenant_id == tenant_id,
                    CorrectionKnowledge.cluster_key == cluster.cluster_key,
                    CorrectionKnowledge.knowledge_kind == spec.knowledge_kind,
                    CorrectionKnowledge.semantic_fingerprint
                    == seed.semantic_fingerprint,
                    # ★ 绝不并进"已被人否决 / 已被评测判无效"的行：
                    # 那会把人的**新决定静默吞进退役行**（归属照样 +1 却永不产生新候选
                    # ⇒ "同一类修正出现第二次"的闭环断掉）。跳过它们 ⇒ 自然新建候选行
                    # （``knowledge_fingerprint`` **有意无唯一约束**，零迁移）。
                    CorrectionKnowledge.status.notin_(MERGE_BLOCKING_STATUSES),
                )
                .order_by(CorrectionKnowledge.created_at.asc())
            )
            .scalars()
            .first()
        )
    if row is None:
        row = CorrectionKnowledge(
            tenant_id=tenant_id,
            status="candidate",
            knowledge_kind=spec.knowledge_kind,
            cluster_key=cluster.cluster_key,
            knowledge_fingerprint=knowledge_fingerprint(
                cluster_key=cluster.cluster_key,
                knowledge_kind=spec.knowledge_kind,
                seed_fingerprint=seed.semantic_fingerprint,
            ),
            semantic_fingerprint=seed.semantic_fingerprint,
            applicability=spec.applicability,
            doc_type=seed.doc_type,
            object=_clean_line(spec.object) or None,
            before=seed.before,
            after=seed.after,
            statement=_clean_line(spec.statement),
            exceptions=_exception_payload(spec),
            source_event_id=uuid.UUID(seed.event_id),
        )
        db.add(row)
        db.flush()
        return row, True
    return row, False


def _merge_exceptions(row: CorrectionKnowledge, spec: KnowledgeClassSpec) -> None:
    """``exceptions`` **幂等并集**（按 ``(kind, summary)`` 去重，保持既有顺序在前）。"""

    existing = [item for item in (row.exceptions or []) if isinstance(item, Mapping)]
    seen = {(str(item.get("kind")), str(item.get("summary"))) for item in existing}
    merged = [dict(item) for item in existing]
    for item in _exception_payload(spec):
        key = (item["kind"], item["summary"])
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    row.exceptions = merged


def _merge_evidence_refs(row: CorrectionKnowledge, members: Sequence[ClusterMember]) -> None:
    """``evidence_refs`` 幂等并集（有界；只搬事件里的引用，不编造证据）。"""

    merged = [item for item in (row.evidence_refs or [])]
    seen = {canonical_json(item) for item in merged}
    for member in members:
        for item in member.evidence_refs:
            key = canonical_json(item)
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
            if len(merged) >= MAX_EVIDENCE_REFS:
                break
        if len(merged) >= MAX_EVIDENCE_REFS:
            break
    row.evidence_refs = merged


def _unambiguous_rule_set_id(
    db: Session, tenant_id: uuid.UUID, knowledge_id: uuid.UUID
) -> uuid.UUID | None:
    """归属行指向的事件里**只有一个**非空 ``rule_set_id`` 时返回它，否则 ``None``。"""

    stmt = (
        select(CorrectionEvent.rule_set_id)
        .select_from(CorrectionKnowledgeEvent)
        .join(CorrectionEvent, CorrectionEvent.id == CorrectionKnowledgeEvent.event_id)
        .where(
            CorrectionKnowledgeEvent.tenant_id == tenant_id,
            CorrectionKnowledgeEvent.knowledge_id == knowledge_id,
        )
    )
    values = {str(value) for value in db.execute(stmt).scalars().all() if value is not None}
    if len(values) == 1:
        return uuid.UUID(next(iter(values)))
    return None


def _persist_cluster(
    db: Session,
    tenant_id: uuid.UUID,
    cluster: CandidateCluster,
    response: ClusterClassificationResponse,
) -> PersistOutcome:
    """把一簇的结论写成候选行与归属行（**整簇一个 SAVEPOINT**）。"""

    created = updated = memberships = classes = 0
    try:
        with db.begin_nested():
            for spec in response.classes:
                pairs = _class_members(cluster, spec)
                seed = _seed_of(pairs)
                row, is_new = _resolve_knowledge(db, tenant_id, cluster, spec, seed)
                if is_new:
                    created += 1
                else:
                    updated += 1
                    if not row.statement:
                        row.statement = _clean_line(spec.statement)
                    if row.applicability is None:
                        row.applicability = spec.applicability
                    _merge_exceptions(row, spec)
                _merge_evidence_refs(row, [member for member, _ in pairs])

                pending_events = [member.event_id for member, _ in pairs]
                already = _existing_memberships(db, tenant_id, pending_events)
                for member, group_id in pairs:
                    if member.event_id in already:
                        continue
                    db.add(
                        CorrectionKnowledgeEvent(
                            tenant_id=tenant_id,
                            knowledge_id=row.id,
                            event_id=uuid.UUID(member.event_id),
                            match_evidence={
                                "v": MATCH_EVIDENCE_VERSION,
                                "cluster_key": cluster.cluster_key,
                                "group_id": group_id,
                                "semantic_fingerprint": member.semantic_fingerprint,
                                "knowledge_kind": spec.knowledge_kind,
                                "match_basis": "cluster_key+llm_class",
                            },
                        )
                    )
                    memberships += 1
                db.flush()

                count = int(
                    db.execute(
                        select(func.count())
                        .select_from(CorrectionKnowledgeEvent)
                        .where(
                            CorrectionKnowledgeEvent.tenant_id == tenant_id,
                            CorrectionKnowledgeEvent.knowledge_id == row.id,
                        )
                    ).scalar_one()
                )
                row.recurrence_count = count
                row.member_count = count
                rule_set_id = _unambiguous_rule_set_id(db, tenant_id, row.id)
                if rule_set_id is not None:
                    row.rule_set_id = rule_set_id
                classes += 1
            db.flush()
    except Exception:
        logger.warning("知识候选写入失败（只回滚该簇）: %s", cluster.cluster_key, exc_info=True)
        return PersistOutcome(failed=True, reason_codes=(REASON_WRITE_FAILED,))
    return PersistOutcome(
        knowledge_created=created,
        knowledge_updated=updated,
        memberships_created=memberships,
        classes_written=classes,
    )


# ============================================================================
# 运行摘要 + 编排
# ============================================================================


@dataclass(frozen=True)
class ClusterRunReport:
    """一次聚类的运行摘要（进 CLI 报告与指标；**只含计数与 ID**）。"""

    mode: str
    tenant_id: str
    applied: bool = False
    planned_clusters: int = 0
    deferred_clusters: int = 0
    deferred_members: int = 0
    windowed_clusters: int = 0
    groups_total: int = 0
    members_included: int = 0
    events_unassigned: int = 0
    clusters_classified: int = 0
    clusters_failed: int = 0
    classes_created: int = 0
    knowledge_created: int = 0
    knowledge_updated: int = 0
    memberships_created: int = 0
    llm_calls: int = 0
    #: 渲染期被截断的取值个数（可见但不判 incomplete：落库资产仍是原值）
    values_truncated: int = 0
    llm_error_codes: tuple[str, ...] = ()
    reason_codes: tuple[str, ...] = ()
    incomplete_reasons: tuple[str, ...] = ()
    model: str | None = None
    prompt_snapshot: Mapping[str, Any] = field(default_factory=dict)

    @property
    def split_rate(self) -> float:
        """分裂率指标（R2：**不设最小成员数门槛**，用比率暴露劣化）。"""

        if self.groups_total <= 0:
            return 0.0
        return round(self.classes_created / self.groups_total, 4)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "tenant_id": self.tenant_id,
            "applied": self.applied,
            "planned_clusters": self.planned_clusters,
            "deferred_clusters": self.deferred_clusters,
            "deferred_members": self.deferred_members,
            "windowed_clusters": self.windowed_clusters,
            "groups_total": self.groups_total,
            "members_included": self.members_included,
            "events_unassigned": self.events_unassigned,
            "clusters_classified": self.clusters_classified,
            "clusters_failed": self.clusters_failed,
            "classes_created": self.classes_created,
            "split_rate": self.split_rate,
            "knowledge_created": self.knowledge_created,
            "knowledge_updated": self.knowledge_updated,
            "memberships_created": self.memberships_created,
            "llm_calls": self.llm_calls,
            "values_truncated": self.values_truncated,
            "llm_error_codes": list(self.llm_error_codes),
            "reason_codes": list(self.reason_codes),
            "incomplete_reasons": list(self.incomplete_reasons),
            "model": self.model,
            "prompt_snapshot": dict(self.prompt_snapshot),
        }


def _flags_snapshot_for(db: Session, tenant_id: uuid.UUID, supplied: Any) -> Any:
    """快照只取一次（运行中不漂移）；读取失败 ⇒ ``None`` ⇒ 模式解析 fail-closed 到 off。"""

    if supplied is not None:
        return supplied
    try:
        from .settings_service import get_pipeline_flags

        return get_pipeline_flags(db, tenant_id)
    except Exception:  # pragma: no cover - 配置不可读一律按 off（fail-closed）
        logger.warning("读取流水线开关失败：按 off 处理", exc_info=True)
        return None


def _metric_counts(report: ClusterRunReport) -> dict[str, int]:
    return {
        "planned_clusters": report.planned_clusters,
        "deferred_clusters": report.deferred_clusters,
        "deferred_members": report.deferred_members,
        "members_included": report.members_included,
        "classes_created": report.classes_created,
        "clusters_failed": report.clusters_failed,
        "knowledge_created": report.knowledge_created,
        "knowledge_updated": report.knowledge_updated,
        "memberships_created": report.memberships_created,
        "llm_calls": report.llm_calls,
        "values_truncated": report.values_truncated,
    }


def _record_metrics(db: Session, tenant_id: uuid.UUID, report: ClusterRunReport) -> None:
    """指标写入**绝不影响主流程**（自建 SAVEPOINT，失败只记日志）。

    每次运行一条 ``knowledge_cluster_summary``；**有失败簇时再加一条**
    ``knowledge_cluster_failure``（与 E0.1 既有的 ``*_failure`` 事件同形：
    失败必须能被单独筛出来，而不是只能从 summary 的计数里推断）。
    """

    reason_code = report.reason_codes[0] if report.reason_codes else "ok"
    if reason_code not in refactor_metrics.REASON_CODES:
        reason_code = "unknown"
    try:
        with db.begin_nested():
            refactor_metrics.record_event(
                db,
                tenant_id=tenant_id,
                stage="learning",
                event_type="knowledge_cluster_summary",
                counts=_metric_counts(report),
                refs={"run_id": uuid.uuid4().hex},
                reason_code=reason_code,
            )
            if report.clusters_failed:
                refactor_metrics.record_event(
                    db,
                    tenant_id=tenant_id,
                    stage="learning",
                    event_type="knowledge_cluster_failure",
                    counts={"clusters_failed": report.clusters_failed},
                    refs={"run_id": uuid.uuid4().hex},
                    reason_code=reason_code,
                )
    except Exception:  # pragma: no cover - 观测设施绝不拖垮批处理
        logger.warning("知识聚类指标写入失败（不影响结果）", exc_info=True)


def run_clustering(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    apply: bool = True,
    llm: Any = None,
    flags_snapshot: Any = None,
    max_clusters: int = DEFAULT_MAX_CLUSTERS_PER_RUN,
    max_members: int = MAX_CLUSTER_MEMBERS,
    prompt_overrides: Mapping[str, str] | None = None,
) -> ClusterRunReport:
    """两阶段聚类入口（``apply=False`` ⇒ 只跑阶段一，零 LLM、零写入）。

    - ``off``（含 Kill Switch / 白名单未命中 / 快照缺失 / 非法）⇒ **零调用零写入**；
    - ``shadow``：新链路照跑、只写 ``status='candidate'`` 的候选行与归属行，
      **绝不触碰任何生效面**（本任务 `live` 与 `shadow` 行为相同：唯一写面就是候选行）；
    - 失败簇零写入 ⇒ 事件仍未被归属 ⇒ **下一轮自然重试**。
    """

    snapshot = _flags_snapshot_for(db, tenant_id, flags_snapshot)
    mode = clusterer.resolve_knowledge_mode(snapshot)
    if mode == MODE_OFF:
        return ClusterRunReport(
            mode=MODE_OFF,
            tenant_id=str(tenant_id),
            applied=False,
            reason_codes=(REASON_MODE_OFF,),
        )

    plan: ClusterPlan = clusterer.plan_clusters(
        db, tenant_id, max_clusters=max_clusters, max_members=max_members
    )
    plan_reasons = tuple(plan.reason_codes)
    base = dict(
        mode=mode,
        tenant_id=str(tenant_id),
        planned_clusters=len(plan.clusters),
        deferred_clusters=plan.deferred_clusters,
        deferred_members=plan.deferred_members,
        windowed_clusters=plan.windowed_clusters,
        groups_total=plan.groups_total,
        members_included=plan.members_included,
        events_unassigned=plan.events_unassigned,
        incomplete_reasons=plan.incomplete_reasons,
    )
    if not apply:
        return ClusterRunReport(applied=False, reason_codes=plan_reasons, **base)

    prompts = ClusterPrompts.resolve(prompt_overrides)
    client = llm
    client_error: str | None = None
    if client is None and plan.clusters:
        try:
            from ..llm_client import get_llm_client

            client = get_llm_client()
        except Exception as exc:  # noqa: BLE001 - 建不起客户端同样是"LLM 不可用"
            client_error = _output_error_code(exc)
            logger.warning("知识聚类 LLM 客户端不可用：%s", exc)
            client = None

    classes = classified = failed = llm_calls = truncated = 0
    created = updated = memberships = 0
    error_codes: list[str] = list(plan_reasons)
    for cluster in plan.clusters:
        outcome = classify_cluster(cluster, llm=client, prompts=prompts)
        llm_calls += outcome.llm_calls
        truncated += outcome.values_truncated
        if not outcome.ok:
            failed += 1
            error_codes.extend(outcome.reason_codes)
            continue
        response = outcome.response
        if response is None:  # pragma: no cover - ok ⇒ response 必非空（防御分支）
            failed += 1
            error_codes.append(REASON_LLM_OUTPUT_INVALID)
            continue
        try:
            result = _persist_cluster(db, tenant_id, cluster, response)
        except Exception:  # noqa: BLE001 - 兜底：单簇异常绝不放倒整轮（其它簇照常）
            logger.warning(
                "知识候选写入异常（只跳过该簇）: %s", cluster.cluster_key, exc_info=True
            )
            result = PersistOutcome(failed=True, reason_codes=(REASON_WRITE_FAILED,))
        if result.failed:
            failed += 1
            error_codes.extend(result.reason_codes)
            continue
        classified += 1
        classes += result.classes_written
        created += result.knowledge_created
        updated += result.knowledge_updated
        memberships += result.memberships_created
    if client is None and plan.clusters and client_error:
        error_codes.append(client_error)

    report = ClusterRunReport(
        **base,
        applied=True,
        clusters_classified=classified,
        clusters_failed=failed,
        classes_created=classes,
        knowledge_created=created,
        knowledge_updated=updated,
        memberships_created=memberships,
        llm_calls=llm_calls,
        values_truncated=truncated,
        llm_error_codes=tuple(
            code for code in dict.fromkeys(error_codes) if code in CLUSTER_LLM_ERROR_CODES
        ),
        reason_codes=tuple(dict.fromkeys(error_codes)),
        model=str(getattr(client, "model", "") or "") or None,
        prompt_snapshot=prompts.snapshot(),
    )
    _record_metrics(db, tenant_id, report)
    return report


# ============================================================================
# 只读查询（R4：本任务只有这一处读面 + CLI）
# ============================================================================


def retire_knowledge_candidate(
    db: Session,
    tenant_id: uuid.UUID,
    knowledge_id: uuid.UUID,
    *,
    reason: str,
    retired_by: uuid.UUID | None = None,
) -> CorrectionKnowledge | None:
    """**人工否决**（Q5）：``candidate → retired``（本任务**唯一**写 ``retired_*`` 的入口）。

    语义边界（与被测试钉住的三条）：

    - 只退役、**绝不**改 ``statement``/``applicability``/``exceptions``（人工否决是"这条知识
      不要了"，不是"改写它"）；知识行与事件行**都不会被删除**（历史可审计）；
    - 已 ``retired`` 的行**幂等**返回（重复否决不报错、不改时间戳）；
    - 终态不可复活：``retired`` 出发的任何流转由状态机守卫拒绝（``can_transition_knowledge``）。
    """

    row = (
        db.execute(
            select(CorrectionKnowledge).where(
                CorrectionKnowledge.tenant_id == tenant_id,
                CorrectionKnowledge.id == knowledge_id,
            )
        )
        .scalars()
        .first()
    )
    if row is None:
        return None
    if row.status == "retired":
        return row
    if not can_transition_knowledge(row.status, "retired"):
        raise ValueError(f"知识行状态 {row.status!r} 不允许退役")
    row.status = "retired"
    row.retire_reason = str(reason or "").strip() or None
    row.retired_by = retired_by
    row.retired_at = datetime.now()
    db.flush()
    return row


def list_knowledge_candidates(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    status: str | None = "candidate",
    cluster_key: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """列出知识候选（只读；**只返回计数与短文本**，不做任何写入）。"""

    stmt = select(CorrectionKnowledge).where(CorrectionKnowledge.tenant_id == tenant_id)
    if status is not None:
        stmt = stmt.where(CorrectionKnowledge.status == status)
    if cluster_key is not None:
        stmt = stmt.where(CorrectionKnowledge.cluster_key == cluster_key)
    rows = (
        db.execute(
            stmt.order_by(CorrectionKnowledge.created_at.asc(), CorrectionKnowledge.id.asc())
            .limit(max(1, min(int(limit), 500)))
        )
        .scalars()
        .all()
    )
    return [
        {
            "knowledge_id": str(row.id),
            "status": row.status,
            "knowledge_kind": row.knowledge_kind,
            "cluster_key": row.cluster_key,
            "knowledge_fingerprint": row.knowledge_fingerprint,
            "semantic_fingerprint": row.semantic_fingerprint,
            "applicability": row.applicability,
            "statement": row.statement,
            "recurrence_count": int(row.recurrence_count or 0),
            "member_count": int(row.member_count or 0),
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


__all__ = [
    "CLUSTER_LLM_CALL_PARAMS",
    "CLUSTER_LLM_ERROR_CODES",
    "CLUSTER_REASON_CODES",
    "CLUSTER_RETRY_LIMIT",
    "CLUSTER_SYSTEM_KEY",
    "CLUSTER_USER_KEY",
    "CODE_SHAPE_NODE_TYPES",
    "EXCEPTION_KINDS",
    "KNOWLEDGE_CLUSTER_PROMPT_KEYS",
    "KNOWLEDGE_FINGERPRINT_VERSION",
    "MATCH_EVIDENCE_VERSION",
    "MERGE_BLOCKING_STATUSES",
    "MAX_RENDER_CHARS",
    "ClusterClassificationResponse",
    "ClusterPrompts",
    "ClusterRunReport",
    "ClassifyOutcome",
    "KnowledgeClassSpec",
    "KnowledgeExceptionSpec",
    "PersistOutcome",
    "build_messages",
    "classify_cluster",
    "detect_code_shape",
    "knowledge_fingerprint",
    "list_knowledge_candidates",
    "prompt_values",
    "render_existing_knowledge",
    "render_groups",
    "render_template",
    "retire_knowledge_candidate",
    "run_clustering",
    "single_line_violation",
    "validate_classification",
]
