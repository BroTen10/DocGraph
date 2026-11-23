# -*- coding: utf-8 -*-
"""历史分支命中探针与退出清单（Task E8.1）。

**要回答的问题**：哪些历史分支仍在使用——**不能凭感觉删除**。本模块只做两件事：

1. **采集**：在**既有分支体 / 既有 try 体内**插一行裸语句 ``probe.note("<key>")``，
   由 owner（三个 flush 站点）在运行终点把命中计数折成 ``legacy_branch_summary``
   指标事件（E0.1 基座的加性用法：**1 个新 EVENT_TYPE + 6 个新 reason_code**，
   **不新增 stage / 不新增 refs 键 / 不新增 mode 键**）；
2. **退出清单**：``LEGACY_BRANCH_INVENTORY`` 逐键登记**键 → 类 → 原因码 → 文件 / 符号 /
   锚点 → 是否插桩 → 谁负责 flush → 已知调用点 → 覆盖缺口**，并用
   ``zero_hit_report``（**只读**）回答"零命中 / 没插桩 / 没流量"三分，直接服务 E8.4。

三分必须**有牙**（这是本任务的存在意义）：

- **没插桩**：``instrumented=False`` ⇒ ``coverage_complete=False`` ⇒ **不可删**；
  代码与清单**双向**一致（代码里多一个 ``note`` 或清单多一条都红）；
- **没流量**：心跳计数 ``branch_probe_runs`` 给分母，``probe_runs == 0`` ⇒ **不可删**
  （"没有事件"绝不能被读成"零命中"）；
- **覆盖不全**：``coverage_gap`` 显式列出未纳入 flush 的生产调用点 ⇒
  ``coverage_complete=False`` ⇒ **不可删**（危险方向是**低估**命中）。已登记三类：
  ③ 的非 owner 路径、⑤ 的构图失败路径、① 的 ``_emit_review_summary`` 回滚路径
  （``review_summary_failure_rolls_back_probe_events_under_counts_hits``）。

三个 owner（``begin()`` 首行 + 终点 ``flush()``，同一事务、绝不 commit / rollback）：

- ``services/review_service.py::_emit_review_summary``（stage=``review``）；
- ``services/contract_service.py::upload_contract_folder``（stage=``import``）；
- ``services/graph_builder_service.py::build_graph``（stage=``graph``）。

**非 owner 路径的命中直接丢弃**（无活动窗口 ⇒ ``note()`` 立即返回，fail-closed）：
例如 E3.4 双图对比直接以 ``graph_id`` 调 ``run_graph_review_with_contract``，
不会把命中泄漏进下一次 flush 的窗口。

**为什么 ``seed_rules`` 登记为"没插桩"**：**生产零消费者**（``backend/app`` 下零导入者；
全仓唯一导入者是仓库根目录的验收脚本 ``acceptance_run.py``）。为它造一个生产调用点就是
**造假命中**，还会污染 E8.4 的删除判据；正确做法是如实登记 ``instrumented=False`` /
``producer="none"``，并用测试（AST）证明"``backend/app`` 零导入者、全仓唯一导入者是脚本"
——**这本身就是 E8.4 需要的证据**。

**本模块的零业务词表纪律**：模块内所有**非锚点**字符串都是 ASCII 形态词
（键 / 类 / 原因码 / 路径 / 缺口码）；只有 ``anchor_text`` 允许含 CJK，因为它是
**被观测文件的逐字原文**（那些文件的历史手工文案本身就是中文）——锚点必须逐字，
否则"锚点原文唯一 + 距锚点 ≤6 行"的守卫会退化成纸老虎。守卫见
``tests/test_legacy_branch_metrics.py::test_t3b``。
"""

from __future__ import annotations

import logging
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import RefactorMetricEvent
from .refactor_metrics import REASON_CODES as METRIC_REASON_CODES
from .refactor_metrics import STAGES, record_event

__all__ = [
    "EVENT_TYPE_LEGACY_BRANCH",
    "HIT_CLASSES",
    "REASON_CODE_LEGACY_GRAPH_FALLBACK",
    "REASON_CODE_LEGACY_REVIEW_FALLBACK",
    "REASON_CODE_KEYWORD_CLASSIFY",
    "REASON_CODE_CONSTANT_ALIAS",
    "REASON_CODE_SEED_RULE",
    "REASON_CODE_CHECK_CATEGORY_DISPATCH",
    "REASON_CODES",
    "LEGACY_BRANCH_INVENTORY",
    "LegacyBranchEntry",
    "HEARTBEAT_COUNT_KEY",
    "begin",
    "note",
    "flush",
    "reset",
    "active_counts",
    "current_scope",
    "zero_hit_report",
]

logger = logging.getLogger(__name__)

#: 探针事件的唯一事件类型（加性新增；**不新增 stage**，复用既有六阶段）。
EVENT_TYPE_LEGACY_BRANCH = "legacy_branch_summary"

#: 心跳计数键：每次 flush 记 1，给"没流量"当分母。
HEARTBEAT_COUNT_KEY = "branch_probe_runs"

