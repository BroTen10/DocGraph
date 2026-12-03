"""系统设置服务（批次 11 + Task E0.3）。

提供：
- 提示词模板的查看/修改（默认值见 prompt_templates.PROMPT_TEMPLATES）
- 少量运行参数的查看/修改（容差、阈值、开关等，默认值见 config/常量）
- 四态 Feature Flag（off / shadow / canary / on）与**不可变运行快照**（Task E0.3）
- LLM 自动优化提示词（返回建议，不直接落库，由前端确认后应用）

原则：DB 有值用 DB，无值回退内置默认；重置 = 删除该 key 的记录。

Task E0.3 的定位（docs/DocGraph智能规则与证据架构重构-开发任务拆解.md §1.3）：
本模块只提供"**运行开关 + 通用元数据**"——十个 V2 入口的四态模式、横切配置
（Kill Switch / canary 比例 / 租户与规则集 allowlist / 写入端全量闸门）与解析快照。
这里没有任何客户、单据、规则或场景专用分支，也没有业务关键词/别名表：
开关只回答"这条链路这次跑不跑、以哪种形态跑"，业务语义留在各自的领域服务里。

快照语义（任务启动时捕获，运行中不得漂移）：
- ``get_pipeline_flags`` **一次读取**（单条 select），生成 frozen 快照；
  调用方把 ``to_json()`` 写进任务的 feature_flags_snapshot 列即可复现当次配置；
- 读端一律 fail-closed：DB 异常 / 无会话 → 全 off，绝不抛、不 rollback（会话归调用方）。
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings as app_settings
from ..constants import (
    ALL_DOC_TYPES,
    DOC_TYPE_ALIASES,
    DOC_FX_CLAIM,
    DOC_OTHER,
    DOC_PAY_APPLICATION,
    FIELD_ALIASES,
    FIELD_TEMPLATES,
    OPTIONAL_DOC_TYPES,
    REQUIRED_DOC_TYPES,
    STAMP_REQUIREMENTS,
)
from ..llm_client import LLMError, get_llm_client
from ..models import DocumentType, SystemSetting
from ..prompt_templates import PROMPT_META, PROMPT_TEMPLATES, get_prompt_default
from . import audit_service

logger = logging.getLogger(__name__)


# ============ 四态 Feature Flag 元数据（Task E0.3，计划书 §1.3） ============
# off → shadow → canary → on 是**唯一**的模式取值域；effective 只会是 off/shadow/on
# （canary 是声明态，解析后落到 on 或 off，见 _resolve_flag）。
MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_CANARY = "canary"
MODE_ON = "on"
MODE_VALUES: tuple[str, ...] = (MODE_OFF, MODE_SHADOW, MODE_CANARY, MODE_ON)

# 前端按 kind 通用渲染：options 顺序固定 off/shadow/canary/on，hint 说明该档位副作用
MODE_OPTIONS: tuple[dict[str, str], ...] = (
    {
        "value": MODE_OFF,
        "label": "off（关闭）",
        "hint": "只运行旧链路，新链路完全不执行。",
    },
    {
        "value": MODE_SHADOW,
        "label": "shadow（影子）",
        "hint": "新链路只写影子数据，对正式规则、图谱、审查结果与人工队列零副作用。",
    },
    {
        "value": MODE_CANARY,
        "label": "canary（灰度）",
        "hint": "按租户稳定哈希命中比例读取新结果，命中者用新链路，未命中者仍用旧链路；写入 canary 需先打开「允许进入生效阶段」。",
    },
    {
        "value": MODE_ON,
        "label": "on（全量）",
        "hint": "新路径为默认；旧路径只保留 Kill Switch，达到退役条件后删除。",
    },
)

EXPERIMENTAL_GROUP = "实验特性"

#: 投影开关的 key（E3.4 / Q8 的第二道门禁只作用于它；仍是同一个 mode 键，**不新增**）。
PROJECTION_MODE_KEY: str = "graph.projection_v2_mode"

# 十个 V2 入口：E1–E7 的每条新链路都必须挂在这十个开关之一上
MODE_KEYS: tuple[str, ...] = (
    "rules.lifecycle_v2_mode",
    "rules.parser_v2_mode",
    "rules.publish_v2_mode",
    PROJECTION_MODE_KEY,
    "review.version_pinned_mode",
    "evidence.v2_mode",
    "review.evidence_plan_v2_mode",
    "review.evidence_bundle_v2_mode",
    "exceptions.inbox_v2_mode",
    "learning.knowledge_promotion_v2_mode",
)

RULE_SET_ALLOWLIST_SUFFIX = ".rule_set_allowlist"
RULE_SET_ALLOWLIST_KEYS: tuple[str, ...] = tuple(
    f"{key}{RULE_SET_ALLOWLIST_SUFFIX}" for key in MODE_KEYS
)

KILL_SWITCH_KEY = "pipeline.kill_switch"
CANARY_PERCENT_KEY = "pipeline.canary_percent"
TENANT_ALLOWLIST_KEY = "pipeline.tenant_allowlist"
ALLOW_FULL_ON_KEY = "pipeline.allow_full_on"

# 一次读取的全部 key（十个开关 + 十个规则集名单 + 四个横切配置）
PIPELINE_FLAG_KEYS: tuple[str, ...] = (
    *MODE_KEYS,
    KILL_SWITCH_KEY,
    CANARY_PERCENT_KEY,
    TENANT_ALLOWLIST_KEY,
    ALLOW_FULL_ON_KEY,
    *RULE_SET_ALLOWLIST_KEYS,
)

# E0.3 新增的标量 key：非法值必须显式拒收（旧 key 的清洗语义不动）
PIPELINE_SCALAR_KEYS: frozenset[str] = frozenset(
    {KILL_SWITCH_KEY, CANARY_PERCENT_KEY, ALLOW_FULL_ON_KEY}
)

# Shadow 硬约束的统一措辞：十个开关共用，避免某个开关漏写副作用边界
_SHADOW_GUARANTEE = (
    "影子运行只写影子数据，对正式规则/图谱/审查结果/人工队列零副作用"
)


def _mode_description(*, off: str, shadow: str, canary: str, on: str, compat: str) -> str:
    """拼装四态说明：每一档都要讲清行为，并显式给出关闭后的兼容路径。"""
    return (
        f"off：{off}；"
        f"shadow：{shadow}（{_SHADOW_GUARANTEE}）；"
        f"canary：{canary}；"
        f"on：{on}。"
        f"关闭后的兼容路径：{compat}。"
    )


def _mode_knob(
    *,
    key: str,
    label: str,
    off: str,
    shadow: str,
    canary: str,
    on: str,
    compat: str,
    retire: str,
) -> dict:
    return {
        "label": label,
        "group": EXPERIMENTAL_GROUP,
        "description": _mode_description(
            off=off, shadow=shadow, canary=canary, on=on, compat=compat
        ),
        "kind": "mode",
        "default": MODE_OFF,
        "options": MODE_OPTIONS,
        "risk": "high",
        "scope_allowlist_key": f"{key}{RULE_SET_ALLOWLIST_SUFFIX}",
        "retire_condition": retire,
    }


def _list_knob(*, key: str, label: str, item_kind: str, empty_means: str) -> dict:
    return {
        "label": label,
        "group": EXPERIMENTAL_GROUP,
        "description": (
            f"{'租户' if item_kind == 'tenant_id' else '规则集'} UUID 名单（逗号/换行分隔的字符串也可）。"
            f"留空表示{empty_means}；非空时名单外的对象一律解析为 off，"
            "名单内对象跳过 canary 哈希骰子直接生效（shadow 档仍只给 shadow）。"
        ),
        "kind": "list",
        "default": [],
        "item_kind": item_kind,
        "empty_means": empty_means,
        "risk": "high",
    }


_RETIRE_SUFFIX = "连续两个发布周期无阻断缺陷后，删除该开关与旧链路。"

# 十个模式开关（描述对应 E1–E7 的验收内容）
MODE_KNOBS: dict[str, dict] = {
    "rules.lifecycle_v2_mode": _mode_knob(
        key="rules.lifecycle_v2_mode",
        label="规则生命周期 V2（候选 / Finding / 不可变发布）",
        off="规则导入仍走旧的可变 Rule 直写链路",
        shadow="同一次导入额外写 SourceArtifact / CompilationRun / Candidate / Finding 影子记录，但 live Rule 与 active_version_id 一个字节都不改",
        canary="命中的规则集改以「候选 → 不可变发布版本」为正式事实源",
        on="新链路为默认，旧直写路径只保留 Kill Switch",
        compat="旧 Rule 表与旧导入流程原样保留，可整体回退",
        retire="E1 验收（候选/发布版本可存储、可回放）通过且" + _RETIRE_SUFFIX,
    ),
    "rules.parser_v2_mode": _mode_knob(
        key="rules.parser_v2_mode",
        label="多轮 Rule Compiler V2（解析 → 原子拆分 → 质疑 → 自修复）",
        off="规则解析仍走旧单轮解析提示词与 skill 校验",
        shadow="影子跑多轮编译并只写影子候选与 Finding，正式规则仍由旧链路产出",
        canary="命中租户/规则集的导入以 V2 候选为正式结果",
        on="多轮编译为默认解析路径，旧解析只保留 Kill Switch",
        compat="旧解析链路与 skill 校验保留，随时可切回",
        retire="E2 验收（自然语言 → 候选 + Finding，来源覆盖门通过）通过且" + _RETIRE_SUFFIX,
    ),
    "rules.publish_v2_mode": _mode_knob(
        key="rules.publish_v2_mode",
        label="原子发布 RuleSetVersion",
        off="规则发布仍沿用旧的规则快照写入",
        shadow="影子构建发布计划与版本记录，不改变审查任务实际使用的快照",
        canary="命中范围的审查任务改用原子发布的 RuleSetVersion",
        on="原子发布为默认，旧快照发布只保留 Kill Switch",
        compat="旧快照发布路径保留，审查任务仍可读旧快照",
        retire="E2.7 验收（原子发布 + 版本 API）通过且" + _RETIRE_SUFFIX,
    ),
    "graph.projection_v2_mode": _mode_knob(
        key="graph.projection_v2_mode",
        label="版本化图谱投影",
        off="图谱仍直接写正式 Neo4j 图谱",
        shadow="影子投影到独立命名空间，只写影子图谱，正式图谱零改动",
        canary="命中范围从 RuleSetVersion 重建并使用版本化图谱",
        on="版本化投影为默认，正式图谱由发布版本驱动",
        compat="旧图谱构建与读取路径保留，可回退到直接写正式图谱",
        retire="E3.2 验收（版本化投影可重建、可对比）通过且" + _RETIRE_SUFFIX,
    ),
    "review.version_pinned_mode": _mode_knob(
        key="review.version_pinned_mode",
        label="审查任务固定 RuleSetVersion",
        off="审查任务仍按旧的可变规则读取",
        shadow="任务额外记录本次固定版本，但判定仍走旧路径",
        canary="命中任务的判定固定使用启动时版本，运行中改规则不影响已启动任务",
        on="版本固定为默认，审查结果与规则/图谱同版本",
        compat="旧规则读取路径保留，未固定版本的任务行为不变",
        retire="E3.3 验收（ReviewTask 固定 RuleSetVersion）通过且" + _RETIRE_SUFFIX,
    ),
    "evidence.v2_mode": _mode_knob(
        key="evidence.v2_mode",
        label="无损证据层（页面 / span / fact）",
        off="仍使用旧 OCR 字段与旧证据形态",
        shadow="影子写页面、span、fact 与 OCR Run，旧 OCR 字段与既有证据不改",
        canary="命中范围的判定与展示读取 V2 证据层",
        on="V2 证据层为默认，旧字段只保留兼容读取",
        compat="旧 OCR 字段与证据读取保留，历史任务仍可复现",
        retire="E4 验收（页面/span/run 可追溯）通过且" + _RETIRE_SUFFIX,
    ),
    "review.evidence_plan_v2_mode": _mode_knob(
        key="review.evidence_plan_v2_mode",
        label="规则驱动证据规划与定向重读",
        off="仍按固定字段清单抽取证据",
        shadow="影子生成 ExtractionPlan 与重读记录，不触发正式重读、不改判定输入",
        canary="命中范围的缺字段会触发定向检索与重读",
        on="证据规划为默认，缺字段先按计划补证据再判",
        compat="旧字段清单抽取路径保留，可回退到不重读",
        retire="E5.1/E5.2 验收（ExtractionPlan + 定向重读闭环）通过且" + _RETIRE_SUFFIX,
    ),
    "review.evidence_bundle_v2_mode": _mode_knob(
        key="review.evidence_bundle_v2_mode",
        label="判定引用不可变 span / fact",
        off="判定证据仍用旧证据包",
        shadow="影子构建 V2 证据包与 citation，判定输入仍是旧证据包",
        canary="命中范围用 V2 证据包送判，结论引用不可变证据",
        on="V2 证据包为默认，结论引用必须可回溯到 span/fact",
        compat="旧证据包保留，判定链路可整体回退",
        retire="E5.3 验收（不可变 citation）通过且" + _RETIRE_SUFFIX,
    ),
    "exceptions.inbox_v2_mode": _mode_knob(
        key="exceptions.inbox_v2_mode",
        label="统一例外收件箱",
        off="人工队列仍走旧的问题列表",
        shadow="影子投影统一例外工作项，不写入人工队列、不发用户通知",
        canary="命中范围的人工入口读统一收件箱",
        on="统一例外收件箱为默认人工入口",
        compat="旧人工队列与通知保留，可回退",
        retire="E6.1 验收（统一例外工作项投影）通过且" + _RETIRE_SUFFIX,
    ),
    "learning.knowledge_promotion_v2_mode": _mode_knob(
        key="learning.knowledge_promotion_v2_mode",
        label="修正知识评测与晋升",
        off="人工修正仍只进旧修正账本，不自动晋升",
        shadow="影子跑聚类与评测，只写影子候选，不改别名、绑定与任何知识资产",
        canary="命中范围的修正候选可按评测结果晋升",
        on="修正知识的评测与晋升为默认闭环",
        compat="旧修正账本与人工晋升入口保留",
        retire="E7 验收（修正可聚类、验证、晋升、监测）通过且" + _RETIRE_SUFFIX,
    ),
}

RULE_SET_ALLOWLIST_KNOBS: dict[str, dict] = {
    f"{key}{RULE_SET_ALLOWLIST_SUFFIX}": _list_knob(
        key=f"{key}{RULE_SET_ALLOWLIST_SUFFIX}",
        label=f"规则集白名单 · {MODE_KNOBS[key]['label']}",
        item_kind="rule_set_id",
        empty_means="不限制规则集",
    )
    for key in MODE_KEYS
}

PIPELINE_KNOBS: dict[str, dict] = {
    KILL_SWITCH_KEY: {
        "label": "全链路 Kill Switch",
        "group": EXPERIMENTAL_GROUP,
        "description": (
            "开启后十个实验开关一律解析为 off（最高优先级，压过 allowlist 与 canary），"
            "影子运行也一并停止。用于线上异常时一键回到旧链路。"
        ),
        "kind": "boolean",
        "default": False,
        "risk": "high",
    },
    CANARY_PERCENT_KEY: {
        "label": "灰度命中比例（%）",
        "group": EXPERIMENTAL_GROUP,
        "description": (
            "canary 档的稳定哈希命中比例。按租户 UUID 哈希取桶（与规则集无关），"
            "同一租户的十个开关同进同出。受 pipeline.allow_full_on 闸门约束："
            "闸门关闭时写入 >0 会被拒收；越界或非法值在读端一律按 0 处理（fail-closed）。"
        ),
        "kind": "number",
        "default": 0.0,
        "min": 0,
        "max": 100,
        "step": 5,
        "unit": "%",
        "risk": "high",
    },
    TENANT_ALLOWLIST_KEY: _list_knob(
        key=TENANT_ALLOWLIST_KEY,
        label="租户白名单（参与实验链路）",
        item_kind="tenant_id",
        empty_means="不限制租户",
    ),
    ALLOW_FULL_ON_KEY: {
        "label": "允许进入生效阶段（canary / on）",
        "group": EXPERIMENTAL_GROUP,
        "description": (
            "写入端闸门：为 false（默认）时最多只能停在 shadow——拒收 mode=canary、"
            "mode=on 以及 pipeline.canary_percent>0 的写入；为 true 后才允许进入"
            "会真实生效的阶段（canary / on）。闸门只认落库值，同一次请求里先放开再写"
            "canary/on 也会被拒。"
        ),
        "kind": "boolean",
        "default": False,
        "risk": "high",
    },
}


# ============ 运行参数（非提示词）默认值与元信息 ============
KNOBS: dict[str, dict] = {
    "llm.confidence_threshold": {
        "label": "规则解析自动确认阈值",
        "group": "运行参数",
        "description": "LLM 解析规则的置信度 ≥ 该阈值时自动确认（否则进入人工确认）。",
        "kind": "number",
        "default": float(app_settings.llm_confidence_threshold),
        "min": 0,
        "max": 1,
        "step": 0.05,
    },
    "review.amount_tolerance_percent": {
        "label": "金额容差（%）",
        "group": "运行参数",
        "description": "旧版审查逻辑的全局金额容差百分比（规则自带容差优先）。",
        "kind": "number",
        "default": float(app_settings.amount_tolerance_percent),
        "min": 0,
        "max": 100,
        "step": 0.5,
        "unit": "%",
    },
    "review.allow_same_day_receive_pay": {
        "label": "允许收付同日",
        "group": "运行参数",
        "description": "旧版时间逻辑：收款与付款同日是否视为合规（规则自带容差优先）。",
        "kind": "boolean",
        "default": bool(app_settings.allow_same_day_receive_pay),
    },
    "review.judge_enabled": {
        "label": "统一判定（证据包 + 大模型判定 + 机器验证）",
        "group": "运行参数",
        "description": "开启（默认）：每条规则的结论由大模型在证据包上判定，判定必须带引用与比较声明，由 Python 验证门逐条核对/重算；验证不通过则带原因重试一次，仍不通过交人工。关闭则只保留确定性引擎结论。",
        "kind": "boolean",
        "default": True,
    },
    "review.judge_override_deterministic": {
        "label": "统一判定可覆盖确定性结论",
        "group": "运行参数",
        "description": "开启（默认）：确定性引擎的结论也送大模型复核，验证通过的判定可以覆盖引擎结论（覆盖原因写入结果证据链，字段名 judge_override）。关闭：只判定引擎未结案（无法核验）的条目。",
        "kind": "boolean",
        "default": True,
    },
    "review.version_pinned_require_version": {
        "label": "审查任务必须有可固定版本（严格档）",
        "group": "运行参数",
        "description": (
            "配合「审查任务固定 RuleSetVersion」（review.version_pinned_mode）使用。"
            "开启：规则集没有 active published 版本、或显式指定的版本事实缺失时，"
            "启动审查直接拒绝（409），绝不静默退回当前规则；"
            "关闭（默认）：不拒绝启动，但任务显式标 legacy_version_mode=true 并记录原因码，"
            "避免开关一开就打断全部存量合同。"
        ),
        "kind": "boolean",
        "default": False,
    },
    "review.binding_promote_threshold": {
        "label": "字段绑定自动升级阈值",
        "group": "运行参数",
        "description": "同一「规则字段名 ↔ 单据字段名」绑定被验证通过的次数达到该阈值后，自动升级为该文档类型的别名（写入文档类型配置），下次遇到同种说法无需再靠模型现场发现。存在冲突的绑定不自动升级。",
        "kind": "number",
        "default": 3,
        "min": 1,
        "max": 100,
        "step": 1,
    },
    "rules.auto_confirm_new_check_intents": {
        "label": "规则导入新检查项自动确认",
        "group": "运行参数",
        "description": "关闭（默认）：规则导入发现的检查项登记为「待确认」，人工确认后才参与规则矩阵分列与执行分派；开启则直接生效。",
        "kind": "boolean",
        "default": False,
    },
    "rules.auto_confirm_new_types": {
        "label": "规则导入新类型自动激活",
        "group": "运行参数",
        "description": "关闭（默认）：规则导入发现的新文档类型注册为 pending_review，人工确认后才可用；开启则直接 active。",
        "kind": "boolean",
        "default": False,
    },
    # ===== Task E2.3：规则编译器（两个 KNOB **参与编译配置哈希**，改动即换幂等键）=====
    "rules.compiler_min_confidence": {
        "label": "编译候选最低置信度",
        "group": "规则编译",
        "description": (
            "综合 critic 一致度、校验通过率、来源覆盖与稳定性得到的校准置信度低于该阈值时，"
            "候选升级为 escalated（原因码 low_confidence）并生成阻塞 Finding，交人工处理；"
            "绝不因为降低该值而跳过 critic 判定（critic 不可用时置信度硬上限 0.60）。"
            "改该值会改变编译配置哈希，因此不会命中旧配置编译出的缓存运行。"
        ),
        "kind": "number",
        "default": 0.70,
        "min": 0,
        "max": 1,
        "step": 0.05,
    },
    "rules.compiler_repair_max_rounds": {
        "label": "编译自修复最大轮数",
        "group": "规则编译",
        "description": (
            "校验失败的候选最多携带错误码自动修复几轮（0 = 不修复，直接升级人工）。"
            "停止判据：收敛 / 无进展 / 回环 / 预算耗尽 / 修复调用失败，任一命中即停并生成 Finding。"
            "改该值会改变编译配置哈希，因此不会命中旧预算编译出的缓存运行。"
        ),
        "kind": "number",
        "default": 2,
        "min": 0,
        "max": 5,
        "step": 1,
    },
    # ===== Task E2.5：语义去重（两个 KNOB **参与编译配置哈希**，改动即换幂等键）=====
    "rules.dedup_max_candidate_pairs": {
        "label": "语义去重候选对预算",
        "group": "规则编译",
        "description": (
            "一次编译里最多裁决多少对候选规则（倒排桶内配对后按层优先级与词面分排序取前 N）。"
            "超出即**结构化上报**：stage 行 payload 记 pairs_truncated / truncated_layers，"
            "并产出一条 run 级阻塞 Finding（dedup_incomplete），发布门据此拒绝发布——"
            "绝不静默截断，也绝不把「没看见」当成「不重复/不冲突」。"
            "改该值会改变编译配置哈希，因此不会命中旧预算编译出的缓存运行。"
        ),
        "kind": "number",
        "default": 600,
        "min": 50,
        "max": 5000,
        "step": 50,
    },
    "rules.dedup_pairs_per_call": {
        "label": "语义去重单批裁决对数",
        "group": "规则编译",
        "description": (
            "一次 LLM 调用裁决多少对候选（只影响页数与调用次数，不影响**裁决完整性**："
            "分页按 (层优先级, 词面分, pair_id) 稳定切分，同一对只出现在一页）。"
            "改该值会改变编译配置哈希，因此不会命中旧配置编译出的缓存运行。"
        ),
        "kind": "number",
        "default": 12,
        "min": 4,
        "max": 40,
        "step": 1,
    },
    # ===== Task E2.6：本体自动解析（四个 KNOB **参与编译配置哈希**，改动即换幂等键）=====
    "ontology.auto_match_threshold": {
        "label": "本体自动匹配阈值",
        "group": "规则编译",
        "description": (
            "召回得分 ≥ 该值、依据非 partial（或别名短路）、与第二名差距达标、目标为 active "
            "且无冲突时，才把观察到的叫法**自动**映射到既有概念并沉淀别名（写入既有注册表）。"
            "低于该值的歧义带交 LLM 裁决，判不了一律生成阻塞 Finding，绝不自作主张。"
            "改该值会改变编译配置哈希，因此不会命中旧阈值解析出的缓存运行。"
        ),
        "kind": "number",
        "default": 0.86,
        "min": 0,
        "max": 1,
        "step": 0.01,
    },
    "ontology.recall_floor": {
        "label": "本体召回下限",
        "group": "规则编译",
        "description": (
            "低于该得分的候选概念不进入候选清单（视为「不像」）。介于下限与自动匹配阈值之间"
            "属**歧义带**：整批一次 LLM 调用裁决；零歧义时零 LLM 调用。"
            "改该值会改变编译配置哈希。"
        ),
        "kind": "number",
        "default": 0.55,
        "min": 0,
        "max": 1,
        "step": 0.01,
    },
    "ontology.recall_top_k": {
        "label": "本体召回候选数上限",
        "group": "规则编译",
        "description": (
            "每个观察项最多保留多少个候选概念（按得分降序、同分按规范名稳定排序）。"
            "候选清单进 stage 载荷与 Finding 影响域，供人工/LLM 看「为什么不是别的」。"
            "改该值会改变编译配置哈希。"
        ),
        "kind": "number",
        "default": 5,
        "min": 1,
        "max": 20,
        "step": 1,
    },
    "ontology.promote_after_observations": {
        "label": "本体 provisional 晋升观测数",
        "group": "规则编译",
        "description": (
            "新概念先记 provisional（不阻塞编译）；同一 ref 被观察到该次数，且来自至少两个"
            "独立来源后晋升为 active。高风险执行前仍由发布门按 provisional 状态拦截（E2.7 接线）。"
            "改该值会改变编译配置哈希。"
        ),
        "kind": "number",
        "default": 3,
        "min": 1,
        "max": 100,
        "step": 1,
    },
    # ===== Task E4.3：基础 OCR 覆盖与质量门（四个阈值，**不进幂等键**）=====
    "evidence.quality_coverage_ratio": {
        "label": "页文本覆盖率下限（相对同文档中位数）",
        "group": "证据质量门",
        "description": (
            "页覆盖率 = span 包围盒并集面积 / 页面积。低于**同文档其它页覆盖率中位数**的"
            "该倍数时产出一条 text_coverage_gap（warning）。判据是相对量：单页文档、"
            "几何未知页（如 DOCX 无横向几何）直接跳过，绝不拿绝对值硬套。"
            "只影响事后纯函数重算，不参与任何幂等键。"
        ),
        "kind": "number",
        "default": 0.25,
        "min": 0,
        "max": 1,
        "step": 0.05,
    },
    "evidence.quality_low_conf_span_ratio": {
        "label": "低置信 span 占比阈值",
        "group": "证据质量门",
        "description": (
            "一页里置信度低于 0.5 的 span 占**有置信度** span 的比例达到该值时产出"
            " low_confidence_region（warning，还需同时满足最小条数）。置信度全为 NULL 的页"
            "不参与统计（不知道就不判，绝不伪造低置信）。不参与任何幂等键。"
        ),
        "kind": "number",
        "default": 0.30,
        "min": 0,
        "max": 1,
        "step": 0.05,
    },
    "evidence.quality_low_conf_span_min": {
        "label": "低置信 span 最小条数",
        "group": "证据质量门",
        "description": (
            "低置信 span 少于一页内该条数时不报（避免一两条噪声触发告警）。"
            "与占比阈值**同时**满足才产出 low_confidence_region。不参与任何幂等键。"
        ),
        "kind": "number",
        "default": 3,
        "min": 1,
        "max": 10000,
        "step": 1,
    },
    "evidence.quality_token_gap_min": {
        "label": "关键 token 无覆盖最小条数",
        "group": "证据质量门",
        "description": (
            "本地 OCR 在 raster / embedded_image 页上抽出的关键 token（日期、带小数/千分位/"
            "币种邻接/百分号的数字、币种）中，VLM 原文与该页字段原文都没有覆盖的条数达到该值"
            "时产出一条 token_coverage_gap（warning）⇒ 决策强制 awaiting_evidence，"
            "**绝不**报 ready（目标是发现「本地 OCR 看到了、VLM 与字段都没返回」）。"
            "不参与任何幂等键。"
        ),
        "kind": "number",
        "default": 1,
        "min": 1,
        "max": 10000,
        "step": 1,
    },
    # ===== Task E0.3：实验特性（十个四态开关 + 横切配置 + 规则集名单） =====
    **MODE_KNOBS,
    **PIPELINE_KNOBS,
    **RULE_SET_ALLOWLIST_KNOBS,
}

# get_all_settings 的元数据透传白名单：只做展示，不入 DB，旧 key 没有这些字段就不输出
SETTINGS_META_FIELDS: tuple[str, ...] = (
    "options",
    "item_kind",
    "empty_means",
    "min",
    "max",
    "step",
    "unit",
    "risk",
    "scope_allowlist_key",
    "retire_condition",
)


def _meta(key: str) -> dict:
    if key in PROMPT_META:
        m = dict(PROMPT_META[key])
        m.setdefault("kind", "text")
        m.setdefault("default", get_prompt_default(key))
        return m
    if key in KNOBS:
        return dict(KNOBS[key])
    return {"label": key, "group": "其他", "description": "", "kind": "text", "default": None}


def get_setting(
    db: Optional[Session],
    tenant_id: uuid.UUID,
    key: str,
    default: Any = None,
) -> Any:
    """读取当前租户的单条设置；无覆盖值回退代码默认值。"""
    if db is not None:
        if tenant_id is None:
            raise ValueError("读取系统设置时必须提供 tenant_id")
        row = db.execute(
            select(SystemSetting).where(
                SystemSetting.tenant_id == tenant_id,
                SystemSetting.key == key,
            )
        ).scalar_one_or_none()
        if row is not None:
            return row.value
    meta = _meta(key)
    if default is not None:
        return default
    return meta.get("default")


def get_prompt(
    db: Optional[Session],
    tenant_id: uuid.UUID,
    key: str,
) -> str:
    """读取当前租户的提示词模板（租户覆盖或内置默认）。"""
    val = get_setting(db, tenant_id, key)
    return str(val) if val is not None else get_prompt_default(key)


def _default_view(value: Any) -> Any:
    """默认值的展示副本：list/dict 类默认值不能把元数据对象本身暴露给调用方。"""
    if isinstance(value, (list, dict)):
        return copy.deepcopy(value)
    return value


def get_all_settings(db: Session, tenant_id: uuid.UUID) -> list[dict]:
    """返回当前租户的全部生效设置（内置默认 + 租户覆盖）。

    kind 取值域：text / number / boolean（旧）+ mode / list（E0.3 新增）。
    options / min / max / step / unit / risk / scope_allowlist_key / retire_condition
    等是**代码内元数据**，只在存在时输出，供前端通用渲染，不入 DB。
    """
    rows = {
        r.key: r
        for r in db.execute(
            select(SystemSetting).where(SystemSetting.tenant_id == tenant_id)
        ).scalars()
    }
    keys = sorted(set(PROMPT_TEMPLATES) | set(KNOBS))
    out: list[dict] = []
    for key in keys:
        meta = _meta(key)
        value = rows[key].value if key in rows else _default_view(meta.get("default"))
        item = {
            "key": key,
            "label": meta.get("label", key),
            "group": meta.get("group", "其他"),
            "description": meta.get("description", ""),
            "kind": meta.get("kind", "text"),
            "value": value,
            "is_default": key not in rows,
        }
        for name in SETTINGS_META_FIELDS:
            if meta.get(name) is not None:
                item[name] = meta[name]
        out.append(item)
    return out


# ============ 写入端：新增 kind 的闸门（Task E0.3） ============
REJECT_INVALID_VALUE = "invalid_value"
REJECT_NOT_ALLOWED = "not_allowed"
#: E3.4 / Q8：第二道**独立**闸门（与 ``pipeline.allow_full_on`` 并列，缺一不可）。
#: 投影开关打到 canary/on 前，必须有"该范围内每个规则集的 active published 版本都已
#: 双图对比且 ``gate_status=passed``、``manifest_digest`` 未陈旧"的**已落库结论**。
REJECT_SWITCH_GATE_BLOCKED = "switch_gate_blocked"
MAX_PREVIEW_CHARS = 120


@dataclass(frozen=True, slots=True)
class RejectedSetting:
    """一条被拒收的设置写入：本次值未生效，库中按原值保留。

    ``detail``（E3.4 / Q8）：机读的拒收依据（第二道投影切换门禁会带
    ``failures[{reason_code, rule_set_id, version_id, ...}]``），让 400 响应能给出**明细**
    而不是一句"拒绝"。
    """

    key: str
    reason: str
    value_preview: str
    detail: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class SettingsUpdateResult:
    """写入结果：生效后的全部设置 + 被拒收的项（前端必须提示，不得静默丢弃）。"""

    settings: list[dict]
    rejected: tuple[RejectedSetting, ...]


def _preview(value: Any) -> str:
    """被拒值的短摘要（只用于提示与审计，不落原文正文）。"""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):  # pragma: no cover - 兜底
            text = str(value)
    return text[:MAX_PREVIEW_CHARS]


def _clean_mode_value(value: Any) -> tuple[str | None, str | None]:
    """mode 取值必须是四态之一（大小写与空白归一），否则拒收。"""
    if isinstance(value, str):
        mode = value.strip().lower()
        if mode in MODE_VALUES:
            return mode, None
    return None, REJECT_INVALID_VALUE


def _clean_boolean_value(value: Any) -> tuple[bool | None, str | None]:
    """新增 key 的布尔清洗：只认明确的真假写法，其余拒收（旧 key 不走这里）。"""
    if isinstance(value, bool):
        return value, None
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value), None
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes", "on", "是"):
            return True, None
        if text in ("false", "0", "no", "off", "否"):
            return False, None
    return None, REJECT_INVALID_VALUE


def _clean_number_value(value: Any, meta: dict) -> tuple[float | None, str | None]:
    """新增 key 的数值清洗：非数值/bool/NaN/∞/越界（元数据 min-max）一律拒收。"""
    if isinstance(value, bool):
        return None, REJECT_INVALID_VALUE
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None, REJECT_INVALID_VALUE
    if not math.isfinite(number):
        return None, REJECT_INVALID_VALUE
    minimum, maximum = meta.get("min"), meta.get("max")
    if minimum is not None and number < float(minimum):
        return None, REJECT_INVALID_VALUE
    if maximum is not None and number > float(maximum):
        return None, REJECT_INVALID_VALUE
    return number, None


def _clean_pipeline_scalar(key: str, meta: dict, value: Any) -> tuple[Any, str | None]:
    """E0.3 新增的标量 key（kill_switch / canary_percent / allow_full_on）清洗。

    与旧 key 的差别：非法值**显式拒收**（旧 key 是历史语义，一字不改地静默跳过）。
    """
    kind = meta.get("kind")
    if kind == "boolean":
        return _clean_boolean_value(value)
    if kind == "number":
        return _clean_number_value(value, meta)
    return value, None  # pragma: no cover - 新增 key 只有 boolean/number 两种标量


def _positive_number(value: Any) -> bool:
    """宽松判断"这是一个 > 0 的有限数"（只用于决定要不要读闸门，不用于清洗）。"""
    if isinstance(value, bool):
        return False
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and number > 0


def _needs_projection_switch_gate(key: str, value: Any) -> bool:
    """哪些写入需要**第二道**投影切换门禁（E3.4 / Q8）：只有投影开关的 canary/on。"""

    if key != PROJECTION_MODE_KEY or not isinstance(value, str):
        return False
    return value.strip().lower() in (MODE_CANARY, MODE_ON)


def _projection_switch_scope(
    db: Session, tenant_id: uuid.UUID, key: str
) -> tuple[list[uuid.UUID] | None, bool]:
    """门禁范围：``(规则集名单, 是否 fail-closed)``。

    - 未声明名单 ⇒ ``(None, False)``：范围 = 本租户**全部**规则集（Q8"范围内每个规则集"）；
    - 声明了名单 ⇒ ``(名单内 UUID, False)``；声明了但一个都解析不出来 ⇒ ``([], True)``
      **fail-closed**（配置坏了就不放行）。
    """

    try:
        raw = get_setting(db, tenant_id, f"{key}{RULE_SET_ALLOWLIST_SUFFIX}")
    except Exception:  # noqa: BLE001 - 读不到名单 ⇒ fail-closed
        return [], True
    if raw in (None, "", [], ()):
        return None, False
    tokens = _split_allowlist_tokens(raw)
    if tokens is None:
        return [], True
    scope: list[uuid.UUID] = []
    for token in tokens:
        try:
            scope.append(uuid.UUID(str(token)))
        except (TypeError, ValueError, AttributeError):
            continue
    return (scope, False) if scope else ([], True)


def _needs_full_on_gate(key: str, value: Any) -> bool:
    """哪些写入需要 ``pipeline.allow_full_on`` 才放行。

    - ``mode=canary``：命中骰子即真实生效（percent=100 / 白名单命中 = 全量）；
    - ``mode=on``：直接全量；
    - ``pipeline.canary_percent > 0``：即使当前没有 canary 声明，放量比例也是"已上膛"。
    关闭闸门时最多只能停在 shadow（计划书 §1.3「首次部署最多进入 shadow」）。
    """
    if value is None:
        return False
    kind = _meta(key).get("kind")
    if kind == "mode":
        return isinstance(value, str) and value.strip().lower() in (MODE_CANARY, MODE_ON)
    if key == CANARY_PERCENT_KEY:
        return _positive_number(value)
    return False


def _split_allowlist_tokens(value: Any) -> list[str] | None:
    """名单输入拆分为 token：list/tuple/set，或逗号/换行/空格分隔的字符串；其他类型非法。"""
    if isinstance(value, str):
        return [token for token in re.split(r"[,\s]+", value.strip()) if token]
    if isinstance(value, (list, tuple, set, frozenset)):
        tokens: list[str] = []
        for entry in value:
            if isinstance(entry, uuid.UUID):
                tokens.append(str(entry))
                continue
            if not isinstance(entry, str):
                return None
            token = entry.strip()
            if token:
                tokens.append(token)
        return tokens
    return None


def _normalize_allowlist(value: Any) -> list[str] | None:
    """归一化 UUID 名单：全部合法才返回排序去重的 canonical 形式，否则 None（拒收）。

    只校验格式，不查库：名单里放进一个不存在的 UUID 是合法的（只是永不命中），
    但放进非 UUID 文本一定是配置错误 —— 后者静默保留会让"名单看着像生效了"。
    """
    tokens = _split_allowlist_tokens(value)
    if tokens is None:
        return None
    canonical: set[str] = set()
    for token in tokens:
        try:
            canonical.add(str(uuid.UUID(token)))
        except (AttributeError, TypeError, ValueError):
            return None
    return sorted(canonical)


def update_settings(
    db: Session,
    tenant_id: uuid.UUID,
    items: list[dict],
    actor_user_id: uuid.UUID | None = None,
) -> list[dict]:
    """批量更新当前租户设置；value 为 None 表示删除覆盖值。

    保留旧签名与返回值（只有设置列表）；需要 rejected 明细的调用方用
    :func:`update_settings_with_report`。
    """
    return update_settings_with_report(db, tenant_id, items, actor_user_id).settings


def update_settings_with_report(
    db: Session,
    tenant_id: uuid.UUID,
    items: list[dict],
    actor_user_id: uuid.UUID | None = None,
) -> SettingsUpdateResult:
    """批量更新当前租户设置，并报告被拒收的项（Task E0.3 写入端闸门）。

    - ``value is None`` 表示删除覆盖值（任何 kind 都允许，重置永远放行）；
    - kind == "mode" / "list"（E0.3 新增）走闸门：非法 mode、非法名单条目，
      以及 ``pipeline.allow_full_on=false`` 时写 ``mode=canary`` / ``mode=on``
      或 ``pipeline.canary_percent > 0`` —— 一律**拒收不落库**并记入 ``rejected``
      （落实计划书 §1.3「首次部署最多进入 shadow」：关闭时最多只能停在 shadow）；
    - E0.3 新增的标量 key（kill_switch / canary_percent / allow_full_on）非法值同样拒收；
    - 旧 kind（text / number / boolean）的清洗语义与历史行为**一字不改**：
      非法数值仍静默跳过、越界值原样接受，都不进 rejected。
    """
    changed_keys: list[str] = []
    rejected: list[RejectedSetting] = []

    # 写入端闸门：只认**本次调用开始时已落库**的 allow_full_on——同一次请求里
    # 先放开闸门再写 canary/on 也不行，避免一次调用绕过"首次部署最多 shadow"。
    # 因此这里必须在处理 items 之前读，且只有真要进入生效阶段时才多这一次查询。
    gate_needed = any(
        _needs_full_on_gate(str(item.get("key") or "").strip(), item.get("value"))
        for item in items
    )
    allow_full_on = (
        _truthy(get_setting(db, tenant_id, ALLOW_FULL_ON_KEY)) if gate_needed else False
    )
    # E3.4 / Q8：第二道**独立**闸门（与 allow_full_on 并列）。即使 allow_full_on=true，
    # 没有"已落库的 passed 对比结论"也一律拒收（reason=switch_gate_blocked，400 + 明细）。
    switch_gate_needed = any(
        _needs_projection_switch_gate(str(item.get("key") or "").strip(), item.get("value"))
        for item in items
    )
    switch_gate_detail: dict[str, Any] = {}
    switch_gate_allowed = True
    switch_gate_reason: str | None = None
    if switch_gate_needed:
        scope, scope_invalid = _projection_switch_scope(
            db, tenant_id, PROJECTION_MODE_KEY
        )
        if scope_invalid:
            switch_gate_allowed, switch_gate_reason = False, REJECT_SWITCH_GATE_BLOCKED
            switch_gate_detail = {"error": "rule_set_allowlist_invalid", "fail_closed": True}
        else:
            from . import graph_projection_compare

            allowed, reason, detail = graph_projection_compare.assert_projection_switch_allowed(
                db, tenant_id=tenant_id, rule_set_ids=scope
            )
            switch_gate_allowed = bool(allowed)
            switch_gate_reason = None if allowed else REJECT_SWITCH_GATE_BLOCKED
            switch_gate_detail = {**detail, "gate_reason": reason}

    for item in items:
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        value = item.get("value")
        meta = _meta(key)
        kind = meta.get("kind")
        row = db.execute(
            select(SystemSetting).where(
                SystemSetting.tenant_id == tenant_id,
                SystemSetting.key == key,
            )
        ).scalar_one_or_none()
        if value is None:
            if row is not None:
                db.delete(row)
                changed_keys.append(key)
            continue
        if kind == "mode":
            cleaned, reason = _clean_mode_value(value)
            if reason is None and cleaned in (MODE_CANARY, MODE_ON) and not allow_full_on:
                cleaned, reason = None, REJECT_NOT_ALLOWED
            if (
                reason is None
                and key == PROJECTION_MODE_KEY
                and cleaned in (MODE_CANARY, MODE_ON)
                and not switch_gate_allowed
            ):
                # 第二道闸门：allow_full_on 通过也不放行（两道并列，缺一不可）
                cleaned, reason = None, switch_gate_reason or REJECT_SWITCH_GATE_BLOCKED
        elif kind == "list":
            cleaned = _normalize_allowlist(value)
            reason = None if cleaned is not None else REJECT_INVALID_VALUE
        elif key in PIPELINE_SCALAR_KEYS:
            # E0.3 新增的标量 key：非法值显式拒收（旧 key 不走这里）
            cleaned, reason = _clean_pipeline_scalar(key, meta, value)
            if reason is None and key == CANARY_PERCENT_KEY and cleaned and not allow_full_on:
                cleaned, reason = None, REJECT_NOT_ALLOWED
        else:
            reason = None
            # 旧 kind 的清洗：与历史实现保持一致，非法数值静默跳过
            if kind == "number":
                try:
                    value = float(value)
                except (TypeError, ValueError):
                    continue
            elif kind == "boolean":
                value = (
                    bool(value)
                    if not isinstance(value, str)
                    else value.lower() in ("true", "1", "是", "yes")
                )
            cleaned = value
        if reason is not None:
            detail = (
                dict(switch_gate_detail)
                if reason == REJECT_SWITCH_GATE_BLOCKED
                else None
            )
            rejected.append(
                RejectedSetting(
                    key=key,
                    reason=reason,
                    value_preview=_preview(value),
                    detail=detail,
                )
            )
            continue
        if row is None:
            db.add(
                SystemSetting(
                    tenant_id=tenant_id,
                    key=key,
                    value=cleaned,
                    group=meta.get("group", "其他"),
                    label=meta.get("label", key),
                    description=meta.get("description"),
                    kind=meta.get("kind", "text"),
                )
            )
        else:
            row.value = cleaned
        changed_keys.append(key)
    if changed_keys:
        metadata: dict[str, Any] = {"keys": sorted(set(changed_keys))}
        if rejected:
            metadata["rejected"] = [
                {
                    "key": r.key,
                    "reason": r.reason,
                    "value_preview": r.value_preview,
                    **({"detail": r.detail} if r.detail else {}),
                }
                for r in rejected
            ]
        audit_service.record(
            db,
            tenant_id,
            actor_user_id,
            "settings.update",
            target_type="settings",
            result="success",
            metadata=metadata,
        )
    db.commit()
    return SettingsUpdateResult(
        settings=get_all_settings(db, tenant_id),
        rejected=tuple(rejected),
    )


def seed_tenant_defaults(db: Session, tenant_id: uuid.UUID) -> int:
    """Idempotently create the built-in document-type registry for one tenant.

    E8.2 I1：内置别名**不在构造器里直写**——行先建空，再经唯一写入器
    ``ontology_resolver.apply_legacy_seed_aliases``（``origin="legacy_seed"``）写别名，
    每次真实新增留 1 条 ``audit_logs(action="alias.mutation")``。取值与旧行为逐字一致
    （含 ``{"field": …, "aggregate": "SUM"}`` 的字段聚合语义）。
    """
    existing = set(
        db.execute(
            select(DocumentType.name).where(DocumentType.tenant_id == tenant_id)
        ).scalars()
    )
    created: list[tuple[str, DocumentType]] = []
    added = 0
    for name in ALL_DOC_TYPES:
        if name in existing:
            continue
        if name in REQUIRED_DOC_TYPES:
            category, is_required = "required", True
        elif name in OPTIONAL_DOC_TYPES:
            category, is_required = "optional", False
        elif name in (DOC_FX_CLAIM, DOC_PAY_APPLICATION):
            category, is_required = "supporting", False
        elif name == DOC_OTHER:
            category, is_required = "other", False
        else:
            category, is_required = "extra", False
        row = DocumentType(
            tenant_id=tenant_id,
            name=name,
            category=category,
            is_required=is_required,
            key_fields=FIELD_TEMPLATES.get(name, []),
            aliases=[],
            field_aliases={},
            stamp_required=STAMP_REQUIREMENTS.get(name),
            source="seed",
            status="active",
        )
        db.add(row)
        created.append((name, row))
        added += 1
    db.flush()
    if created:
        from .ontology_resolver import apply_legacy_seed_aliases

        for name, row in created:
            if DOC_TYPE_ALIASES.get(name):
                apply_legacy_seed_aliases(
                    db,
                    row=row,
                    kind="doc_type",
                    additions=tuple(
                        (str(alias), name) for alias in DOC_TYPE_ALIASES.get(name, ())
                    ),
                )
            if FIELD_ALIASES.get(name):
                apply_legacy_seed_aliases(
                    db,
                    row=row,
                    kind="field",
                    additions=dict(FIELD_ALIASES.get(name, {})),
                )
    return added


def optimize_prompt(
    db: Session,
    key: str,
    current_prompt: str,
    instruction: str = "",
) -> dict:
    """LLM 自动优化提示词：返回建议文本与理由，不直接落库。

    用户可在前端查看差异后确认应用（应用走 update_settings）。
    """
    llm = get_llm_client()
    meta = _meta(key)
    user_instruction = (
        f"用户补充要求：{instruction}\n\n" if instruction.strip() else ""
    )
    user_prompt = (
        "你是提示词工程专家。请优化下面的系统提示词，使其输出更稳定、更准确，"
        "同时严格保持原有的输出 JSON schema 与占位符（{xxx} 形式的占位符一个都不能丢）。\n\n"
        f"提示词用途：{meta.get('description') or meta.get('label') or key}\n"
        f"{user_instruction}"
        f"当前提示词：\n---\n{current_prompt}\n---\n\n"
        "输出严格 JSON：{\"suggested\": \"优化后的完整提示词\", "
        "\"reasoning\": \"改动点说明（中文，2-4 条）\"}"
    )
    system_prompt = (
        "你是提示词工程专家。只输出 JSON，不要输出其他内容。"
        "优化目标：指令更明确、减少歧义、防止模型漏字段/臆造；"
        "保持占位符 {xxx} 不变；不改变原有功能的语义范围。"
    )
    try:
        resp = llm.chat_json(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.3,
            max_tokens=8192,
            disable_thinking=True,
        )
        suggested = str(resp.get("suggested") or "").strip()
        if not suggested:
            raise ValueError("LLM 未返回建议内容")
        return {
            "key": key,
            "suggested": suggested,
            "reasoning": str(resp.get("reasoning") or "").strip(),
        }
    except (LLMError, ValueError) as e:
        logger.warning("提示词优化失败: %s", e)
        return {"key": key, "suggested": "", "reasoning": "", "error": f"优化失败: {e}"}


# ============ 四态 Feature Flag 与不可变运行快照（Task E0.3） ============
SNAPSHOT_VERSION = 1

# 稳定 canary 的哈希盐：**变更等于全体租户重新分桶**（灰度中的租户可能突然切到
# 新链路或退回旧链路），属破坏性运维动作，必须走评审并留变更记录。
CANARY_SALT = "docgraph.rollout.v1"
CANARY_BUCKETS = 100

# 解析原因码（写进快照，用于复现"这次为什么是 off"）
REASON_DB_ERROR = "DB_ERROR"
REASON_NO_DB = "NO_DB"
REASON_KILL_SWITCH = "KILL_SWITCH"
REASON_INVALID_MODE_VALUE = "FLAGS_INVALID_MODE_VALUE"
REASON_MODE_OFF = "MODE_OFF"
REASON_SCOPE_MISS_TENANT = "SCOPE_MISS_TENANT"
REASON_SCOPE_MISS_RULE_SET = "SCOPE_MISS_RULE_SET"
REASON_SCOPE_MISS_RULE_SET_NULL = "SCOPE_MISS_RULE_SET_NULL"
REASON_ALLOWLIST_TENANT = "ALLOWLIST_TENANT"
REASON_ALLOWLIST_RULE_SET = "ALLOWLIST_RULE_SET"
REASON_CANARY_HIT = "CANARY_HIT"
REASON_CANARY_MISS = "CANARY_MISS"
REASON_MODE = "MODE"
REASON_UNKNOWN_KEY = "UNKNOWN_KEY"

# 读取期告警码（read_warnings）：配置有问题不阻断读取，但必须在快照里留痕
# 注：越界 canary 比例走 FLAGS_INVALID_PERCENT（不再 clamp 到 100，故没有"已收敛"码）
WARN_DB_ERROR = "FLAGS_DB_ERROR"
WARN_INVALID_MODE = "FLAGS_INVALID_MODE_VALUE"
WARN_INVALID_PERCENT = "FLAGS_INVALID_PERCENT"
WARN_INVALID_ALLOWLIST = "FLAGS_INVALID_ALLOWLIST"

# 区分"没有这一行"与"这一行的值是 null"
_MISSING = object()


def _reject_field_assignment(cls):
    """把冻结 dataclass 的赋值异常统一成 TypeError。

    dataclasses 默认抛 ``FrozenInstanceError``（AttributeError 子类）；运行快照是
    "运行中不得漂移"的凭据，改它（含删除字段）在任何调用路径下都应当是同一种
    类型错误，便于调用方与测试统一捕获。
    """

    def _reject(self, name, value=None):
        raise TypeError(f"{cls.__name__} 是不可变快照，禁止修改字段 {name!r}")

    cls.__setattr__ = _reject  # type: ignore[method-assign]
    cls.__delattr__ = _reject  # type: ignore[method-assign]
    return cls


def canary_bucket(tenant_id: Any) -> int:
    """稳定 canary 桶（0..99）：只由 tenant_id 决定。

    与 flag、rule_set_id 都无关——同一租户的十个开关同进同出，避免出现
    "A 链路已放量、B 链路还在影子"的组合错配。纯函数：可复现、可回归锁定。
    """
    canonical = str(uuid.UUID(str(tenant_id)))
    digest = hashlib.sha256(f"{CANARY_SALT}:{canonical}".encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % CANARY_BUCKETS


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on", "是")
    if isinstance(value, (int, float)):
        return math.isfinite(float(value)) and float(value) != 0
    return False


def _id_text(value: Any) -> str | None:
    return None if value is None else str(value)


def _freeze_value(value: Any) -> Any:
    """把 JSONB 读出的值转成**不可变**形态：list→tuple、dict→MappingProxyType。

    JSONB 列读出来的是可变对象（list/dict），直接挂进"不可变"快照会让外部
    ``snapshot.flag(key).raw_value.append(...)`` 改到快照本体。这里冻结，
    ``to_json()`` 再用 :func:`_thaw_value` 还原成可 JSON 化的独立副本。
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return MappingProxyType({str(key): _freeze_value(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_value(item) for item in value)
    return str(value)  # pragma: no cover - JSONB 只会给出 JSON 类型


def _thaw_value(value: Any) -> Any:
    """快照内部的冻结值 → 可 JSON 化的**独立副本**（每次导出都新建 list/dict）。"""
    if isinstance(value, Mapping):
        return {str(key): _thaw_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, set, frozenset)):
        return [_thaw_value(item) for item in value]
    return value


def _canonical_uuid(value: Any) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except (AttributeError, TypeError, ValueError):
        return None


def _safe_bucket(tenant_id: Any) -> int | None:
    """桶计算绝不抛：租户 ID 非法时返回 None（canary 档按未命中处理）。"""
    if tenant_id is None:
        return None
    try:
        return canary_bucket(tenant_id)
    except (AttributeError, TypeError, ValueError):
        logger.warning("canary 桶计算失败（tenant_id 非法），按未命中处理")
        return None


def _sha256_json(payload: Any) -> str:
    encoded = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _stable_json(value: Any) -> Any:
    """把任意 JSONB 值归一成"顺序稳定、可比较"的形态（只用于哈希）。"""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, dict):
        return {
            str(key): _stable_json(entry)
            for key, entry in sorted(value.items(), key=lambda kv: str(kv[0]))
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_stable_json(entry) for entry in value]
    return str(value)


