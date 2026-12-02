"""v0.6.1 重启：候选规则的可用子集状态契约。

本模块只汇总编译流水线已经产生的事实，不解释业务语义，也不维护客户、
单据类型、字段或关键词规则。业务判断继续由 LLM 产出的候选 AST、模型判断、
Finding 与领域中立验证器提供。

这里刻意不读取实验开关。一个编译终态里的叶子候选只能进入两个发布处置：

* ``enabled``：可以进入版本、图谱、执行计划和审查；
* ``disabled``：仍作为版本覆盖事实保留，但不进入图谱和审查。

运行级故障（源文件不可读、事务失败、跨规则集污染等）不属于候选处置，必须
由编排层显式失败，不能伪装成 ``disabled``。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Sequence
from uuid import UUID

__all__ = [
    "CandidateDisposition",
    "CandidateDispositionFacts",
    "CandidateDispositionOutcome",
    "CandidatePartition",
    "DispositionContractError",
    "finalize_candidate_disposition",
    "partition_candidates",
]

CandidateDisposition = Literal["enabled", "disabled"]
ModelDisposition = Literal["enable", "disable", "uncertain"]


class DispositionContractError(ValueError):
    """输入事实违反候选处置契约。"""


@dataclass(frozen=True, slots=True)
class CandidateDispositionFacts:
    """一个叶子候选在编译终态时的领域中立事实。

    ``reason_codes`` 由上游模型、验证器或 Finding 提供；本模块不会根据业务
    字面量重新解释原因。``model_disposition`` 只表示模型对最终可用性的判断，
    不包含思维链。
    """

    candidate_id: UUID
    rule_set_id: UUID
    lifecycle_status: str
    validation_passed: bool
    execution_plan_status: str
    unresolved_blocking: bool = False
    model_disposition: ModelDisposition | None = None
    reason_codes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CandidateDispositionOutcome:
    candidate_id: UUID
    rule_set_id: UUID
    disposition: CandidateDisposition
    reason_codes: tuple[str, ...]

    @property
    def enabled(self) -> bool:
        return self.disposition == "enabled"


@dataclass(frozen=True, slots=True)
class CandidatePartition:
    """同一规则集一次编译的可用子集与覆盖率。"""

    rule_set_id: UUID
    items: tuple[CandidateDispositionOutcome, ...]
    enabled: tuple[CandidateDispositionOutcome, ...]
    disabled: tuple[CandidateDispositionOutcome, ...]

    @property
    def total_count(self) -> int:
        return len(self.items)

    @property
    def enabled_count(self) -> int:
        return len(self.enabled)

    @property
    def disabled_count(self) -> int:
        return len(self.disabled)

    @property
    def coverage_ratio(self) -> float:
        if not self.items:
            return 0.0
        return self.enabled_count / self.total_count

    @property
    def publishable(self) -> bool:
        """至少有一条可用规则时，才存在可发布子集。"""

        return bool(self.enabled)


def _normalized_reasons(values: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(value.strip() for value in values if value and value.strip()))


def finalize_candidate_disposition(
    facts: CandidateDispositionFacts,
) -> CandidateDispositionOutcome:
    """把编译终态事实收敛为 ``enabled`` 或 ``disabled``。

    这是工作流一致性判定，不是业务规则引擎：只有上游已经接受、验证通过、
    有可执行计划、没有未决阻塞项，且模型没有明确禁用/不确定时才启用。
    任何候选级问题都默认禁用，而不是阻塞同规则集的其它候选。
    """

    reported_reasons = list(_normalized_reasons(facts.reason_codes))
    disabling_reasons: list[str] = []
    if facts.lifecycle_status != "accepted":
        disabling_reasons.append("candidate_not_accepted")
    if not facts.validation_passed:
        disabling_reasons.append("validation_failed")
    if facts.execution_plan_status == "non_executable":
        disabling_reasons.append("execution_plan_not_executable")
    if facts.unresolved_blocking:
        disabling_reasons.append("unresolved_candidate_finding")
    if facts.model_disposition == "disable":
        disabling_reasons.append("model_disabled")
    elif facts.model_disposition == "uncertain":
        disabling_reasons.append("model_uncertain")

    normalized = _normalized_reasons((*reported_reasons, *disabling_reasons))
    disposition: CandidateDisposition = "disabled" if disabling_reasons else "enabled"
    return CandidateDispositionOutcome(
        candidate_id=facts.candidate_id,
        rule_set_id=facts.rule_set_id,
        disposition=disposition,
        reason_codes=normalized,
    )


def partition_candidates(
    *,
    rule_set_id: UUID,
    candidates: Sequence[CandidateDispositionFacts],
) -> CandidatePartition:
    """汇总一个规则集的候选；跨规则集输入直接拒绝。"""

    foreign_ids = {
        str(candidate.rule_set_id)
        for candidate in candidates
        if candidate.rule_set_id != rule_set_id
    }
    if foreign_ids:
        raise DispositionContractError(
            "候选处置禁止跨规则集混合：" + ", ".join(sorted(foreign_ids))
        )

    outcomes = tuple(finalize_candidate_disposition(item) for item in candidates)
    return CandidatePartition(
        rule_set_id=rule_set_id,
        items=outcomes,
        enabled=tuple(item for item in outcomes if item.enabled),
        disabled=tuple(item for item in outcomes if not item.enabled),
    )