#: 5 类历史分支命中（闭集）。
HIT_CLASSES: tuple[str, ...] = (
    "legacy_fallback",
    "keyword_classify",
    "constant_alias",
    "seed_rule",
    "check_category_dispatch",
)

#: 6 个原因码（① 按机制拆 2 个 + 其余 4 类各 1 个）。
REASON_CODE_LEGACY_GRAPH_FALLBACK = "legacy_graph_fallback"
REASON_CODE_LEGACY_REVIEW_FALLBACK = "legacy_review_fallback"
REASON_CODE_KEYWORD_CLASSIFY = "keyword_classify_hit"
REASON_CODE_CONSTANT_ALIAS = "constant_alias_hit"
REASON_CODE_SEED_RULE = "seed_rule_hit"
REASON_CODE_CHECK_CATEGORY_DISPATCH = "check_category_dispatch_hit"

#: 6 个原因码的稳定顺序（写入顺序 = 代码里的顺序，便于对账）。
REASON_CODES: tuple[str, ...] = (
    REASON_CODE_LEGACY_GRAPH_FALLBACK,
    REASON_CODE_LEGACY_REVIEW_FALLBACK,
    REASON_CODE_KEYWORD_CLASSIFY,
    REASON_CODE_CONSTANT_ALIAS,
    REASON_CODE_SEED_RULE,
    REASON_CODE_CHECK_CATEGORY_DISPATCH,
)

#: 词表漂移必须在**导入期**就炸：否则 ``record_event`` 抛的 ValueError 会被
#: ``flush`` 的"绝不抛"兜底吞掉 ⇒ 退化成**静默丢事件**（最危险的一种"看起来正常"）。
if not set(REASON_CODES) <= set(METRIC_REASON_CODES):  # pragma: no cover - 导入期自检
    raise RuntimeError(
        f"legacy_branch_probe 原因码与 refactor_metrics.REASON_CODES 不同步: "
        f"{sorted(set(REASON_CODES) - set(METRIC_REASON_CODES))}"
    )


@dataclass(frozen=True)
class LegacyBranchEntry:
    """退出清单的一条：一个可观测键 = 一个**既有分支命中处**。

    锚点契约（由 ``tests/test_legacy_branch_metrics.py`` 机械核对）：

    - ``anchor_text`` 是被观测文件里的**逐字原文**，且在该文件内**唯一**；
    - ``anchor_test`` 是**最近外层分支守卫**的 ``ast.unparse`` 逐字形态
      （``If.test`` / ``ExceptHandler.type``）；空串 = 该命中处**无条件**
      （函数体直接语句，没有"守卫"可言）；
    - ``anchor_arm``：``body`` / ``orelse``（守卫的哪一支）；空串 = 无条件；
    - ``symbol`` 是最近外层函数名；``note`` 必须落在距锚点 ≤6 行处且在同一分支里。
    """

    key: str
    hit_class: str
    reason_code: str
    file: str
    symbol: str
    anchor_text: str
    anchor_test: str = ""
    anchor_arm: str = ""
    instrumented: bool = False
    #: ``production`` = 命中处有生产触发路径；``none`` = 全仓零生产消费者（不得造假命中）。
    producer: str = "production"
    #: 负责把该键写进指标事件的 flush 站点（``<path>::<symbol>``）。
    flush_owners: tuple[str, ...] = ()
    #: 已知调用点（``<path>::<symbol>``，含非生产脚本，逐条登记）；登记了却不存在 ⇒ 守卫红。
    known_call_sites: tuple[str, ...] = ()
    #: 未纳入 flush 的生产调用点（**危险方向 = 低估命中** ⇒ ``coverage_complete=False``）。
    coverage_gap: tuple[str, ...] = ()
    owner_task: str = "E8.4"

    @property
    def coverage_complete(self) -> bool:
        """覆盖完整 = 已插桩 ∧ 有生产触发路径 ∧ 无已知未覆盖调用点。"""

        return bool(
            self.instrumented and self.producer == "production" and not self.coverage_gap
        )


_REVIEW_FLUSH = ("backend/app/services/review_service.py::_emit_review_summary",)

#: 具名缺口码：review 侧 ``probe.flush()`` 与 ``record_review_summary()`` 同在一个 ``try`` 里，
#: 后者抛错 ⇒ ``db.rollback()`` 把该次运行的命中**连同心跳一起**丢弃。单次失败**不**产生
#: "有流量零命中"假象（同事务、同生共死）；但"部分 run 成功 / 部分失败"时，成功 run 的
#: 心跳凑出分母、失败 run 的命中消失 ⇒ **危险方向（低估）**，与 R3 的构图失败路径缺口同构。
_REVIEW_ROLLBACK_GAP: tuple[str, ...] = (
    "review_summary_failure_rolls_back_probe_events_under_counts_hits",
)