def _stable_config_value(value: Any, kind: str | None) -> Any:
    """config_hash 用的稳定声明值：同语义的不同写法（"5"/5/5.0、名单乱序）得到同一哈希。"""
    if kind == "list":
        tokens = _normalize_allowlist(value)
        return tokens if tokens is not None else _stable_json(value)
    if kind == "number":
        try:
            number = float(value)
        except (TypeError, ValueError):
            return _stable_json(value)
        return number if math.isfinite(number) else str(number)
    if kind == "boolean":
        return _truthy(value)
    if kind == "mode":
        if isinstance(value, str):
            return value.strip().lower() or MODE_OFF
        return _stable_json(value)
    return _stable_json(value)


def _config_payload(declared: Mapping[str, Any]) -> dict[str, Any]:
    """24 个 key 的原始声明值（未声明即代码默认），用于 config_hash。

    config_hash 只描述**配置本身**：与 tenant_id / rule_set_id 无关，
    因此"同配置不同租户"哈希相同，便于对账；租户/规则集与每 key 解析结果叠加在
    snapshot_hash 上。
    """
    payload: dict[str, Any] = {}
    for key in PIPELINE_FLAG_KEYS:
        meta = _meta(key)
        raw = declared.get(key, _MISSING)
        value = meta.get("default") if raw is _MISSING else raw
        payload[key] = _stable_config_value(value, meta.get("kind"))
    return payload