#: 退出清单（**键 = 既有分支命中处**，不是调用方；口径见模块 docstring）。
LEGACY_BRANCH_INVENTORY: tuple[LegacyBranchEntry, ...] = (
    # ========================================================================
    # ① 旧 fallback：图谱读侧（graph_review_service）
    # ========================================================================
    LegacyBranchEntry(
        key="graph_review_legacy_snapshot",
        hit_class="legacy_fallback",
        reason_code=REASON_CODE_LEGACY_GRAPH_FALLBACK,
        file="backend/app/services/graph_review_service.py",
        symbol="run_graph_review",
        anchor_text="snapshot = tenant_get(db, RuleSnapshot, snapshot_id, tenant_id)",
        anchor_test="snapshot_id is not None",
        anchor_arm="body",
        instrumented=True,
        producer="production",
        flush_owners=_REVIEW_FLUSH,
        known_call_sites=(
            "backend/app/services/review_service.py::_run_review_pipeline",
            "backend/app/services/graph_review_service.py::run_graph_review_with_contract",
        ),
        coverage_gap=_REVIEW_ROLLBACK_GAP,
    ),
    LegacyBranchEntry(
        key="graph_review_resolution_fallback",
        hit_class="legacy_fallback",
        reason_code=REASON_CODE_LEGACY_GRAPH_FALLBACK,
        file="backend/app/services/graph_review_service.py",
        symbol="run_graph_review",
        anchor_text="if resolution.fallback or resolution.reason_code:",
        anchor_test="resolution.fallback or resolution.reason_code",
        anchor_arm="body",
        instrumented=True,
        producer="production",
        flush_owners=_REVIEW_FLUSH,
        known_call_sites=(
            "backend/app/services/review_service.py::_run_review_pipeline",
            "backend/app/services/graph_review_service.py::run_graph_review_with_contract",
        ),
        coverage_gap=_REVIEW_ROLLBACK_GAP,
    ),
    # ========================================================================
    # ① 旧 fallback：审查侧（review_service 三处回退 + legacy 档四类检查）
    # ========================================================================
    LegacyBranchEntry(
        key="review_graph_empty_fallback",
        hit_class="legacy_fallback",
        reason_code=REASON_CODE_LEGACY_REVIEW_FALLBACK,
        file="backend/app/services/review_service.py",
        symbol="_run_review_pipeline",
        anchor_text='logger.info("审查任务 %s: 图谱返回空结果，fallback 到旧逻辑", task.id)',
        anchor_test="results_from_graph",
        anchor_arm="orelse",
        instrumented=True,
        producer="production",
        flush_owners=_REVIEW_FLUSH,
        known_call_sites=("backend/app/services/review_service.py::_run_review_thread",),
        coverage_gap=_REVIEW_ROLLBACK_GAP,
    ),
    LegacyBranchEntry(
        key="review_graph_value_error_fallback",
        hit_class="legacy_fallback",
        reason_code=REASON_CODE_LEGACY_REVIEW_FALLBACK,
        file="backend/app/services/review_service.py",
        symbol="_run_review_pipeline",
        anchor_text='logger.info("审查任务 %s: 图谱不可用（%s），fallback 到旧逻辑", task.id, e)',
        anchor_test="ValueError",
        anchor_arm="body",
        instrumented=True,
        producer="production",
        flush_owners=_REVIEW_FLUSH,
        known_call_sites=("backend/app/services/review_service.py::_run_review_thread",),
        coverage_gap=_REVIEW_ROLLBACK_GAP,
    ),
    LegacyBranchEntry(
        key="review_graph_exception_fallback",
        hit_class="legacy_fallback",
        reason_code=REASON_CODE_LEGACY_REVIEW_FALLBACK,
        file="backend/app/services/review_service.py",
        symbol="_run_review_pipeline",
        anchor_text=(
            'logger.warning("审查任务 %s: 图谱驱动审查失败（%s），fallback 到旧逻辑", task.id, e, '
            "exc_info=True)"
        ),
        anchor_test="Exception",
        anchor_arm="body",
        instrumented=True,
        producer="production",
        flush_owners=_REVIEW_FLUSH,
        known_call_sites=("backend/app/services/review_service.py::_run_review_thread",),
        coverage_gap=_REVIEW_ROLLBACK_GAP,
    ),
    LegacyBranchEntry(
        key="review_legacy_checks_with_live_rules",
        hit_class="legacy_fallback",
        reason_code=REASON_CODE_LEGACY_REVIEW_FALLBACK,
        file="backend/app/services/review_service.py",
        symbol="_run_review_pipeline",
        anchor_text='checks_source = "legacy_checks_with_live_rules"',
        anchor_test="pinned",
        anchor_arm="orelse",
        instrumented=True,
        producer="production",
        flush_owners=_REVIEW_FLUSH,
        known_call_sites=("backend/app/services/review_service.py::_run_review_thread",),
        coverage_gap=_REVIEW_ROLLBACK_GAP,
    ),
    LegacyBranchEntry(
        key="review_legacy_check_completeness",
        hit_class="legacy_fallback",
        reason_code=REASON_CODE_LEGACY_REVIEW_FALLBACK,
        file="backend/app/services/review_service.py",
        symbol="_run_review_pipeline",
        anchor_text="results.extend(_check_completeness(db, docs, rules_by_key, contract))",
        anchor_test="pinned",
        anchor_arm="orelse",
        instrumented=True,
        producer="production",
        flush_owners=_REVIEW_FLUSH,
        known_call_sites=("backend/app/services/review_service.py::_run_review_thread",),
        coverage_gap=_REVIEW_ROLLBACK_GAP,
    ),
    LegacyBranchEntry(
        key="review_legacy_check_stamp",
        hit_class="legacy_fallback",
        reason_code=REASON_CODE_LEGACY_REVIEW_FALLBACK,
        file="backend/app/services/review_service.py",
        symbol="_run_review_pipeline",
        anchor_text="results.extend(_check_stamp(db, docs, rules_by_key))",
        anchor_test="pinned",
        anchor_arm="orelse",
        instrumented=True,
        producer="production",
        flush_owners=_REVIEW_FLUSH,
        known_call_sites=("backend/app/services/review_service.py::_run_review_thread",),
        coverage_gap=_REVIEW_ROLLBACK_GAP,
    ),
    LegacyBranchEntry(
        key="review_legacy_check_accuracy",
        hit_class="legacy_fallback",
        reason_code=REASON_CODE_LEGACY_REVIEW_FALLBACK,
        file="backend/app/services/review_service.py",
        symbol="_run_review_pipeline",
        anchor_text="_check_accuracy(db, tenant_id, docs, rules_by_key, contract)",
        anchor_test="pinned",
        anchor_arm="orelse",
        instrumented=True,
        producer="production",
        flush_owners=_REVIEW_FLUSH,
        known_call_sites=("backend/app/services/review_service.py::_run_review_thread",),
        coverage_gap=_REVIEW_ROLLBACK_GAP,
    ),
    LegacyBranchEntry(
        key="review_legacy_check_time_logic",
        hit_class="legacy_fallback",
        reason_code=REASON_CODE_LEGACY_REVIEW_FALLBACK,
        file="backend/app/services/review_service.py",
        symbol="_run_review_pipeline",
        anchor_text="_check_time_logic(db, tenant_id, docs, rules_by_key, contract)",
        anchor_test="pinned",
        anchor_arm="orelse",
        instrumented=True,
        producer="production",
        flush_owners=_REVIEW_FLUSH,
        known_call_sites=("backend/app/services/review_service.py::_run_review_thread",),
        coverage_gap=_REVIEW_ROLLBACK_GAP,
    ),
    # ========================================================================
    # ② 关键词分类：人手维护的文件名关键词表 + 三条默认分支
    #    （``registry`` 命中与 ``DOC_OTHER`` 兜底**不是**人手词表分支 ⇒ 按设计不计数，
    #     否则会把"新类型动态注册"也算成历史包袱，污染 E8.4 的删除判据）
    # ========================================================================
    LegacyBranchEntry(
        key="classifier_keyword_rule_registry",
        hit_class="keyword_classify",
        reason_code=REASON_CODE_KEYWORD_CLASSIFY,
        file="backend/app/services/file_classifier.py",
        symbol="classify_file",
        anchor_text="return doc_type, registry[doc_type]",
        anchor_test="registry is not None and doc_type in registry",
        anchor_arm="body",
        instrumented=True,
        producer="production",
        flush_owners=("backend/app/services/contract_service.py::upload_contract_folder",),
        known_call_sites=(
            "backend/app/services/contract_service.py::upload_contract_folder",
            "backend/app/services/file_classifier.py::classify_files",
        ),
    ),
    LegacyBranchEntry(
        key="classifier_keyword_rule_required",
        hit_class="keyword_classify",
        reason_code=REASON_CODE_KEYWORD_CLASSIFY,
        file="backend/app/services/file_classifier.py",
        symbol="classify_file",
        anchor_text="return doc_type, doc_type in REQUIRED_DOC_TYPES",
        anchor_test="kw in original",
        anchor_arm="body",
        instrumented=True,
        producer="production",
        flush_owners=("backend/app/services/contract_service.py::upload_contract_folder",),
        known_call_sites=(
            "backend/app/services/contract_service.py::upload_contract_folder",
            "backend/app/services/file_classifier.py::classify_files",
        ),
    ),
    LegacyBranchEntry(
        key="classifier_bank_voucher_pay",
        hit_class="keyword_classify",
        reason_code=REASON_CODE_KEYWORD_CLASSIFY,
        file="backend/app/services/file_classifier.py",
        symbol="classify_file",
        anchor_text="return DOC_PAY_VOUCHER, True",
        anchor_test="_BANK_VOUCHER_PAY_PATTERN.search(original)",
        anchor_arm="body",
        instrumented=True,
        producer="production",
        flush_owners=("backend/app/services/contract_service.py::upload_contract_folder",),
        known_call_sites=(
            "backend/app/services/contract_service.py::upload_contract_folder",
            "backend/app/services/file_classifier.py::classify_files",
        ),
    ),
    LegacyBranchEntry(
        key="classifier_bank_voucher_receive",
        hit_class="keyword_classify",
        reason_code=REASON_CODE_KEYWORD_CLASSIFY,
        file="backend/app/services/file_classifier.py",
        symbol="classify_file",
        anchor_text="if _BANK_VOUCHER_RECEIVE_PATTERN.search(original):",
        anchor_test="_BANK_VOUCHER_RECEIVE_PATTERN.search(original)",
        anchor_arm="body",
        instrumented=True,
        producer="production",
        flush_owners=("backend/app/services/contract_service.py::upload_contract_folder",),
        known_call_sites=(
            "backend/app/services/contract_service.py::upload_contract_folder",
            "backend/app/services/file_classifier.py::classify_files",
        ),
    ),
    LegacyBranchEntry(
        key="classifier_bank_voucher_default",
        hit_class="keyword_classify",
        reason_code=REASON_CODE_KEYWORD_CLASSIFY,
        file="backend/app/services/file_classifier.py",
        symbol="classify_file",
        anchor_text="# 默认水单归为收款水单（实际由用户修正）",
        anchor_test="'水单' in original or '银行' in original",
        anchor_arm="body",
        instrumented=True,
        producer="production",
        flush_owners=("backend/app/services/contract_service.py::upload_contract_folder",),
        known_call_sites=(
            "backend/app/services/contract_service.py::upload_contract_folder",
            "backend/app/services/file_classifier.py::classify_files",
        ),
    ),
    LegacyBranchEntry(
        key="classifier_contract_default",
        hit_class="keyword_classify",
        reason_code=REASON_CODE_KEYWORD_CLASSIFY,
        file="backend/app/services/file_classifier.py",
        symbol="classify_file",
        anchor_text="return DOC_SALES_CONTRACT, False",
        anchor_test="'合同' in original",
        anchor_arm="body",
        instrumented=True,
        producer="production",
        flush_owners=("backend/app/services/contract_service.py::upload_contract_folder",),
        known_call_sites=(
            "backend/app/services/contract_service.py::upload_contract_folder",
            "backend/app/services/file_classifier.py::classify_files",
        ),
    ),
    LegacyBranchEntry(
        key="classifier_invoice_default",
        hit_class="keyword_classify",
        reason_code=REASON_CODE_KEYWORD_CLASSIFY,
        file="backend/app/services/file_classifier.py",
        symbol="classify_file",
        anchor_text="return DOC_SALES_INVOICE, False",
        anchor_test="'发票' in original",
        anchor_arm="body",
        instrumented=True,
        producer="production",
        flush_owners=("backend/app/services/contract_service.py::upload_contract_folder",),
        known_call_sites=(
            "backend/app/services/contract_service.py::upload_contract_folder",
            "backend/app/services/file_classifier.py::classify_files",
        ),
    ),
    # ========================================================================
    # ③ constants alias：doc_normalizer 读 constants.py 两张遗留表
    # ========================================================================
    LegacyBranchEntry(
        key="normalizer_doc_type_alias_table",
        hit_class="constant_alias",
        reason_code=REASON_CODE_CONSTANT_ALIAS,
        file="backend/app/services/doc_normalizer.py",
        symbol="build_doc_type_alias_index",
        anchor_text="index.setdefault(a, canonical)",
        anchor_test="a",
        anchor_arm="body",
        instrumented=True,
        producer="production",
        flush_owners=("backend/app/services/contract_service.py::upload_contract_folder",),
        known_call_sites=(
            "backend/app/services/contract_service.py::upload_contract_folder",
            "backend/app/services/rule_import_service.py::import_rules_from_text",
            "backend/app/services/rule_service.py::create_rule",
            "backend/app/services/rule_service.py::update_rule",
            "backend/app/routers/doc_types.py::create_doc_type",
            "backend/app/routers/doc_types.py::update_doc_type",
            "backend/app/routers/doc_types.py::confirm_doc_type",
            "backend/app/database.py::_migrate_canonical_types",
        ),
        coverage_gap=(
            "rule_service_import_router_startup_paths_have_no_flush_owner",
            "accounts_for_under_counting_only_when_the_legacy_table_is_consulted_off_the_upload_path",
        ),
    ),
    LegacyBranchEntry(
        key="normalizer_alias_sources_table",
        hit_class="constant_alias",
        reason_code=REASON_CODE_CONSTANT_ALIAS,
        file="backend/app/services/doc_normalizer.py",
        symbol="doc_type_alias_sources",
        anchor_text="sources.setdefault(value, C.ALIAS_TABLE_PROVENANCE)",
        anchor_test="value",
        anchor_arm="body",
        instrumented=True,
        producer="production",
        flush_owners=(),
        known_call_sites=(
            "backend/app/routers/tenant_audit.py::list_audit_logs",
        ),
        coverage_gap=(
            "only_doc_type_aliases_are_covered_field_aliases_read_unknown",
            "parity_report_is_ci_only_offline_no_runtime_caller",
            "none_of_the_callers_is_a_flush_owner",
        ),
    ),
    LegacyBranchEntry(
        key="normalizer_field_alias_table",
        hit_class="constant_alias",
        reason_code=REASON_CODE_CONSTANT_ALIAS,
        file="backend/app/services/doc_normalizer.py",
        symbol="resolve_field_aliases",
        anchor_text="aliases: dict = dict(C.FIELD_ALIASES.get(doc_type, {}))",
        anchor_test="",
        anchor_arm="",
        instrumented=True,
        producer="production",
        flush_owners=(),
        known_call_sites=(
            "backend/app/services/doc_normalizer.py::normalize_field",
            "backend/app/services/doc_normalizer.py::normalize_document_fields",
            "backend/app/services/doc_normalizer.py::_build_field_name_index",
        ),
        coverage_gap=(
            "only_internal_callers_none_of_them_is_a_flush_owner",
        ),
    ),
    # ========================================================================
    # ④ seed rule：全仓零生产消费者（唯一导入者是验收脚本）⇒ 如实登记"没插桩"
    # ========================================================================
    LegacyBranchEntry(
        key="seed_rule_table_unconsumed",
        hit_class="seed_rule",
        reason_code=REASON_CODE_SEED_RULE,
        file="backend/app/services/seed_rules.py",
        symbol="<module>",
        anchor_text="ALL_SEED_RULES: list[dict] = (",
        anchor_test="",
        anchor_arm="",
        instrumented=False,
        producer="none",
        flush_owners=(),
        known_call_sites=("acceptance_run.py::<module>",),
        coverage_gap=(
            "no_production_importer_at_all_seed_table_is_dead_in_production",
        ),
    ),
    # ========================================================================
    # ⑤ check_category dispatch：graph_builder_service.build_graph 的类别分派
    #    （普通结构化规则分支**不**计数：那不是 category-driven 分派）
    # ========================================================================
    LegacyBranchEntry(
        key="graph_build_dispatch_completeness_skipped",
        hit_class="check_category_dispatch",
        reason_code=REASON_CODE_CHECK_CATEGORY_DISPATCH,
        file="backend/app/services/graph_builder_service.py",
        symbol="build_graph",
        anchor_text=(
            'logger.warning("跳过齐套性规则（缺文件类型，整批必备语义待后续支持）: %s", rule.id)'
        ),
        anchor_test="rule.check_category == CHECK_COMPLETENESS and (not rule.doc_type)",
        anchor_arm="body",
        instrumented=True,
        producer="production",
        flush_owners=("backend/app/services/graph_builder_service.py::build_graph",),
        known_call_sites=("backend/app/services/graph_build_progress.py::_process_async_build",),
        coverage_gap=(
            "build_graph_failure_paths_do_not_flush_under_counts_hits",
        ),
    ),
    LegacyBranchEntry(
        key="graph_build_dispatch_stamp_skipped",
        hit_class="check_category_dispatch",
        reason_code=REASON_CODE_CHECK_CATEGORY_DISPATCH,
        file="backend/app/services/graph_builder_service.py",
        symbol="build_graph",
        anchor_text='logger.warning("跳过印章规则（缺文件类型）: %s", rule.id)',
        anchor_test="rule.check_category == CHECK_STAMP and (not rule.doc_type)",
        anchor_arm="body",
        instrumented=True,
        producer="production",
        flush_owners=("backend/app/services/graph_builder_service.py::build_graph",),
        known_call_sites=("backend/app/services/graph_build_progress.py::_process_async_build",),
        coverage_gap=(
            "build_graph_failure_paths_do_not_flush_under_counts_hits",
        ),
    ),
    LegacyBranchEntry(
        key="graph_build_dispatch_completeness",
        hit_class="check_category_dispatch",
        reason_code=REASON_CODE_CHECK_CATEGORY_DISPATCH,
        file="backend/app/services/graph_builder_service.py",
        symbol="build_graph",
        anchor_text="result = _convert_completeness_rule(rule, idx)",
        anchor_test="rule.check_category == CHECK_COMPLETENESS",
        anchor_arm="body",
        instrumented=True,
        producer="production",
        flush_owners=("backend/app/services/graph_builder_service.py::build_graph",),
        known_call_sites=("backend/app/services/graph_build_progress.py::_process_async_build",),
        coverage_gap=(
            "build_graph_failure_paths_do_not_flush_under_counts_hits",
        ),
    ),
    LegacyBranchEntry(
        key="graph_build_dispatch_stamp",
        hit_class="check_category_dispatch",
        reason_code=REASON_CODE_CHECK_CATEGORY_DISPATCH,
        file="backend/app/services/graph_builder_service.py",
        symbol="build_graph",
        anchor_text="result = _convert_stamp_rule(rule, idx)",
        anchor_test="rule.check_category == CHECK_STAMP",
        anchor_arm="body",
        instrumented=True,
        producer="production",
        flush_owners=("backend/app/services/graph_builder_service.py::build_graph",),
        known_call_sites=("backend/app/services/graph_build_progress.py::_process_async_build",),
        coverage_gap=(
            "build_graph_failure_paths_do_not_flush_under_counts_hits",
        ),
    ),
)

#: 白名单闭集（note 只认这些键；未登记键**不计数也不抛**，绝不伪造）。
KNOWN_KEYS: frozenset[str] = frozenset(entry.key for entry in LEGACY_BRANCH_INVENTORY)


class _Window:
    """一次 owner 运行内的采集窗口（只在当前上下文可见；无 I/O、无锁）。"""

    __slots__ = ("tenant_id", "scope_id", "refs", "counts")

    def __init__(
        self,
        tenant_id: uuid.UUID,
        scope_id: Optional[str],
        refs: Optional[Mapping[str, Any]],
    ) -> None:
        self.tenant_id = tenant_id
        self.scope_id = scope_id
        self.refs: dict[str, Any] = dict(refs or {})
        self.counts: dict[str, int] = {}


_WINDOW: ContextVar[Optional[_Window]] = ContextVar("legacy_branch_probe_window", default=None)


# ============ 采集 API ============
def begin(
    tenant_id: uuid.UUID,
    *,
    scope_id: Optional[str] = None,
    refs: Optional[Mapping[str, Any]] = None,
) -> None:
    """owner 入口**第一行**：开启采集窗口（覆盖同上下文里的旧窗口）。

    窗口携带租户与 scope：``note()`` 不带参数，租户归属只能来自窗口；
    ``flush(scope_id=...)`` 只消费**同 scope** 的窗口（防误消费别的运行）。
    """

    _WINDOW.set(_Window(tenant_id, scope_id, refs))