def _resolve_percent(raw: Any, warnings: list[str]) -> float:
    """canary 比例：非法（非数值 / bool / NaN / ∞）或越界一律回退 ``0.0``，绝不抛。

    刻意**不做 clamp**：把 150 收敛到 100 等于把配置错误变成"全量放量"（fail-open）。
    灰度放量的失败方向必须是"一个都不放"，因此越界与非法同码（``FLAGS_INVALID_PERCENT``）。
    """
    if raw is _MISSING or isinstance(raw, bool):
        return 0.0
    try:
        number = float(raw)
    except (TypeError, ValueError):
        logger.warning("%s：canary 比例不是数值，按 0 处理", WARN_INVALID_PERCENT)
        warnings.append(WARN_INVALID_PERCENT)
        return 0.0
    if not math.isfinite(number) or not 0.0 <= number <= 100.0:
        logger.warning("%s：canary 比例 %r 非法或越界，按 0 处理", WARN_INVALID_PERCENT, raw)
        warnings.append(WARN_INVALID_PERCENT)
        return 0.0
    return number


def _resolve_allowlist(raw: Any, warnings: list[str]) -> tuple[tuple[str, ...], bool]:
    """归一化 allowlist，返回 (canonical 名单, 是否合法)。

    非法输入（dict/int、非空但无一条合法 UUID）按 **fail-closed** 处理：该维度视为
    "不匹配任何租户/规则集"，相关开关全部解析为 off。快照里 read_warnings 带
    ``FLAGS_INVALID_ALLOWLIST``、flags[*].reason 带 ``SCOPE_MISS_*``，回放时不会
    被误读成"没有限制"（to_json().global 里该名单显示为空，需配合 warnings 读）。
    """
    if raw is _MISSING:
        return (), True
    tokens = _normalize_allowlist(raw)
    if tokens is None:
        logger.warning("%s：非法的 allowlist 值，按不匹配任何对象处理", WARN_INVALID_ALLOWLIST)
        warnings.append(WARN_INVALID_ALLOWLIST)
        return (), False
    return tuple(tokens), True