def note(key: str) -> None:
    """分支命中处调用（**裸语句**）：只做一次字典自增，无 I/O、无锁、无日志。

    - 没有活动窗口 ⇒ 直接丢弃（**fail-closed**：非 owner 路径不泄漏、不伪造）；
    - 未知键 ⇒ 不计数也不抛（绝不把"没登记"伪装成"有命中"）。
    """

    window = _WINDOW.get()
    if window is None or key not in KNOWN_KEYS:
        return
    counts = window.counts
    counts[key] = counts.get(key, 0) + 1


def current_scope() -> Optional[str]:
    """当前窗口的 scope（无窗口返回 None）。"""

    window = _WINDOW.get()
    return window.scope_id if window is not None else None


def active_counts() -> dict[str, int]:
    """当前窗口的命中计数快照（测试 / 排查用；无窗口返回空 dict）。"""

    window = _WINDOW.get()
    return dict(window.counts) if window is not None else {}


def reset() -> None:
    """丢弃当前窗口（不写任何事件；测试与线程收尾用）。"""

    _WINDOW.set(None)


def flush(
    db: Session,
    *,
    stage: str,
    scope_id: Optional[str] = None,
    refs: Optional[Mapping[str, Any]] = None,
) -> int:
    """owner 终点：把窗口折成指标事件并**清窗口**；**绝不抛、绝不 commit / rollback**。

    每次运行最多 7 次 ``db.add``：1 条心跳（``branch_probe_runs``）+ ≤6 条按原因码
    分组的命中事件（只写有命中的组）。事件只 ``db.add``，跟随调用方事务提交
    ⇒ 与业务写入**同生共死**，不可能出现"业务成了、命中丢了"的假零命中。

    - 无窗口 / 租户为空 / stage 不在闭集 ⇒ 写 0 条（不伪造心跳）；
    - ``scope_id`` 与窗口不一致 ⇒ 写 0 条且**不动窗口**（同 scope 幂等、防误消费）；
    - 任何异常只 warning 并返回已写条数：**绝不影响主流程**。
    """

    window = _WINDOW.get()
    if window is None:
        return 0
    if scope_id is not None and window.scope_id is not None and scope_id != window.scope_id:
        return 0
    try:
        return _write_events(db, window, stage=stage, refs=refs)
    except Exception:  # pragma: no cover - 观测设施绝不影响主流程
        logger.warning("历史分支探针 flush 失败（不影响主流程）", exc_info=True)
        return 0
    finally:
        _WINDOW.set(None)