def _read_declared_flags(db: Session, tenant_id: uuid.UUID) -> dict[str, Any]:
    """一次读取：24 个 key 只用一条 select，不做 per-flag 查询。"""
    rows = db.execute(
        select(SystemSetting.key, SystemSetting.value).where(
            SystemSetting.tenant_id == tenant_id,
            SystemSetting.key.in_(PIPELINE_FLAG_KEYS),
        )
    ).all()
    return {str(key): value for key, value in rows}


@_reject_field_assignment
@dataclass(frozen=True, slots=True)
class FlagResolution:
    """单个开关的解析结果（不可变）。

    - ``mode``：归一化后的**声明**模式，恒为四态之一（非法声明值归一为 off，
      原始值见 ``raw_value``）；
    - ``effective``：实际生效形态，只会是 off / shadow / on（canary 必有骰子结果）；
    - ``reason`` / ``bucket``：给运维和回放看的"为什么是这个结果"；
    - ``raw_value``：库里的原始声明值，非标量（脏 list/dict）已冻结为 tuple /
      mappingproxy —— JSON 形态请用 ``to_json()``（每次导出独立副本）。
    """

    key: str
    mode: str
    effective: str
    reason: str
    raw_value: object
    is_default: bool
    bucket: int | None = None

    def runs(self) -> bool:
        """本次是否运行新链路（shadow 也算运行）。"""
        return self.effective != MODE_OFF

    def is_live(self) -> bool:
        """是否以新链路结果为准（全量）。"""
        return self.effective == MODE_ON

    def is_shadow(self) -> bool:
        """是否只写影子数据。"""
        return self.effective == MODE_SHADOW


@dataclass(frozen=True, slots=True)
class _FlagScope:
    """一次解析的公共上下文（租户/规则集/白名单/骰子），十个开关共用。"""

    kill_switch: bool
    canary_percent: float
    canonical_tenant: str | None
    canonical_rule_set: str | None
    tenant_allowlist: tuple[str, ...]
    tenant_allowlist_valid: bool
    rule_set_allowlist: tuple[str, ...]
    rule_set_allowlist_valid: bool
    bucket: int | None
    warnings: list[str]


def _resolve_flag(key: str, raw: Any, scope: _FlagScope) -> FlagResolution:
    """按优先级解析单个开关（P1–P8，见 get_pipeline_flags 的说明）。

    P1（Kill Switch）压过 P2（非法 mode 值）：一键回到旧链路的动作不应因为某个
    开关写错值而失效——此时 reason 记 ``KILL_SWITCH``，非法值仍进 read_warnings。
    """
    is_default = raw is _MISSING
    invalid = False
    if is_default:
        mode = MODE_OFF
    elif isinstance(raw, str) and raw.strip().lower() in MODE_VALUES:
        mode = raw.strip().lower()
    else:
        mode = MODE_OFF
        invalid = True
        scope.warnings.append(WARN_INVALID_MODE)

    tenant_hit = (
        scope.tenant_allowlist_valid
        and bool(scope.tenant_allowlist)
        and scope.canonical_tenant is not None
        and scope.canonical_tenant in scope.tenant_allowlist
    )
    tenant_restricted = bool(scope.tenant_allowlist) or not scope.tenant_allowlist_valid
    rule_set_hit = (
        scope.rule_set_allowlist_valid
        and bool(scope.rule_set_allowlist)
        and scope.canonical_rule_set is not None
        and scope.canonical_rule_set in scope.rule_set_allowlist
    )
    rule_set_restricted = (
        bool(scope.rule_set_allowlist) or not scope.rule_set_allowlist_valid
    )

    effective = MODE_OFF
    if scope.kill_switch:
        reason = REASON_KILL_SWITCH
    elif invalid:
        reason = REASON_INVALID_MODE_VALUE
    elif mode == MODE_OFF:
        reason = REASON_MODE_OFF
    elif tenant_restricted and not tenant_hit:
        reason = REASON_SCOPE_MISS_TENANT
    elif rule_set_restricted and not rule_set_hit:
        reason = (
            REASON_SCOPE_MISS_RULE_SET_NULL
            if scope.canonical_rule_set is None
            else REASON_SCOPE_MISS_RULE_SET
        )
    elif tenant_hit or rule_set_hit:
        # 白名单命中：跳过 canary 骰子；shadow 档仍只给 shadow
        effective = MODE_SHADOW if mode == MODE_SHADOW else MODE_ON
        reason = REASON_ALLOWLIST_TENANT if tenant_hit else REASON_ALLOWLIST_RULE_SET
    elif mode == MODE_CANARY:
        hit = scope.bucket is not None and scope.bucket < scope.canary_percent
        effective = MODE_ON if hit else MODE_OFF
        reason = REASON_CANARY_HIT if hit else REASON_CANARY_MISS
    else:
        effective = mode
        reason = REASON_MODE

    return FlagResolution(
        key=key,
        mode=mode,
        effective=effective,
        reason=reason,
        # 库值是 JSONB，可能是 list/dict（脏数据）：必须与 DB 行/快照解耦，
        # 否则外部 append 会穿透进"不可变"快照
        raw_value=None if is_default else _freeze_value(raw),
        is_default=is_default,
        bucket=scope.bucket,
    )