def _write_events(
    db: Session,
    window: _Window,
    *,
    stage: str,
    refs: Optional[Mapping[str, Any]],
) -> int:
    """把窗口写成一串事件；返回**实际新增**的事件条数（Kill switch 关闭时为 0）。"""

    if window.tenant_id is None or stage not in STAGES:
        return 0
    merged: dict[str, Any] = dict(window.refs)
    if refs:
        merged.update(refs)

    written = 0
    heartbeat = record_event(
        db,
        tenant_id=window.tenant_id,
        stage=stage,
        event_type=EVENT_TYPE_LEGACY_BRANCH,
        counts={HEARTBEAT_COUNT_KEY: 1},
        refs=merged,
    )
    written += 1 if heartbeat is not None else 0

    for reason_code in REASON_CODES:
        bucket = {
            entry.key: window.counts[entry.key]
            for entry in LEGACY_BRANCH_INVENTORY
            if entry.reason_code == reason_code and window.counts.get(entry.key)
        }
        if not bucket:
            continue
        event = record_event(
            db,
            tenant_id=window.tenant_id,
            stage=stage,
            event_type=EVENT_TYPE_LEGACY_BRANCH,
            reason_code=reason_code,
            counts=bucket,
            refs=merged,
        )
        written += 1 if event is not None else 0
    return written