@_reject_field_assignment
@dataclass(frozen=True, slots=True)
class PipelineFlagsSnapshot:
    """一次读取得到的**不可变**开关快照（任务启动时捕获，运行中不漂移）。

    ``to_json()`` 的键固定，可直接写进 ``review_tasks.feature_flags_snapshot``
    等运行记录列，用于复现当次任务的完整配置：

    - ``global``：Kill Switch / 全量闸门 / canary 比例 / 租户与规则集名单；
    - ``modes``：每个开关归一化后的声明模式（非法值已归一为 off，原始值在 flags 里）；
    - ``flags``：每 key 的 mode / effective / reason / raw_value / is_default / bucket。
    """

    snapshot_version: int
    config_hash: str
    snapshot_hash: str
    captured_at: datetime
    tenant_id: str | None
    rule_set_id: str | None
    read_status: str
    read_warnings: tuple[str, ...]
    kill_switch: bool
    allow_full_on: bool
    canary_percent: float
    tenant_allowlist: tuple[str, ...]
    rule_set_allowlists: Mapping[str, tuple[str, ...]]
    flags: Mapping[str, FlagResolution]

    def flag(self, key: str) -> FlagResolution:
        """取某个开关的解析结果；未注册 key 恒为 off（不抛异常）。"""
        found = self.flags.get(key)
        if found is not None:
            return found
        return FlagResolution(
            key=key,
            mode=MODE_OFF,
            effective=MODE_OFF,
            reason=REASON_UNKNOWN_KEY,
            raw_value=None,
            is_default=True,
            bucket=None,
        )

    def effective(self, key: str) -> str:
        """取某个开关的生效形态；未注册 key 恒为 off。"""
        return self.flag(key).effective

    def is_live(self, key: str) -> bool:
        return self.effective(key) == MODE_ON

    def is_shadow(self, key: str) -> bool:
        return self.effective(key) == MODE_SHADOW

    def runs(self, key: str) -> bool:
        return self.effective(key) != MODE_OFF

    def live_keys(self) -> tuple[str, ...]:
        return tuple(key for key in MODE_KEYS if self.effective(key) == MODE_ON)

    def shadow_keys(self) -> tuple[str, ...]:
        return tuple(key for key in MODE_KEYS if self.effective(key) == MODE_SHADOW)

    def effective_map(self) -> dict[str, str]:
        """``{key: effective}``——E0.1 ``capture_feature_flags_snapshot`` 直接用这个。"""
        return {key: self.effective(key) for key in MODE_KEYS}

    def to_json(self) -> dict[str, object]:
        """纯 dict（JSONB 可直接写），键固定。"""
        return {
            "snapshot_version": self.snapshot_version,
            "config_hash": self.config_hash,
            "snapshot_hash": self.snapshot_hash,
            "captured_at": self.captured_at.isoformat(),
            "tenant_id": self.tenant_id,
            "rule_set_id": self.rule_set_id,
            "read_status": self.read_status,
            "read_warnings": list(self.read_warnings),
            "global": {
                "kill_switch": self.kill_switch,
                "allow_full_on": self.allow_full_on,
                "canary_percent": self.canary_percent,
                "tenant_allowlist": list(self.tenant_allowlist),
                "rule_set_allowlists": {
                    key: list(value) for key, value in self.rule_set_allowlists.items()
                },
            },
            "modes": {key: self.flag(key).mode for key in MODE_KEYS},
            "flags": {
                key: {
                    "key": resolution.key,
                    "mode": resolution.mode,
                    "effective": resolution.effective,
                    "reason": resolution.reason,
                    # 每次导出都给独立副本：调用方改了导出的 list/dict 也不能污染快照
                    "raw_value": _thaw_value(resolution.raw_value),
                    "is_default": resolution.is_default,
                    "bucket": resolution.bucket,
                }
                for key, resolution in self.flags.items()
            },
        }

    @classmethod
    def all_off(
        cls,
        *,
        tenant_id: Any = None,
        rule_set_id: Any = None,
        read_status: str = "no_db",
        read_warnings: Iterable[str] = (),
        reason: str = REASON_NO_DB,
    ) -> "PipelineFlagsSnapshot":
        """全 off 快照（无会话 / 读取失败 / 需要显式关闭时的统一形态），绝不抛。"""
        config_hash = _sha256_json(_config_payload({}))
        flags = {
            key: FlagResolution(
                key=key,
                mode=MODE_OFF,
                effective=MODE_OFF,
                reason=reason,
                raw_value=None,
                is_default=True,
                bucket=_safe_bucket(tenant_id),
            )
            for key in MODE_KEYS
        }
        snapshot_hash = _sha256_json(
            {
                "config_hash": config_hash,
                "tenant_id": _id_text(tenant_id),
                "rule_set_id": _id_text(rule_set_id),
                "flags": {
                    key: [resolution.effective, resolution.reason]
                    for key, resolution in flags.items()
                },
            }
        )
        return cls(
            snapshot_version=SNAPSHOT_VERSION,
            config_hash=config_hash,
            snapshot_hash=snapshot_hash,
            captured_at=datetime.now(timezone.utc),
            tenant_id=_id_text(tenant_id),
            rule_set_id=_id_text(rule_set_id),
            read_status=read_status,
            read_warnings=tuple(sorted(set(read_warnings))),
            kill_switch=False,
            allow_full_on=False,
            canary_percent=0.0,
            tenant_allowlist=(),
            rule_set_allowlists={key: () for key in RULE_SET_ALLOWLIST_KEYS},
            flags=MappingProxyType(flags),
        )