# ============ 退出判据（只读） ============
def _counts_of(row: RefactorMetricEvent) -> dict:
    value = row.counts
    return value if isinstance(value, dict) else {}


def zero_hit_report(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
    entries: Optional[Iterable[LegacyBranchEntry]] = None,
) -> dict:
    """**只读**：回答"零命中 / 没插桩 / 没流量"，直接服务 E8.4 的删除判据。

    删除判据（逐键）：``instrumented`` ∧ ``coverage_complete`` ∧ ``probe_runs > 0``
    ∧ ``hits == 0`` ∧ ``events == 0``。任何一项不满足都有**具名**阻塞原因：

    - ``not_instrumented``：没插桩（清单登记为未观测 ⇒ 不可删）；
    - ``coverage_incomplete``：有已知未覆盖调用点 ⇒ 命中会被**低估**（不可删）；
    - ``no_traffic``：窗口内**一次 owner 运行都没有**（``probe_runs == 0``）⇒
      "没有事件"不等于"零命中"（不可删）；
    - ``hit``：确有命中（不可删）。

    ``hits`` = 该键累计命中次数；``events`` = **带上该键**的事件条数（即"按响该键的
    运行数"，恒 ≤ ``hits``）。两者同时为 0 才说明"这个分支真的没被走过"。

    ``entries`` 允许传入自定义清单（默认用 ``LEGACY_BRANCH_INVENTORY``），
    使三分语义可被**机械**取证（含"未插桩 / 覆盖不全"两类静态场景）。
    """

    inventory = tuple(LEGACY_BRANCH_INVENTORY if entries is None else entries)
    stmt = select(RefactorMetricEvent).where(
        RefactorMetricEvent.tenant_id == tenant_id,
        RefactorMetricEvent.event_type == EVENT_TYPE_LEGACY_BRANCH,
    )
    if since is not None:
        stmt = stmt.where(RefactorMetricEvent.created_at >= since)
    if until is not None:
        stmt = stmt.where(RefactorMetricEvent.created_at <= until)
    rows = list(db.execute(stmt.order_by(RefactorMetricEvent.created_at)).scalars().all())

    probe_runs = sum(
        int(_counts_of(row).get(HEARTBEAT_COUNT_KEY, 0) or 0)
        for row in rows
        if row.reason_code is None
    )
    heartbeats = sum(1 for row in rows if row.reason_code is None)

    keys: list[dict] = []
    for entry in inventory:
        class_rows = [row for row in rows if row.reason_code == entry.reason_code]
        attributed = [row for row in class_rows if entry.key in _counts_of(row)]
        hits = sum(int(_counts_of(row).get(entry.key, 0) or 0) for row in attributed)
        events = len(attributed)

        if not entry.instrumented:
            blocked: Optional[str] = "not_instrumented"
        elif not entry.coverage_complete:
            blocked = "coverage_incomplete"
        elif probe_runs <= 0:
            blocked = "no_traffic"
        elif hits > 0 or events > 0:
            blocked = "hit"
        else:
            blocked = None

        keys.append(
            {
                "key": entry.key,
                "hit_class": entry.hit_class,
                "reason_code": entry.reason_code,
                "file": entry.file,
                "symbol": entry.symbol,
                "instrumented": entry.instrumented,
                "producer": entry.producer,
                "coverage_complete": entry.coverage_complete,
                "coverage_gap": list(entry.coverage_gap),
                "flush_owners": list(entry.flush_owners),
                "known_call_sites": list(entry.known_call_sites),
                "hits": hits,
                "events": events,
                "deletable": blocked is None,
                "blocked_reason": blocked,
                "owner_task": entry.owner_task,
            }
        )

    instrumented_keys = [item["key"] for item in keys if item["instrumented"]]
    gaps = [item["key"] for item in keys if item["coverage_gap"]]
    return {
        "schema": 1,
        "event_type": EVENT_TYPE_LEGACY_BRANCH,
        "tenant_id": str(tenant_id),
        "since": since.isoformat() if since is not None else None,
        "until": until.isoformat() if until is not None else None,
        "probe_runs": probe_runs,
        "heartbeat_events": heartbeats,
        "heartbeat_seen": probe_runs > 0,
        "event_rows": len(rows),
        "instrumented_keys": instrumented_keys,
        "uninstrumented_keys": [item["key"] for item in keys if not item["instrumented"]],
        "coverage_gap_keys": gaps,
        # 非空前提：**一个键都没插桩**时不许把"覆盖完整"判成真（空集合上的 all 是恒真）。
        "coverage_complete": bool(instrumented_keys)
        and all(item["coverage_complete"] for item in keys if item["instrumented"]),
        "hit_keys": [item["key"] for item in keys if item["hits"] or item["events"]],
        "deletable_keys": [item["key"] for item in keys if item["deletable"]],
        "blocked_counts": {
            reason: sum(1 for item in keys if item["blocked_reason"] == reason)
            for reason in ("not_instrumented", "coverage_incomplete", "no_traffic", "hit")
        },
        "keys": keys,
    }