def finalized_product_flags_snapshot(
    flags: PipelineFlagsSnapshot,
    key: str,
) -> dict[str, object]:
    """把一个历史四态快照收敛成指定产品主路径的最终 ``on`` 状态。

    v0.6.1 重启不再把 off/shadow/canary 暴露为产品行为，但数据库里仍可能留有旧
    配置。入口在启动异步任务前调用本函数，确保导入、编译等同一条真实流程不会因
    历史实验配置发生分叉；原始设置本身不被改写，历史运行快照仍可读取。
    """

    payload = finalized_product_flags(flags, key).to_json()
    payload["finalized_product_path"] = True
    return payload


def finalized_product_flags(
    flags: PipelineFlagsSnapshot,
    *keys: str,
) -> PipelineFlagsSnapshot:
    """返回指定主路径均为 ``on`` 的不可变快照，供需要对象接口的任务入口使用。"""

    unknown = [key for key in keys if key not in MODE_KEYS]
    if unknown:
        raise ValueError(f"unknown pipeline mode keys: {unknown}")
    entries = dict(flags.flags)
    for key in keys:
        current = flags.flag(key)
        entries[key] = replace(
            current,
            mode=MODE_ON,
            effective=MODE_ON,
            reason="final_product_path",
        )
    updated = replace(
        flags,
        kill_switch=False,
        flags=MappingProxyType(entries),
    )
    hash_payload = updated.to_json()
    hash_payload.pop("config_hash", None)
    hash_payload.pop("snapshot_hash", None)
    digest = _sha256_json(hash_payload)
    return replace(updated, config_hash=digest, snapshot_hash=digest)


def get_pipeline_flags(
    db: Optional[Session],
    tenant_id: uuid.UUID | None,
    *,
    rule_set_id: uuid.UUID | None = None,
) -> PipelineFlagsSnapshot:
    """读取十个实验开关，生成不可变运行快照（一次读取，读端绝不抛）。

    解析优先级（自上而下，先命中先返回；``effective`` ∈ off/shadow/on）：

    - **P0** 读取失败 / 无会话 → off（DB_ERROR / NO_DB）
    - **P1** ``pipeline.kill_switch=true`` → off（KILL_SWITCH，压过一切）
    - **P2** mode 值非法 → off（FLAGS_INVALID_MODE_VALUE）
    - **P3** ``mode=off`` → off（MODE_OFF）
    - **P4** 租户白名单非空且不含本租户 → off（SCOPE_MISS_TENANT）
    - **P5** 该开关的规则集白名单非空且 rule_set_id 不在表内（含 None）→ off
      （SCOPE_MISS_RULE_SET / SCOPE_MISS_RULE_SET_NULL）
    - **P6** 命中白名单 → shadow 给 shadow、其余给 on（ALLOWLIST_TENANT /
      ALLOWLIST_RULE_SET），**跳过 canary 骰子**
    - **P7** ``mode=canary`` → 桶 < 比例 ? on（CANARY_HIT）: off（CANARY_MISS）
    - **P8** 其余 → ``effective = mode``（MODE）

    约定：``db is None`` 返回全 off 而不抛；有会话却没有租户 → ``ValueError``
    （与 :func:`get_setting` 的既有契约一致）。读取失败不 rollback，事务归调用方。
    """
    if db is None:
        return PipelineFlagsSnapshot.all_off(
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            read_status="no_db",
            reason=REASON_NO_DB,
        )
    if tenant_id is None:
        raise ValueError("读取流水线开关时必须提供 tenant_id")

    try:
        declared = _read_declared_flags(db, tenant_id)
    except Exception:
        # fail-closed：读不到配置时按"全部关闭"运行，绝不抛、绝不 rollback
        logger.warning(
            "%s：读取流水线开关失败，本次按全 off 记录（不 rollback，会话归调用方）",
            WARN_DB_ERROR,
            exc_info=True,
        )
        return PipelineFlagsSnapshot.all_off(
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            read_status="db_error",
            read_warnings=(WARN_DB_ERROR,),
            reason=REASON_DB_ERROR,
        )

    warnings: list[str] = []
    kill_switch = _truthy(declared.get(KILL_SWITCH_KEY, False))
    allow_full_on = _truthy(declared.get(ALLOW_FULL_ON_KEY, False))
    canary_percent = _resolve_percent(declared.get(CANARY_PERCENT_KEY, _MISSING), warnings)
    tenant_allowlist, tenant_allowlist_valid = _resolve_allowlist(
        declared.get(TENANT_ALLOWLIST_KEY, _MISSING), warnings
    )
    rule_set_allowlists = {
        key: _resolve_allowlist(declared.get(key, _MISSING), warnings)
        for key in RULE_SET_ALLOWLIST_KEYS
    }

    base_scope = dict(
        kill_switch=kill_switch,
        canary_percent=canary_percent,
        canonical_tenant=_canonical_uuid(tenant_id),
        canonical_rule_set=_canonical_uuid(rule_set_id) if rule_set_id is not None else None,
        tenant_allowlist=tenant_allowlist,
        tenant_allowlist_valid=tenant_allowlist_valid,
        bucket=_safe_bucket(tenant_id),
        warnings=warnings,
    )
    flags: dict[str, FlagResolution] = {}
    for key in MODE_KEYS:
        rule_set_allowlist, rule_set_allowlist_valid = rule_set_allowlists[
            f"{key}{RULE_SET_ALLOWLIST_SUFFIX}"
        ]
        flags[key] = _resolve_flag(
            key,
            declared.get(key, _MISSING),
            _FlagScope(
                rule_set_allowlist=rule_set_allowlist,
                rule_set_allowlist_valid=rule_set_allowlist_valid,
                **base_scope,
            ),
        )

    config_hash = _sha256_json(_config_payload(declared))
    snapshot_hash = _sha256_json(
        {
            "config_hash": config_hash,
            "tenant_id": _id_text(tenant_id),
            "rule_set_id": _id_text(rule_set_id),
            "flags": {
                key: [resolution.effective, resolution.reason]
                for key, resolution in flags.items()
            },
        }
    )
    return PipelineFlagsSnapshot(
        snapshot_version=SNAPSHOT_VERSION,
        config_hash=config_hash,
        snapshot_hash=snapshot_hash,
        captured_at=datetime.now(timezone.utc),
        tenant_id=_id_text(tenant_id),
        rule_set_id=_id_text(rule_set_id),
        read_status="ok",
        read_warnings=tuple(sorted(set(warnings))),
        kill_switch=kill_switch,
        allow_full_on=allow_full_on,
        canary_percent=canary_percent,
        tenant_allowlist=tenant_allowlist,
        rule_set_allowlists={
            key: value for key, (value, _valid) in rule_set_allowlists.items()
        },
        flags=MappingProxyType(flags),
    )
