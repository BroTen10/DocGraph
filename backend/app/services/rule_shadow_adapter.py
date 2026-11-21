# -*- coding: utf-8 -*-
"""Task E1.3：旧导入链路的影子写入适配器（领域中立）。

目标：**不改变旧结果**，同时把旧链路已经算出来的东西（原始材料哈希、LLM 原始解析结果、
旧缺陷、旧 ontology 声明、源行覆盖率、live rule 与候选的映射）投影成 E1.1/E1.2 的
``RuleSourceArtifact`` / ``RuleCompilationRun`` / ``CandidateRuleRevision`` / ``RuleFinding``，
给 E2 比较与替换提供数据底座。

硬约束（docs/DocGraph智能规则与证据架构重构-开发任务拆解.md §1.3 Shadow 硬约束）：

1. **零副作用**：只写 4 张影子表（artifact / run / candidate / finding），绝不修改
   live ``Rule``、``active_version_id``、正式 Neo4j 图谱、OCR 字段、正式审查结果、
   字段别名、正式 correction 计数、用户通知或人工队列。
2. **独立会话 + 显式 bind_tenant**：影子写入绝不与旧导入共用 session/事务。
3. **失败隔离**：``begin_shadow_import`` / ``finalize_shadow_import`` / ``abort_shadow_import``
   的任何异常都被吞掉并降级为 run failed + 指标 + warning；旧导入结果一字不变。
4. **不保存隐藏思维链**：快照列只放标识与哈希（模板 sha256 / 渲染 sha256 / 计数），
   键名避开 E1.1 的思维链黑名单；不存提示词正文、不存模型原始响应。
5. **零迁移**：本模块不新增列 / 表 / 枚举，``stats`` 的唯一写入者是
   ``rule_lifecycle_service.recompute_run_stats``。

模块结构（对应提交切分）：

- C1 **纯函数内核**（无 DB / 无时钟）：模式解析、请求构造、哈希与幂等键、
  ``raw_rules + defects + ontology + coverage`` → Candidate/Finding 的投影。
- C2 **事务编排与失败隔离**：artifact get-or-create、run 创建与推进、批量写、
  失败标记、读侧映射查询。
- C3（``rule_import_service`` / ``rule_import_task``）负责把 P0–P6 观测点接到这里。
"""

from __future__ import annotations

import copy
import hashlib
import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..models import CandidateRuleRevision, RuleCompilationRun, RuleSourceArtifact
from ..models.rule_lifecycle import (
    FINDING_SEVERITIES,
    FINDING_TARGET_KINDS,
    FINDING_TYPES,
    PROPOSAL_KINDS,
)
from . import rule_defects
from .refactor_metrics import record_event_safely, resolve_pipeline_version
from .rule_lifecycle_hash import (
    AST_SCHEMA_VERSION,
    canonical_json,
    canonical_text_block,
    hash_artifact_bytes,
    hash_canonical_ast,
    hash_text_block,
)
from .rule_lifecycle_service import (
    RUN_TERMINAL_STATUSES,
    recompute_run_stats,
    transition_candidate,
    transition_run,
    upsert_finding,
)

logger = logging.getLogger(__name__)


# ============================================================================
# C1-① 常量：单一真源
# ============================================================================

#: 本适配器的任务标识（写进 ``artifact.source_metadata.shadow.task``，供数据级回滚圈定）。
SHADOW_TASK_ID = "E1.3"

#: 幂等键 / 编译配置哈希的算法版本（算法一变就升版，避免新旧键混算）。
SHADOW_IDEMPOTENCY_VERSION = 1

#: 旧提取器的版本标识（``rule_source_artifacts.extractor_version``）。
SHADOW_EXTRACTOR_VERSION = "legacy-v1"

#: 规则生命周期开关（E0.3 的十个开关之一）。
LIFECYCLE_MODE_KEY = "rules.lifecycle_v2_mode"

#: 会让影子写入生效的**生效形态**（``canary`` 命中与 ``on`` 在 E1.3 一律降级为影子）。
SHADOW_WRITE_MODES: frozenset[str] = frozenset({"shadow", "on"})

#: 旧链路解析器快照（进编译配置哈希；Q6 裁决：chunk 数与渲染后的提示词**不进**）。
SHADOW_PARSER_SNAPSHOT: dict[str, Any] = {
    "kind": "legacy_single_pass",
    "split_version": 1,
    "max_chunk_chars": 2000,
}

#: 影子调用的可观测阶段 / 事件（复用 E0.1 词表，零词汇变更，见 Q4 裁决）。
SHADOW_METRIC_STAGE = "import"
SHADOW_METRIC_OK = "import_summary"
SHADOW_METRIC_FAILURE = "import_failure"

#: 影子候选 / Finding 的 ``source_metadata`` 标记（E2.7 发布前据此拒绝影子 artifact）。
SHADOW_METADATA_KEY = "shadow"


# ============================================================================
# C1-② 模式解析（纯函数，绝不读设置）
# ============================================================================


def _flag_entry(payload: Any) -> Any:
    """从各种形态的开关快照里取出 ``rules.lifecycle_v2_mode`` 的条目。"""

    if payload is None:
        return None
    if hasattr(payload, "flag"):  # PipelineFlagsSnapshot（鸭子类型，避免反向依赖）
        try:
            return payload.flag(LIFECYCLE_MODE_KEY)
        except Exception:  # pragma: no cover - 快照实现不应抛
            return None
    if isinstance(payload, Mapping):
        for container_key in ("flags", "modes", "effective"):
            inner = payload.get(container_key)
            if isinstance(inner, Mapping) and LIFECYCLE_MODE_KEY in inner:
                return inner[LIFECYCLE_MODE_KEY]
        if LIFECYCLE_MODE_KEY in payload:
            return payload[LIFECYCLE_MODE_KEY]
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


def resolve_shadow_mode(flags_snapshot: Any) -> str:
    """把开关快照解析为**影子写入模式**：``"off"`` 或 ``"shadow"``。

    纯函数：不读设置、不开会话、不写行、不抛异常。判定顺序（fail-closed）：

    1. 快照为空 / 缺 key / 值非法 / 类型不认识 → ``"off"``（默认关闭）；
    2. 显式 Kill Switch → ``"off"``（``get_pipeline_flags`` 已把 effective 压成 off，
       这里只是对"声明快照"再兜一层）；
    3. 生效形态 ``shadow`` → ``"shadow"``；
    4. 生效形态 ``canary`` 命中 / ``on`` → ``"shadow"`` + warning：V2 读路径尚未接入
       （E2/E3），本次仍只写影子数据，绝不改变旧结果。
    """

    if _kill_switch_on(flags_snapshot):
        return "off"
    effective = _entry_effective(_flag_entry(flags_snapshot))
    if effective in (None, "off", "disabled", "false", "0"):
        return "off"
    if effective == "shadow":
        return "shadow"
    if effective in ("on", "canary"):
        logger.warning(
            "lifecycle_v2_mode=%s 但 V2 读路径尚未接入（E2/E3），本次仍写影子数据",
            effective,
        )
        return "shadow"
    # 未知声明值：fail-closed（与 get_pipeline_flags 的非法值处理一致）
    return "off"


# ============================================================================
# C1-③ 请求构造
# ============================================================================


@dataclass(frozen=True)
class ShadowImportRequest:
    """一次影子导入所需的全部输入（由入口层构造，适配器不再回读业务状态）。"""

    tenant_id: uuid.UUID
    rule_set_id: uuid.UUID
    source_type: str
    file_name: str
    content_hash: str
    storage_ref: str | None = None
    source_metadata: Mapping[str, Any] = field(default_factory=dict)
    flags_snapshot: Mapping[str, Any] = field(default_factory=dict)
    correlation_id: str | None = None
    pipeline_version: str | None = None
    task_id: str | None = None

    @property
    def mode(self) -> str:
        return resolve_shadow_mode(self.flags_snapshot)

    @property
    def enabled(self) -> bool:
        return self.mode in SHADOW_WRITE_MODES


def _string_list(value: Any, *, limit: int = 32) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    out: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text[:120])
        if len(out) >= limit:
            break
    return out


def _extraction_warnings(value: Any, *, limit: int = 10) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    out: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text:
            out.append(text[:200])
        if len(out) >= limit:
            break
    return out


def build_source_metadata_from_document(
    document: Any,
    *,
    filename: str,
    content_hash: str,
    file_ext: str | None = None,
) -> dict[str, Any]:
    """把提取器的结构化事实折成 ``RuleSourceArtifact.source_metadata``（**绝不放正文**）。

    只保留：文件类型 / 提取器版本 / 文本长度与哈希 / 源行数 / 工作表名与计数 /
    场景声明 / 术语条数 / 提取告警。**不放**表头、单元格值、规则原文、
    提示词或模型原始响应。
    """

    metadata = getattr(document, "metadata", None)
    metadata = metadata if isinstance(metadata, Mapping) else {}
    text = str(getattr(document, "text", "") or "")
    source_rows = getattr(document, "source_rows", None)
    source_rows = source_rows if isinstance(source_rows, (list, tuple)) else []
    warnings = getattr(document, "warnings", None)

    sheets = metadata.get("sheets")
    sheets = sheets if isinstance(sheets, (list, tuple)) else []
    glossary = metadata.get("glossary")
    glossary = glossary if isinstance(glossary, (list, tuple)) else []
    notes = metadata.get("notes")
    notes = notes if isinstance(notes, (list, tuple)) else []

    return {
        SHADOW_METADATA_KEY: {"task": SHADOW_TASK_ID, "mode": "shadow"},
        "extractor": {
            "name": "legacy_document_extract",
            "version": SHADOW_EXTRACTOR_VERSION,
            "file_ext": file_ext,
        },
        "file_name": str(filename or "")[:255],
        "file_type": metadata.get("file_type"),
        "text_chars": len(text),
        "text_sha256": hash_text_block(text) if text else None,
        "source_row_count": len(source_rows),
        "sheet_count": len(sheets),
        "sheets": _string_list([s.get("sheet") for s in sheets if isinstance(s, Mapping)]),
        "skipped_sheets": _string_list(metadata.get("skipped_sheets")),
        "fallback_sheets": _string_list(metadata.get("fallback_sheets")),
        "scenario_declared": metadata.get("scenario"),
        "glossary_count": len(glossary),
        "notes_count": len(notes),
        "extraction_warnings": _extraction_warnings(warnings),
    }


def build_shadow_request_from_document(
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    file_path: str,
    filename: str,
    document: Any,
    flags_snapshot: Any,
    correlation_id: str | None = None,
    pipeline_version: str | None = None,
    task_id: str | None = None,
) -> ShadowImportRequest | None:
    """**文件入口**的请求构造：``off`` 时返回 ``None``（不读文件、不开会话、不写行）。

    ``content_hash`` 用**原始文件字节**（``hash_artifact_bytes``），不用提取后文本：
    后者属于 ``extractor_version`` 维度，提取器一升级就会把同一份文件算成不同材料。
    ``storage_ref`` 恒为 ``None``——临时文件在任务结束时被 unlink，
    指向它会是一条假引用；可追溯性由 ``content_hash`` + ``source_metadata.text_sha256`` 保证。
    """

    try:
        if resolve_shadow_mode(flags_snapshot) not in SHADOW_WRITE_MODES:
            return None
    except Exception:  # pragma: no cover - 模式解析是纯函数，理论上不抛
        logger.warning("解析影子写入模式失败，本次不写影子数据", exc_info=True)
        return None

    try:
        with open(file_path, "rb") as handle:
            content_hash = hash_artifact_bytes(handle.read())
    except Exception:
        logger.warning("读取原始文件字节失败，本次不写影子数据: %s", filename, exc_info=True)
        return None

    ext = ""
    if "." in str(filename or ""):
        ext = str(filename).rsplit(".", 1)[1].strip().lower()
    try:
        source_metadata = build_source_metadata_from_document(
            document, filename=filename, content_hash=content_hash, file_ext=ext or None
        )
    except Exception:  # pragma: no cover - 元数据折算是纯函数
        logger.warning("构造影子 source_metadata 失败，降级为空元数据", exc_info=True)
        source_metadata = {SHADOW_METADATA_KEY: {"task": SHADOW_TASK_ID, "mode": "shadow"}}

    return ShadowImportRequest(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        source_type="upload_file",
        file_name=str(filename or "")[:512],
        content_hash=content_hash,
        storage_ref=None,
        source_metadata=source_metadata,
        flags_snapshot=flags_snapshot if isinstance(flags_snapshot, Mapping) else {},
        correlation_id=correlation_id,
        pipeline_version=pipeline_version,
        task_id=task_id,
    )


def build_shadow_request_from_text(
    *,
    db: Any,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    raw_text: str,
    correlation_id: str | None = None,
) -> ShadowImportRequest | None:
    """**文本入口**（粘贴规则清单）的请求构造：``off`` 时返回 ``None``。

    开关一次性读取并整份进快照（运行中不漂移）；读取失败由 ``get_pipeline_flags``
    自己 fail-closed 为全 off，本函数再兜一层异常，绝不影响旧导入。
    """

    try:
        from .settings_service import get_pipeline_flags

        snapshot = get_pipeline_flags(db, tenant_id, rule_set_id=rule_set_id)
    except Exception:
        logger.warning("读取流水线开关失败，本次不写影子数据", exc_info=True)
        return None

    try:
        if resolve_shadow_mode(snapshot) not in SHADOW_WRITE_MODES:
            return None
        text = str(raw_text or "")
        return ShadowImportRequest(
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            source_type="pasted_text",
            file_name="pasted_text",
            content_hash=hash_text_block(text) if text else hash_text_block(""),
            storage_ref=None,
            source_metadata={
                SHADOW_METADATA_KEY: {"task": SHADOW_TASK_ID, "mode": "shadow"},
                "extractor": {
                    "name": "pasted_text",
                    "version": SHADOW_EXTRACTOR_VERSION,
                    "file_ext": None,
                },
                "file_type": "text",
                "text_chars": len(text),
                "text_sha256": hash_text_block(text) if text else None,
                "source_row_count": 0,
                "sheet_count": 0,
                "extraction_warnings": [],
            },
            flags_snapshot=_snapshot_payload(snapshot),
            correlation_id=correlation_id,
            pipeline_version=resolve_pipeline_version("import"),
        )
    except Exception:  # pragma: no cover - 请求构造失败一律降级为"不写影子"
        logger.warning("构造影子请求失败，本次不写影子数据", exc_info=True)
        return None


def _snapshot_payload(snapshot: Any) -> dict[str, Any]:
    """把 ``PipelineFlagsSnapshot`` 折成 **E0.1 扁平快照**（与任务表同一形状）。

    形状刻意与 ``refactor_metrics.capture_feature_flags_snapshot`` 输出一致：
    ``{"schema", "source", "captured_at", "flags": {key: effective}}``——
    这样文件入口（用任务启动时捕获的快照）与文本入口写进 run 的快照可以直接对账。
    """

    flat = _snapshot_to_flat(snapshot)
    if not flat:
        return {}
    captured = getattr(snapshot, "captured_at", None)
    return {
        "schema": 1,
        "source": "provider",
        "captured_at": captured.isoformat() if hasattr(captured, "isoformat") else None,
        "flags": flat,
    }


def _snapshot_to_flat(snapshot: Any) -> dict[str, Any]:
    """把 ``PipelineFlagsSnapshot`` 折成可 JSON 化的扁平 ``{key: effective}`` 快照。"""

    if snapshot is None:
        return {}
    if isinstance(snapshot, Mapping):
        return dict(snapshot)
    effective_map = getattr(snapshot, "effective_map", None)
    if callable(effective_map):
        try:
            flat = effective_map()
        except Exception:  # pragma: no cover
            return {}
        if isinstance(flat, Mapping):
            return {str(key): str(value) for key, value in flat.items()}
    return {}


# ============================================================================
# C1-④ 快照构造（只存标识与哈希，绝不存正文 / 思维链）
# ============================================================================


def _sha256_text(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def skill_identity(skill: Any) -> dict[str, Any]:
    """Skill 的身份摘要（content 只留 sha256，正文不进快照）。"""

    content = getattr(skill, "content", None)
    scenario = getattr(skill, "scenario", None)
    priority = getattr(skill, "priority", None)
    try:
        priority_value: int | None = int(priority)
    except (TypeError, ValueError):
        priority_value = None
    return {
        "id": str(getattr(skill, "id", "") or ""),
        "name": str(getattr(skill, "name", "") or "")[:100],
        "priority": priority_value,
        "is_builtin": bool(getattr(skill, "is_builtin", False)),
        "scenario": str(scenario) if scenario else None,
        "content_sha256": _sha256_text(canonical_json(content if isinstance(content, Mapping) else {})),
    }


def build_model_snapshot(llm: Any, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """模型调用快照：**绝不含 api_key**；``chunk_calls`` 由 finalize 落定。"""

    options = dict(params or {})
    base_url = str(getattr(llm, "base_url", "") or "")
    host = urlparse(base_url).netloc or None
    return {
        "client": type(llm).__name__,
        "model": str(getattr(llm, "model", "") or "") or None,
        "base_url_host": host,
        "temperature": options.get("temperature"),
        "max_tokens": options.get("max_tokens"),
        "disable_thinking": bool(options.get("disable_thinking", False)),
        "response_format": options.get("response_format"),
        "chunk_calls": 0,
    }


def build_prompt_snapshot(
    *,
    system_template: str | None = None,
    user_template: str | None = None,
    system_content: str | None = None,
    chunk_calls: int | None = None,
) -> dict[str, Any]:
    """提示词快照：**模板 sha256 + 渲染后的 system sha256**，不存任何提示词正文。

    Q6 裁决：渲染后的提示词只进本快照（供复现与漂移观测），**不进**编译配置哈希。
    """

    templates: dict[str, Any] = {}
    if system_template is not None:
        templates["rule_import.system"] = {"sha256": _sha256_text(system_template)}
    if user_template is not None:
        templates["rule_import.user"] = {"sha256": _sha256_text(user_template)}
    snapshot: dict[str, Any] = {"templates": templates}
    if system_content is not None:
        digest = _sha256_text(system_content)
        snapshot["rendered_system_sha256"] = [digest]
        snapshot["system_prompt_variants"] = [
            {"sha256": digest, "chars": len(system_content)}
        ]
    if chunk_calls is not None:
        snapshot["chunk_calls"] = int(chunk_calls)
    return snapshot


# ============================================================================
# C1-⑤ 哈希与幂等键
# ============================================================================


def compute_compiler_config_hash(
    *,
    pipeline_version: str | None,
    model_snapshot: Mapping[str, Any] | None,
    prompt_snapshot: Mapping[str, Any] | None,
    skill_snapshot: Sequence[Mapping[str, Any]] | None,
) -> str:
    """编译器配置哈希：只描述"编译配置"，与租户 / 规则集 / 材料内容无关。

    **不含**：api_key（绝不）、feature flags（否则 off↔shadow 切换会把同一份文件
    算成两次不同编译）、chunk 数与渲染后的提示词正文（Q6 裁决）。
    """

    model = model_snapshot if isinstance(model_snapshot, Mapping) else {}
    prompts = prompt_snapshot if isinstance(prompt_snapshot, Mapping) else {}
    templates = prompts.get("templates")
    templates = templates if isinstance(templates, Mapping) else {}

    def _template_digest(key: str) -> Any:
        entry = templates.get(key)
        if isinstance(entry, Mapping):
            return entry.get("sha256")
        return entry if isinstance(entry, str) else None

    payload = {
        "v": SHADOW_IDEMPOTENCY_VERSION,
        "pipeline_version": str(pipeline_version or ""),
        "parser": dict(SHADOW_PARSER_SNAPSHOT),
        "model": {
            key: model.get(key)
            for key in (
                "client",
                "model",
                "base_url_host",
                "temperature",
                "max_tokens",
                "disable_thinking",
                "response_format",
            )
        },
        "prompts": {
            "rule_import.system": {"sha256": _template_digest("rule_import.system")},
            "rule_import.user": {"sha256": _template_digest("rule_import.user")},
        },
        "skills": [
            {
                "id": str(item.get("id") or ""),
                "name": str(item.get("name") or ""),
                "priority": item.get("priority"),
                "is_builtin": bool(item.get("is_builtin")),
                "scenario": item.get("scenario"),
                "content_sha256": item.get("content_sha256"),
            }
            for item in (skill_snapshot or [])
            if isinstance(item, Mapping)
        ],
    }
    return _sha256_text(canonical_json(payload))


def compute_idempotency_key(
    *,
    tenant_id: uuid.UUID | str,
    rule_set_id: uuid.UUID | str,
    content_hash: str,
    compiler_config_hash: str,
) -> str:
    """幂等键：``tenant + rule_set + source_hash + compiler_config_hash``（Q3 裁决）。"""

    payload = {
        "v": SHADOW_IDEMPOTENCY_VERSION,
        "tenant_id": str(tenant_id),
        "rule_set_id": str(rule_set_id),
        "source_hash": str(content_hash or ""),
        "compiler_config_hash": str(compiler_config_hash or ""),
    }
    return _sha256_text(canonical_json(payload))


# ============================================================================
# C1-⑥ 旧规则 → 规范化 AST 投影（纯函数，只用 AST 白名单键）
# ============================================================================


@dataclass(frozen=True)
class LegacyRuleView:
    """旧导入链路里一条规则的**可投影视图**（P2 从循环内状态构造一次，供 P3/P4/P6 复用）。"""

    rule_index: int
    rule_text: str = ""
    doc_type: str = ""
    check_category: str = ""
    scenario: str | None = None
    scope: Mapping[str, Any] | None = None
    intents: Sequence[str] = ()
    structure: Mapping[str, Any] | None = None
    raw_structure: Mapping[str, Any] | None = None
    tolerance: Mapping[str, Any] | None = None
    priority: int = 100
    confidence: float | None = None
    source_ref: str | None = None
    chunk_index: int | None = None
    chunk_text_sha256: str | None = None
    source_row: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class LegacyRuleProjection:
    """一条旧规则的 V2 投影：规范化 AST + 内容指纹 + 来源引用 + 未编译原因。"""

    canonical_ast: dict[str, Any]
    fingerprint: str
    source_refs: list[dict[str, Any]]
    legacy_reason: str | None = None


#: Tier A：断言可直接确定性执行；Tier A′：存在性要求（requirement）；Tier B：只能语义执行。
TIER_COMPARE = "A"
TIER_REQUIRE = "A_prime"
TIER_SEMANTIC = "B"

LEGACY_REASON_MULTI_OBLIGATION = "multi_obligation"
LEGACY_REASON_UNSTRUCTURED = "unstructured_rule"


def _as_mapping(value: Any) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


def _assertion_of(structure: Any) -> Mapping[str, Any] | None:
    block = _as_mapping(structure)
    if block is None:
        return None
    return _as_mapping(block.get("assertion"))


def _requirement_items(*structures: Any) -> list[Any]:
    """取 ``requirement.items``（兼容 ``requirement`` 直接是列表的旧写法）。"""

    for structure in structures:
        block = _as_mapping(structure)
        if block is None:
            continue
        requirement = block.get("requirement")
        if isinstance(requirement, Mapping):
            items = requirement.get("items")
            if isinstance(items, list) and items:
                return list(items)
        elif isinstance(requirement, list) and requirement:
            return list(requirement)
    return []


def _text_of(value: Any) -> str:
    return str(value or "").strip()


def _side_ref(side: Any) -> dict[str, Any]:
    block = _as_mapping(side) or {}
    out: dict[str, Any] = {}
    doc_type = _text_of(block.get("doc_type"))
    field_name = _text_of(block.get("field"))
    if doc_type:
        out["doc_type"] = doc_type
    if field_name:
        out["field"] = field_name
    return out


def _rule_tier(view: LegacyRuleView) -> str:
    """确定性判定，**无任何业务字面量**（只看结构形状）。"""

    assertion = _assertion_of(view.structure) or _assertion_of(view.raw_structure)
    if assertion is not None:
        operator = assertion.get("operator")
        source = _as_mapping(assertion.get("source")) or {}
        target = _as_mapping(assertion.get("target")) or {}
        if (
            isinstance(operator, str)
            and operator.strip()
            and _text_of(source.get("field"))
            and _text_of(target.get("field"))
        ):
            return TIER_COMPARE
    if _requirement_items(view.structure, view.raw_structure):
        return TIER_REQUIRE
    return TIER_SEMANTIC


def _normalize_clause_list(value: Any) -> list[Any]:
    """把 condition / exceptions 折成列表：dict 原样、str → ``{"text": s}``、None 省略。"""

    if value is None:
        return []

    def _one(item: Any) -> Any:
        if item is None:
            return None
        if isinstance(item, Mapping):
            return copy.deepcopy(dict(item))
        if isinstance(item, str):
            text = item.strip()
            return {"text": text} if text else None
        return {"text": str(item)}

    if isinstance(value, Mapping):
        return [copy.deepcopy(dict(value))]
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            normalized = _one(item)
            if normalized is not None:
                out.append(normalized)
        return out
    normalized = _one(value)
    return [normalized] if normalized is not None else []


def _intents_with_category(intents: Any, check_category: str) -> list[str]:
    """意图归一化：首项恒为 ``check_category``（旧链路的派生标签口径）。"""

    out: list[str] = []
    category = _text_of(check_category)
    if category:
        out.append(category)
    if isinstance(intents, (list, tuple)):
        for item in intents:
            text = _text_of(item)
            if text and text not in out:
                out.append(text)
    return out


def project_legacy_rule(
    view: LegacyRuleView,
    *,
    artifact_id: uuid.UUID | str,
    run_id: uuid.UUID | str | None = None,
    atomic_id: str | None = None,
    provenance_origin: str | None = None,
) -> LegacyRuleProjection:
    """把旧链路的规则视图投影成 V2 规范化 AST（**只写 AST 白名单内的顶层键**）。

    ``run_id`` / ``atomic_id`` / ``provenance_origin`` 三个关键字参数是 E1.4
    （存量规则回填）加入的**向后兼容**入口，默认值 == E1.3 的既有行为（逐字节不变）：

    - ``run_id=None``：不引用任何 ``RuleCompilationRun``（E1.4 为存量回填，没有编译运行），
      ``source_refs[0].run_id`` 落 ``None``（该键不参与哈希）；
    - ``atomic_id=None``：沿用 ``f"legacy.{rule_index}"``；E1.4 传
      ``f"legacy.rule.{rule.id}"`` 以便从修订反查 live 规则；
    - ``provenance_origin=None``：沿用 ``"legacy_shadow_import"``；E1.4 传
      ``"legacy_backfill"``。

    三个参数都只影响 **UNHASHED** 键（``source_refs`` / ``atomic_id`` / ``provenance``），
    因此 ``fingerprint`` 与调用方是否传它们无关。

    - ``schema_version`` 固定为 :data:`AST_SCHEMA_VERSION`；
    - ``statement`` = 规则原文（空则省略）；
    - Tier A：``subject``/``object`` 取自 ``structure.assertion.{source,target}``，
      ``obligation="compare"`` + 原样 ``operator``；
    - Tier A′：``obligation="require"``，``subject.doc_type`` 退化为
      ``requirement.items[0].doc_type`` / ``view.doc_type``，``evidence_requirements``
      原样保留 ``requirement.items``；
    - Tier B：``obligation="semantic"`` + ``legacy_uncompiled=True``；
    - ``quantifier/at_least_n/aggregate/currency/unit/group_id/group_kind`` **一律不写**
      （旧链路没有这些信息，禁止臆造）；
    - 不参与哈希的 ``atomic_id`` / ``source_refs`` / ``provenance`` / ``metadata``
      只承载身份与出处，**不影响 fingerprint**。
    """

    tier = _rule_tier(view)
    raw_structure = _as_mapping(view.raw_structure) or {}
    structure = _as_mapping(view.structure) or {}
    assertion = _assertion_of(view.structure) or _assertion_of(view.raw_structure)
    requirement_items = _requirement_items(view.structure, view.raw_structure)
    multi_obligation = assertion is not None and bool(requirement_items)

    ast: dict[str, Any] = {"schema_version": AST_SCHEMA_VERSION}

    statement = _text_of(view.rule_text)
    if statement:
        ast["statement"] = statement

    if tier == TIER_COMPARE and assertion is not None:
        subject = _side_ref(assertion.get("source"))
        if not subject:
            doc_type = _text_of(view.doc_type)
            if doc_type:
                subject = {"doc_type": doc_type}
        obj = _side_ref(assertion.get("target"))
        if subject:
            ast["subject"] = subject
        if obj:
            ast["object"] = obj
        ast["obligation"] = "compare"
        operator = _text_of(assertion.get("operator"))
        if operator:
            ast["operator"] = operator
    elif tier == TIER_REQUIRE:
        first_doc_type = ""
        first_item = _as_mapping(requirement_items[0]) if requirement_items else None
        if first_item is not None:
            first_doc_type = _text_of(first_item.get("doc_type"))
        doc_type = first_doc_type or _text_of(view.doc_type)
        if doc_type:
            ast["subject"] = {"doc_type": doc_type}
        ast["obligation"] = "require"
        if requirement_items:
            ast["evidence_requirements"] = copy.deepcopy(requirement_items)
    else:
        doc_type = _text_of(view.doc_type)
        if doc_type:
            ast["subject"] = {"doc_type": doc_type}
        ast["obligation"] = "semantic"

    for ast_key, source_key in (("condition", "condition"), ("exceptions", "exceptions")):
        raw_value = raw_structure.get(source_key)
        if raw_value in (None, "", [], {}):
            raw_value = structure.get(source_key)
        clauses = _normalize_clause_list(raw_value)
        if clauses:
            ast[ast_key] = clauses

    tolerance = view.tolerance if isinstance(view.tolerance, Mapping) else {}
    if tolerance:
        ast["tolerance"] = copy.deepcopy(dict(tolerance))

    intents = _intents_with_category(view.intents, view.check_category)
    if intents:
        ast["intents"] = intents

    ast["execution_hint"] = "deterministic" if tier in (TIER_COMPARE, TIER_REQUIRE) else "semantic"

    legacy_reason: str | None = None
    if multi_obligation:
        ast["legacy_uncompiled"] = True
        legacy_reason = LEGACY_REASON_MULTI_OBLIGATION
    elif tier == TIER_SEMANTIC:
        ast["legacy_uncompiled"] = True
        legacy_reason = LEGACY_REASON_UNSTRUCTURED

    ast["atomic_id"] = _text_of(atomic_id) or f"legacy.{int(view.rule_index)}"
    source_refs = [
        {
            "artifact_id": str(artifact_id),
            "run_id": str(run_id) if run_id is not None else None,
            "source_key": _text_of(view.source_ref) or f"rule.{int(view.rule_index)}",
            "chunk_index": view.chunk_index,
            "text_sha256": view.chunk_text_sha256,
        }
    ]
    ast["source_refs"] = source_refs
    ast["metadata"] = {
        "legacy_schema": {
            "tier": tier,
            "has_assertion": assertion is not None,
            "has_requirement": bool(requirement_items),
            "has_condition": bool(_normalize_clause_list(raw_structure.get("condition") or structure.get("condition"))),
            "has_exceptions": bool(_normalize_clause_list(raw_structure.get("exceptions") or structure.get("exceptions"))),
            "assertion_operator": _text_of(assertion.get("operator")) if assertion else None,
        },
        "tolerance_schema": sorted(str(key) for key in tolerance),
        "legacy_reason": legacy_reason,
        "check_category": _text_of(view.check_category) or None,
        "scenario": view.scenario,
        "priority": view.priority,
        "confidence": view.confidence,
    }
    ast["provenance"] = {
        "origin": _text_of(provenance_origin) or "legacy_shadow_import",
        "task": SHADOW_TASK_ID,
        "legacy": {
            "rule_index": int(view.rule_index),
            "outcome": None,
            "live_rule_id": None,
            "live_rule_code": None,
            "merged_into_rule_id": None,
            "live_rule_status": None,
            "live_rule_enabled": None,
            "legacy_error": None,
            "source_ref": _text_of(view.source_ref) or None,
        },
    }

    return LegacyRuleProjection(
        canonical_ast=ast,
        fingerprint=hash_canonical_ast(ast),
        source_refs=source_refs,
        legacy_reason=legacy_reason,
    )


# ============================================================================
# C1-⑦ 旧缺陷 → Finding（映射从 rule_defects.py 实读，不照抄猜测）
# ============================================================================


#: 旧链路**已知**缺陷类型 → V2 Finding 类型（同值映射 + 两处语义升级）。
#:
#: 词表来源（实读，非猜测）：
#: - ``backend/app/schemas/rule.py`` 的 ``DefectItem.type`` 描述（9 值，与 LLM 提示词一致）；
#: - ``rule_import_service`` 自己在导入期补的两类：``unknown_field``（未登记字段）、
#:   ``modeling_risk``（契约体检）。
LEGACY_DEFECT_TYPE_MAP: dict[str, str] = {
    "ambiguous_reference": "ambiguous_reference",
    "incomplete_condition": "incomplete_condition",
    "missing_value": "missing_value",
    "contradiction": "contradiction",
    "uncertainty": "uncertainty",
    "format_violation": "format_violation",
    "logical_contradiction": "logical_contradiction",
    "boundary_overlap": "boundary_overlap",
    "redundant": "redundant",
    "unknown_field": "executability_violation",
    "modeling_risk": "executability_violation",
}

#: 逐类型原因码（同值映射一律 ``legacy_<type>``；语义升级的两类给专用原因码）。
LEGACY_DEFECT_REASON_CODES: dict[str, str] = {
    **{legacy: f"legacy_{legacy}" for legacy in LEGACY_DEFECT_TYPE_MAP},
    "unknown_field": "field_not_registered_in_template",
    "modeling_risk": "legacy_modeling_risk",
}

#: 阻塞性覆盖（未列出的类型按旧链路的"实质缺陷"口径推导，见 ``_legacy_defect_blocking``）。
LEGACY_DEFECT_BLOCKING_OVERRIDES: dict[str, bool] = {
    "unknown_field": False,
    "modeling_risk": True,
}

#: 映射失败时的降级目标（自由值 / 新增类型一律走这里，绝不静默丢弃）。
LEGACY_DEFECT_UNMAPPED_TYPE = "uncertainty"
LEGACY_DEFECT_UNMAPPED_REASON = "legacy_defect_unmapped"


@dataclass(frozen=True)
class FindingDraft:
    """一条待写入的 Finding（纯数据，落库由 C2 的 ``upsert_finding`` 负责）。"""

    finding_type: str
    reason_code: str
    severity: str
    blocking: bool
    target_kind: str
    target_ref: str
    discriminator: str | None = None
    evidence: tuple[dict[str, Any], ...] = ()
    impact: dict[str, Any] = field(default_factory=dict)
    proposals: tuple[dict[str, Any], ...] = ()
    recommended_action: str | None = None
    candidate_no: int | None = None


def _legacy_defect_blocking(legacy_type: str, severity: str) -> bool:
    """沿用旧链路的"实质缺陷"口径（``rule_defects``）：冲突类或 error/warning 阻塞。"""

    override = LEGACY_DEFECT_BLOCKING_OVERRIDES.get(legacy_type)
    if override is not None:
        return override
    return legacy_type in rule_defects.CONFLICT_TYPES or severity in rule_defects.BLOCKING_SEVERITIES


def _defect_rule_index(defect: Any) -> Any:
    """旧缺陷条目上的 ``rule_index``（0 基全局下标；缺失为 ``None``）。"""

    if isinstance(defect, Mapping):
        return defect.get("rule_index")
    return getattr(defect, "rule_index", None)


def _defect_description(defect: Any) -> str:
    if isinstance(defect, Mapping):
        return str(defect.get("description") or "")
    return str(getattr(defect, "description", "") or "")


def _defect_type(defect: Any) -> str:
    if isinstance(defect, Mapping):
        return str(defect.get("type") or "").strip()
    return str(getattr(defect, "type", "") or "").strip()


def map_legacy_defect(
    *,
    defect: Any,
    rule_index: int | None,
    candidate_no: int | None,
    projection: LegacyRuleProjection | None,
    artifact: Any,
) -> FindingDraft:
    """旧 ``defects[]`` 的一条 → :class:`FindingDraft`。

    - 已知类型同值映射（``unknown_field`` / ``modeling_risk`` 升级为
      ``executability_violation``）；
    - 其它自由值降级为 ``uncertainty / legacy_defect_unmapped`` 并标
      ``impact.degraded_mapping=True``（**绝不静默丢缺陷**）；
    - 规则级 → ``target_kind="candidate"``、``target_ref=候选 AST 指纹``；
      批次级（``rule_index`` 为空）→ ``target_kind="run"``、
      ``target_ref=artifact.content_hash``、``discriminator=sha256(规范化描述)``。
    """

    legacy_type = _defect_type(defect) or "unknown"
    description = _defect_description(defect)
    severity = rule_defects.severity_of(defect)
    if severity not in FINDING_SEVERITIES:  # pragma: no cover - severity_of 已归一
        severity = "info"

    mapped_type = LEGACY_DEFECT_TYPE_MAP.get(legacy_type)
    degraded = mapped_type is None
    if degraded:
        mapped_type = LEGACY_DEFECT_UNMAPPED_TYPE
    reason_code = LEGACY_DEFECT_REASON_CODES.get(legacy_type) or LEGACY_DEFECT_UNMAPPED_REASON
    blocking = _legacy_defect_blocking(legacy_type, severity)

    description_sha256 = hash_text_block(canonical_text_block(description)) if description else None
    evidence = (
        {
            "kind": "legacy_defect",
            "ref": {
                "legacy_type": legacy_type,
                "rule_index": rule_index,
                "description": description[:500] or None,
                "text_sha256": description_sha256,
            },
        },
    )

    if rule_index is not None and projection is not None:
        target_kind = "candidate"
        target_ref = projection.fingerprint
        discriminator = None
    else:
        target_kind = "run"
        target_ref = str(getattr(artifact, "content_hash", "") or "")
        discriminator = _sha256_text(canonical_text_block(description)) if description else None

    return FindingDraft(
        finding_type=mapped_type,
        reason_code=reason_code,
        severity=severity,
        blocking=blocking,
        target_kind=target_kind,
        target_ref=target_ref,
        discriminator=discriminator,
        evidence=evidence,
        impact={"degraded_mapping": degraded, "legacy_type": legacy_type},
        proposals=(),
        recommended_action=None,
        candidate_no=candidate_no,
    )


def map_mixed_obligation_finding(
    *,
    projection: LegacyRuleProjection,
    candidate_no: int | None,
) -> FindingDraft | None:
    """混合 obligation（同时有 assertion 与 requirement）→ 非阻塞可执行性告警。"""

    if projection.legacy_reason != LEGACY_REASON_MULTI_OBLIGATION or candidate_no is None:
        return None
    return FindingDraft(
        finding_type="executability_violation",
        reason_code="legacy_multi_obligation_item",
        severity="warning",
        blocking=False,
        target_kind="candidate",
        target_ref=projection.fingerprint,
        discriminator=None,
        evidence=(
            {
                "kind": "legacy_structure",
                "ref": {"legacy_reason": LEGACY_REASON_MULTI_OBLIGATION, "rule_index": candidate_no},
            },
        ),
        impact={"degraded_mapping": False, "legacy_type": "multi_obligation"},
        proposals=(),
        recommended_action="recompile",
        candidate_no=candidate_no,
    )


# ============================================================================
# C1-⑧ 源行覆盖率 / ontology 声明 → Finding
# ============================================================================


def _source_row_index(source_rows: Any) -> dict[str, Mapping[str, Any]]:
    index: dict[str, Mapping[str, Any]] = {}
    if isinstance(source_rows, (list, tuple)):
        for row in source_rows:
            if not isinstance(row, Mapping):
                continue
            ref = str(row.get("source_ref") or "").strip()
            if ref:
                index[ref] = row
    return index


def _coverage_source(artifact: Any) -> str:
    """E2.2 的 ``source`` 维度：优先用 artifact 内容哈希（同字节 ⇒ 同 source ⇒ 跨运行稳定）。"""

    for attr in ("content_hash", "artifact_id"):
        value = getattr(artifact, attr, None)
        if value:
            return str(value)
    if isinstance(artifact, Mapping):
        for key in ("content_hash", "artifact_id"):
            if artifact.get(key):
                return str(artifact[key])
    return ""


def _coverage_block_materials(
    refs: Any, index: Mapping[str, Mapping[str, Any]]
) -> list[Any]:
    """legacy 覆盖缺口行 → E2.2 的**块素材**（id / 顺序 / 哈希一律由 E2.2 生成）。

    - ``locator`` 用 E2.2 的 xlsx 口径 ``xlsx:{sheet}!r{row}``；sheet/row 缺失时退化到
      原始 ``source_ref``（**不猜介质**，也不编造坐标）；
    - ``text`` 用行内结构化值的 canonical JSON（与旧 ``_source_block_ref`` 的哈希输入
      **同源**，因此 ``text_sha256`` 与旧实现的摘要逐字节一致）；
    - 不在这里造块 —— 建块层的 fail-closed 规则（空文本不成块、id 由顺序派生）只有一处。
    """

    from .rule_source_blocks import BlockMaterialItem

    materials: list[BlockMaterialItem] = []
    if not isinstance(refs, (list, tuple)):
        return materials
    for raw in refs:
        text_ref = str(raw or "").strip()
        if not text_ref:
            continue
        row = index.get(text_ref)
        payload = row.get("values") if isinstance(row, Mapping) else None
        sheet = str(row.get("sheet") or "").strip() if isinstance(row, Mapping) else ""
        number = row.get("row") if isinstance(row, Mapping) else None
        if payload is not None:
            text = canonical_json(payload)
        else:
            text = canonical_text_block(text_ref)
        if not text.strip():
            continue
        if sheet and isinstance(number, int):
            locator = f"xlsx:{sheet}!r{number}"
        else:
            locator = text_ref
        materials.append(
            BlockMaterialItem(
                kind="table_row" if sheet else "paragraph",
                locator=locator,
                text=text,
                sheet=sheet or None,
                row=number if isinstance(number, int) else None,
            )
        )
    return materials


def _draft_from_clause_map_finding(finding: Any) -> FindingDraft:
    """E2.2 的 :class:`ClauseMapFinding` → 影子链路的 :class:`FindingDraft`（逐字段搬运）。"""

    return FindingDraft(
        finding_type=str(getattr(finding, "finding_type", "uncertainty")),
        reason_code=str(getattr(finding, "reason_code", "") or ""),
        severity=str(getattr(finding, "severity", "warning")),
        blocking=bool(getattr(finding, "blocking", False)),
        target_kind=str(getattr(finding, "target_kind", "source_block")),
        target_ref=str(getattr(finding, "target_ref", "") or ""),
        discriminator=getattr(finding, "discriminator", None),
        evidence=tuple(
            item
            for item in (getattr(finding, "evidence", ()) or ())
            if isinstance(item, Mapping)
        ),
        impact=dict(getattr(finding, "impact", {}) or {}),
        proposals=tuple(
            item
            for item in (getattr(finding, "proposals", ()) or ())
            if isinstance(item, Mapping)
        ),
        recommended_action=getattr(finding, "recommended_action", None),
        candidate_no=None,
    )


def map_source_coverage(
    *,
    coverage: Mapping[str, Any] | None,
    source_rows: Any,
    artifact: Any,
) -> list[FindingDraft]:
    """源行覆盖率缺口 → Finding（**委托 E2.2 实现**，E2.2 §登记 ④）。

    - ``missing_rows``（源表有行但 LLM 没解析出规则）：合成块素材 → E2.2 建块 →
      :func:`~app.services.rule_source_blocks.build_coverage_findings`
      ⇒ ``source_uncovered`` / ``source_block_uncovered``，**阻塞**且
      ``recommended_action="recompile"``；
    - ``unexpected_rows``（LLM 返回了不存在的来源行）：E2.2 的
      :func:`~app.services.rule_source_blocks.build_unknown_ref_finding`
      ⇒ ``format_violation`` / ``source_ref_unknown``，非阻塞；
    - **已登记的后果**：``target_ref`` 由旧形状 ``{sheet}:{row}:{digest}``（3 段）改为
      E2.2 形状 ``{locator}:{text_sha256}``（2 段）⇒ 影子 Finding 的 fingerprint 会重建。
      影子链路不写 live ``rules``，因此 **live 零副作用**；``text_sha256`` 与旧 digest
      同源（同一 canonical JSON 输入），变化只在定位段。
    """

    if not isinstance(coverage, Mapping):
        return []
    from .rule_source_blocks import (
        build_coverage_findings,
        build_source_blocks,
        build_unknown_ref_finding,
    )

    index = _source_row_index(source_rows)
    source = _coverage_source(artifact)
    materials = _coverage_block_materials(coverage.get("missing_rows"), index)
    blocks = build_source_blocks(materials, source=source) if materials else []
    drafts = [_draft_from_clause_map_finding(item) for item in build_coverage_findings(blocks, source=source)]

    for ref in coverage.get("unexpected_rows") or []:
        text = str(ref or "").strip()
        if not text:
            continue
        drafts.append(
            _draft_from_clause_map_finding(build_unknown_ref_finding(source, text))
        )

    return drafts


#: ontology 声明的三类来源键（与 ``rule_import_service._merge_ontology`` 同源）。
ONTOLOGY_DECLARATION_KEYS: tuple[tuple[str, str], ...] = (
    ("doc_types", "doc_type"),
    ("fields", "field"),
    ("check_intents", "intent"),
)


def _projection_corpus(projection: LegacyRuleProjection) -> tuple[int | None, str]:
    """(candidate_no, 可检索文本)——只用于"声明了但没被引用"的观测计数。"""

    ast = projection.canonical_ast if isinstance(projection, LegacyRuleProjection) else {}
    provenance = ast.get("provenance")
    legacy = provenance.get("legacy") if isinstance(provenance, Mapping) else None
    candidate_no = legacy.get("rule_index") if isinstance(legacy, Mapping) else None
    parts = [
        str(ast.get("statement") or ""),
        canonical_json(ast.get("subject") or {}),
        canonical_json(ast.get("object") or {}),
        canonical_json(ast.get("intents") or []),
    ]
    return (candidate_no if isinstance(candidate_no, int) else None), " ".join(parts)


def map_ontology_declarations(
    *,
    ontology: Mapping[str, Any] | None,
    projections: Iterable[LegacyRuleProjection] | None = None,
) -> list[FindingDraft]:
    """旧 ``ontology`` 声明的新概念 → 每条一个 ``uncertainty / ontology_new_concept``。

    R3/Q1 裁决：不新增表、不扩 15 值词表，用 ``uncertainty`` 承载"声明了但尚未
    被引用/登记"的新概念——这样 E2.6 还能回看"声明过什么"，而不是静默丢弃。
    """

    if not isinstance(ontology, Mapping):
        return []
    corpus = [_projection_corpus(item) for item in (projections or ())]
    drafts: list[FindingDraft] = []
    for key, kind in ONTOLOGY_DECLARATION_KEYS:
        items = ontology.get(key)
        if not isinstance(items, (list, tuple)):
            continue
        for item in items:
            if not isinstance(item, Mapping):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            doc_type = str(item.get("doc_type") or "").strip()
            target_ref = f"{kind}.{doc_type + '.' if doc_type else ''}{name}"[:255]
            referenced = sum(1 for _no, text in corpus if name and name in text)
            drafts.append(
                FindingDraft(
                    finding_type="uncertainty",
                    reason_code="ontology_new_concept",
                    severity="info",
                    blocking=False,
                    target_kind="ontology",
                    target_ref=target_ref,
                    discriminator=None,
                    evidence=(
                        {
                            "kind": "ontology_declaration",
                            "ref": {
                                "declaration_kind": kind,
                                "name": name[:200],
                                "doc_type": doc_type or None,
                            },
                        },
                    ),
                    impact={
                        "degraded_mapping": False,
                        "declared_kind": kind,
                        "referenced_by_rule_count": referenced,
                    },
                    proposals=(),
                    recommended_action=None,
                    candidate_no=None,
                )
            )
    return drafts


# ============================================================================
# C1-⑨ 自检：投影 / 映射的词表守卫（生产侧只读，测试直接断言）
# ============================================================================


def legacy_defect_vocabulary() -> dict[str, Any]:
    """本模块对"旧缺陷词表"的完整声明（测试据此做覆盖性与合法性守卫）。"""

    return {
        "map": dict(LEGACY_DEFECT_TYPE_MAP),
        "reason_codes": dict(LEGACY_DEFECT_REASON_CODES),
        "unmapped_type": LEGACY_DEFECT_UNMAPPED_TYPE,
        "unmapped_reason": LEGACY_DEFECT_UNMAPPED_REASON,
    }


def assert_vocabulary_is_legal() -> None:
    """投影结果必须落在 E1.1 的 15 值词表 / 严重度 / 目标种类 / 提案词表内。"""

    for legacy, mapped in LEGACY_DEFECT_TYPE_MAP.items():
        if mapped not in FINDING_TYPES:
            raise AssertionError(f"legacy defect {legacy!r} → 未知 Finding 类型 {mapped!r}")
    if LEGACY_DEFECT_UNMAPPED_TYPE not in FINDING_TYPES:  # pragma: no cover - 常量自检
        raise AssertionError("降级 Finding 类型必须在 FINDING_TYPES 内")
    for severity in ("error", "warning", "info"):
        if severity not in FINDING_SEVERITIES:  # pragma: no cover
            raise AssertionError(f"未知严重度 {severity!r}")
    for kind in ("candidate", "run", "source_block", "ontology"):
        if kind not in FINDING_TARGET_KINDS:  # pragma: no cover
            raise AssertionError(f"未知 target_kind {kind!r}")
    if "recompile" not in PROPOSAL_KINDS:  # pragma: no cover
        raise AssertionError("recommended_action 词表缺少 recompile")


# ============================================================================
# C2-① 影子捕获对象（纯内存；落库只在 begin / finalize / abort 三处）
# ============================================================================


@dataclass(frozen=True)
class ShadowRunOutcome:
    """一次影子写入的终局（``finalize`` / ``abort`` 的返回值，绝不抛）。"""

    state: str  # off | duplicate | resolving | failed
    run_id: uuid.UUID | None = None
    artifact_id: uuid.UUID | None = None
    candidates: int = 0
    findings: int = 0
    blocking_open: int = 0
    error: str | None = None


@dataclass(frozen=True)
class LegacyRuleMapping:
    """旧 live rule ↔ V2 候选的映射（载体是候选 AST 的 ``provenance.legacy``）。"""

    candidate_id: uuid.UUID
    candidate_no: int
    fingerprint: str
    legacy_outcome: str | None
    live_rule_id: str | None
    live_rule_code: str | None
    merged_into_rule_id: str | None


@dataclass
class _RuleRecord:
    """一条旧规则在影子批次里的全部事实（内存态，finalize 时一次性落库）。"""

    view: LegacyRuleView
    projection: LegacyRuleProjection
    outcome: str
    candidate_status: str
    candidate_reason: str
    defects: list[Any] = field(default_factory=list)
    live_rule_id: str | None = None
    live_rule_code: str | None = None
    merged_into_rule_id: str | None = None
    live_status: str | None = None
    live_enabled: bool | None = None
    error: str | None = None
    findings: list[FindingDraft] = field(default_factory=list)


def _view_from_item(item: Any, *, rule_index: int) -> LegacyRuleView:
    """跳过/失败项也能投影：从 LLM 原始 item 里尽力抽取结构化事实。"""

    block = item if isinstance(item, Mapping) else {}
    structure = _as_mapping(block.get("structure"))
    return LegacyRuleView(
        rule_index=rule_index,
        rule_text=_text_of(block.get("rule_text")),
        doc_type=_text_of(block.get("doc_type")),
        check_category=_text_of(block.get("check_category")),
        raw_structure=structure,
        tolerance=_as_mapping(block.get("tolerance")) or {},
        source_ref=_text_of(block.get("source_ref") or block.get("source_row")) or None,
    )


def legacy_rule_view(
    *,
    rule_index: int,
    rule_text: str,
    doc_type: str = "",
    check_category: str = "",
    scenario: str | None = None,
    scope: Mapping[str, Any] | None = None,
    intents: Sequence[str] | None = None,
    structure: Mapping[str, Any] | None = None,
    raw_structure: Mapping[str, Any] | None = None,
    tolerance: Mapping[str, Any] | None = None,
    priority: int = 100,
    confidence: float | None = None,
    source_ref: str | None = None,
    chunk_index: int | None = None,
    chunk_text: str | None = None,
    source_row: Mapping[str, Any] | None = None,
) -> LegacyRuleView:
    """旧导入循环内状态 → :class:`LegacyRuleView`（P2 的唯一构造入口）。"""

    return LegacyRuleView(
        rule_index=int(rule_index),
        rule_text=str(rule_text or ""),
        doc_type=str(doc_type or ""),
        check_category=str(check_category or ""),
        scenario=scenario,
        scope=scope,
        intents=tuple(intents or ()),
        structure=structure,
        raw_structure=raw_structure,
        tolerance=tolerance or {},
        priority=int(priority) if isinstance(priority, int) else 100,
        confidence=confidence,
        source_ref=source_ref,
        chunk_index=chunk_index,
        chunk_text_sha256=hash_text_block(chunk_text) if isinstance(chunk_text, str) and chunk_text else None,
        source_row=source_row,
    )


class ShadowImportCapture:
    """一次旧导入的影子捕获器（纯内存；P0–P6 只往这里记事实）。

    ``off`` 时旧链路拿到的是 ``None``，所有插入点都 ``if capture is not None`` 短路，
    因此关闭态**零会话、零写入、零新查询**。
    """

    def __init__(
        self,
        *,
        tenant_id: uuid.UUID,
        rule_set_id: uuid.UUID,
        artifact_id: uuid.UUID,
        run_id: uuid.UUID,
        correlation_id: str | None = None,
        pipeline_version: str | None = None,
        task_id: str | None = None,
        artifact_content_hash: str | None = None,
        parser_snapshot: Mapping[str, Any] | None = None,
        model_snapshot: Mapping[str, Any] | None = None,
        prompt_snapshot: Mapping[str, Any] | None = None,
        skill_snapshot: Sequence[Mapping[str, Any]] | None = None,
        duplicate: bool = False,
    ) -> None:
        self.tenant_id = tenant_id
        self.rule_set_id = rule_set_id
        self.artifact_id = artifact_id
        self.run_id = run_id
        self.correlation_id = correlation_id
        self.pipeline_version = pipeline_version
        self.task_id = task_id
        self.artifact_content_hash = artifact_content_hash
        self.artifact_ref = _ArtifactRef(
            artifact_id=artifact_id, content_hash=artifact_content_hash
        )
        self.parser_snapshot: dict[str, Any] = dict(parser_snapshot or SHADOW_PARSER_SNAPSHOT)
        self.model_snapshot: dict[str, Any] = dict(model_snapshot or {})
        self.prompt_snapshot: dict[str, Any] = dict(prompt_snapshot or {})
        self.skill_snapshot: list[dict[str, Any]] = [
            dict(item) for item in (skill_snapshot or []) if isinstance(item, Mapping)
        ]
        self.duplicate = bool(duplicate)
        self.chunk_calls = 0
        self.records: list[_RuleRecord] = []
        self.batch_findings: list[FindingDraft] = []
        self.batch_defects: list[Any] = []
        self.ontology: dict[str, Any] = {}
        self.source_coverage: Mapping[str, Any] | None = None
        self.source_rows: list[Any] = []
        self.finished = False

    # ----- 观测点（P0–P6）-----

    def note_llm_call(
        self,
        *,
        system_content: str | None = None,
        user_template: str | None = None,
        system_template: str | None = None,
        model: Any = None,
        params: Mapping[str, Any] | None = None,
        chunk_total: int | None = None,
        chunk_index: int = 1,
    ) -> None:
        """P0：首个分段的提示词定稿。只存 sha256 与计数，**绝不存提示词正文**。"""

        if chunk_total is not None:
            self.chunk_calls = int(chunk_total)
        if model is not None:
            self.model_snapshot = build_model_snapshot(model, params)
        templates = self.prompt_snapshot.get("templates")
        templates = dict(templates) if isinstance(templates, Mapping) else {}
        if system_template is not None:
            templates["rule_import.system"] = {"sha256": _sha256_text(system_template)}
        if user_template is not None:
            templates["rule_import.user"] = {"sha256": _sha256_text(user_template)}
        self.prompt_snapshot["templates"] = templates
        if system_content is not None:
            digest = _sha256_text(system_content)
            variants = [
                item
                for item in (self.prompt_snapshot.get("system_prompt_variants") or [])
                if isinstance(item, Mapping) and item.get("sha256") != digest
            ]
            variants.append({"sha256": digest, "chars": len(system_content), "chunk_index": int(chunk_index)})
            self.prompt_snapshot["system_prompt_variants"] = variants
            self.prompt_snapshot["rendered_system_sha256"] = [item["sha256"] for item in variants]

    def note_skipped(self, *, rule_index: int, item: Any, error: str | None = None) -> None:
        """P1：文本与断言均为空 → 该候选 `rejected(candidate_invalid)`，不写 live 行。"""

        view = _view_from_item(item, rule_index=rule_index)
        self._append(
            _RuleRecord(
                view=view,
                projection=self._project(view),
                outcome="skipped",
                candidate_status="rejected",
                candidate_reason="candidate_invalid",
                error=str(error)[:2000] if error else None,
            )
        )

    def note_created(
        self,
        *,
        view: LegacyRuleView,
        defects: Sequence[Any] | None = None,
        live_rule_id: Any = None,
        live_rule_code: str | None = None,
        live_status: str | None = None,
        live_enabled: bool | None = None,
    ) -> None:
        """P4：`create_rule` 成功后按旧链路判定写候选状态（不重新判）。"""

        accepted = str(live_status or "") == "confirmed" and bool(live_enabled)
        self._append(
            _RuleRecord(
                view=view,
                projection=self._project(view),
                outcome="created",
                candidate_status="accepted" if accepted else "escalated",
                candidate_reason="candidate_validated" if accepted else "human_decision_required",
                defects=list(defects or ()),
                live_rule_id=str(live_rule_id) if live_rule_id is not None else None,
                live_rule_code=str(live_rule_code) if live_rule_code else None,
                live_status=str(live_status) if live_status else None,
                live_enabled=bool(live_enabled) if live_enabled is not None else None,
            )
        )

    def note_merged(
        self,
        *,
        view: LegacyRuleView,
        defects: Sequence[Any] | None = None,
        target_rule_id: Any = None,
        target_rule_code: str | None = None,
    ) -> None:
        """P3：同集合并到既有规则 → 该候选 `rejected(duplicate_of_existing_rule)`。"""

        projection = self._project(view)
        record = _RuleRecord(
            view=view,
            projection=projection,
            outcome="merged",
            candidate_status="rejected",
            candidate_reason="duplicate_of_existing_rule",
            defects=list(defects or ()),
            live_rule_id=str(target_rule_id) if target_rule_id is not None else None,
            live_rule_code=str(target_rule_code) if target_rule_code else None,
            merged_into_rule_id=str(target_rule_id) if target_rule_id is not None else None,
        )
        record.findings.append(
            FindingDraft(
                finding_type="duplicate",
                reason_code="duplicate_of_existing_rule",
                severity="info",
                blocking=False,
                target_kind="rule",
                target_ref=str(target_rule_id) if target_rule_id is not None else projection.fingerprint,
                discriminator=projection.fingerprint,
                evidence=(
                    {
                        "kind": "duplicate_pair",
                        "ref": {
                            "candidate_fingerprint": projection.fingerprint,
                            "target_rule_code": str(target_rule_code) if target_rule_code else None,
                        },
                    },
                ),
                impact={"degraded_mapping": False, "legacy_type": "merged_duplicate"},
                proposals=(),
                recommended_action="reject",
                candidate_no=view.rule_index,
            )
        )
        self._append(record)

    def note_rule_failed(self, *, view: LegacyRuleView, error: str | None = None) -> None:
        """P5：单条入库失败 → 候选 `rejected(candidate_invalid)`，失败原因留在出处里。"""

        self._append(
            _RuleRecord(
                view=view,
                projection=self._project(view),
                outcome="create_failed",
                candidate_status="rejected",
                candidate_reason="candidate_invalid",
                error=str(error)[:2000] if error else None,
            )
        )

    def finish(
        self,
        *,
        ontology: Mapping[str, Any] | None = None,
        source_coverage: Mapping[str, Any] | None = None,
        source_rows: Sequence[Any] | None = None,
        batch_defects: Sequence[Any] | None = None,
    ) -> None:
        """P6：批次级事实（ontology 声明 / 覆盖率 / 批次级缺陷）。

        ``batch_defects`` 是计划 §3 签名之外的**必要扩展**：批次级缺陷
        （``rule_index`` 为空）不属于任何候选，只能从这里进来；否则 §6 要求的
        "批次级目标 run" 映射无载体。

        传进来的可以是**整份旧缺陷清单**：这里会剔除"已经挂在某个候选上"的条目
        （按 0 基旧下标对齐 ``note_*`` 收到的候选序号），剩下的——批次级缺陷**以及
        指向不存在规则的孤儿缺陷**——一律按批次级落 ``target_kind="run"``。
        **绝不静默丢弃任何一条缺陷。**
        """

        self.ontology = dict(ontology or {})
        self.source_coverage = source_coverage if isinstance(source_coverage, Mapping) else None
        self.source_rows = list(source_rows or [])
        # 旧 defects[] 的 rule_index 是 0 基全局下标（见 import_rules_from_text 的
        # ``defects_by_rule.get(i - 1)``），而候选序号候选是 1 基，这里换算一次。
        attached = {record.view.rule_index - 1 for record in self.records}
        self.batch_defects = []
        for defect in batch_defects or ():
            index = _defect_rule_index(defect)
            if isinstance(index, int) and index in attached:
                continue  # 已随候选落库（note_created 的 clean_defects），避免重复
            self.batch_defects.append(defect)
        self.finished = True

    # ----- 内部 -----

    def _project(self, view: LegacyRuleView) -> LegacyRuleProjection:
        return project_legacy_rule(view, artifact_id=self.artifact_id, run_id=self.run_id)

    def _append(self, record: _RuleRecord) -> None:
        for defect in record.defects:
            # 已认可（resolution=resolved）的旧缺陷不投影为 Finding：Finding 初始状态是
            # open，把"已认可"写成 open 会制造假告警（口径真源仍是 rule_defects.is_open）。
            if not rule_defects.is_open(defect):
                continue
            record.findings.append(
                map_legacy_defect(
                    defect=defect,
                    rule_index=record.view.rule_index,
                    candidate_no=record.view.rule_index,
                    projection=record.projection,
                    artifact=self.artifact_ref,
                )
            )
        mixed = map_mixed_obligation_finding(
            projection=record.projection, candidate_no=record.view.rule_index
        )
        if mixed is not None:
            record.findings.append(mixed)
        self.records.append(record)


@dataclass(frozen=True)
class _ArtifactRef:
    """`map_legacy_defect` 只需要 artifact 的内容哈希（批次级目标的 target_ref）。"""

    artifact_id: uuid.UUID | None = None
    content_hash: str | None = None


# ============================================================================
# C2-② 事务编排与失败隔离
# ============================================================================

#: run 的观察状态 → 失败原因码（原因码必须在该状态的合法出边里）。
_FAILURE_REASONS: dict[str, str] = {
    "pending": "input_invalid",
    "parsing": "parse_error",
    "validating": "validation_error",
    "resolving": "resolution_error",
}


def _shadow_session(tenant_id: uuid.UUID):
    """影子写入的**独立会话**：显式 ``bind_tenant``（未绑定会跳过第二道租户过滤）。"""

    from ..database import SessionLocal, bind_tenant

    db = SessionLocal()
    bind_tenant(db, tenant_id)
    return db


def _flat_flags(flags_snapshot: Any) -> dict[str, Any]:
    if isinstance(flags_snapshot, Mapping):
        return dict(flags_snapshot)
    flat = _snapshot_to_flat(flags_snapshot)
    return flat


def _get_or_create_artifact(
    db: Any,
    request: ShadowImportRequest,
    *,
    idempotency_key: str,
) -> Any:
    """按 ``(rule_set, content_hash, extractor_version)`` get-or-create；命中即复用，永不 UPDATE。"""

    def _query():
        return (
            db.execute(
                select(RuleSourceArtifact).where(
                    RuleSourceArtifact.tenant_id == request.tenant_id,
                    RuleSourceArtifact.rule_set_id == request.rule_set_id,
                    RuleSourceArtifact.content_hash == request.content_hash,
                    RuleSourceArtifact.extractor_version == SHADOW_EXTRACTOR_VERSION,
                )
            )
            .scalars()
            .first()
        )

    existing = _query()
    if existing is not None:
        return existing

    metadata = copy.deepcopy(dict(request.source_metadata or {}))
    shadow_block = metadata.get(SHADOW_METADATA_KEY)
    shadow_block = dict(shadow_block) if isinstance(shadow_block, Mapping) else {}
    shadow_block.update({"task": SHADOW_TASK_ID, "mode": "shadow", "idempotency_key": idempotency_key})
    metadata[SHADOW_METADATA_KEY] = shadow_block

    artifact = RuleSourceArtifact(
        tenant_id=request.tenant_id,
        rule_set_id=request.rule_set_id,
        source_type=request.source_type,
        file_name=str(request.file_name or "")[:512],
        content_hash=request.content_hash,
        storage_ref=None,  # 临时文件会被 unlink / 粘贴文本无持久正文：指向它就是假引用
        extractor_version=SHADOW_EXTRACTOR_VERSION,
        source_metadata=metadata,
        correlation_id=request.correlation_id,
    )
    try:
        with db.begin_nested():  # 并发同文件：靠唯一约束兜底，savepoint 保证不毒化外层事务
            db.add(artifact)
            db.flush()
    except IntegrityError:
        existing = _query()
        if existing is not None:
            return existing
        raise
    return artifact


def _find_run_by_key(db: Any, tenant_id: uuid.UUID, idempotency_key: str):
    return (
        db.execute(
            select(RuleCompilationRun).where(
                RuleCompilationRun.tenant_id == tenant_id,
                RuleCompilationRun.idempotency_key == idempotency_key,
            )
        )
        .scalars()
        .first()
    )


def _latest_attempt(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    artifact_id: uuid.UUID,
    holder: Any,
) -> Any:
    """同一条"材料 + 编译器配置"重试链上的**最近一次尝试**。

    幂等键只有链上第一个 run 持有（后续尝试 ``idempotency_key=NULL``），所以按键
    查回来永远是祖先。这里沿 ``parent_run_id`` 向下走完整棵重试树，取
    ``(created_at, id)`` 最大者——子 run 的 parent 只可能来自同一条链，因此这棵树
    天然属于同一个编译器配置，不会把"同文件的另一次配置尝试"混进来。
    """

    latest = holder
    frontier = [holder.id]
    seen = {holder.id}
    for _ in range(32):  # 防御性上限：重试链不会无限长
        rows = (
            db.execute(
                select(RuleCompilationRun).where(
                    RuleCompilationRun.tenant_id == tenant_id,
                    RuleCompilationRun.source_artifact_id == artifact_id,
                    RuleCompilationRun.parent_run_id.in_(frontier),
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            break
        next_frontier = [row.id for row in rows if row.id not in seen]
        if not next_frontier:
            break
        seen.update(next_frontier)
        frontier = next_frontier
        for row in rows:
            if (row.created_at, str(row.id)) > (latest.created_at, str(latest.id)):
                latest = row
    return latest


def begin_shadow_import(
    db: Any,
    request: ShadowImportRequest | None,
    *,
    parser_snapshot: Mapping[str, Any] | None = None,
    model_snapshot: Mapping[str, Any] | None = None,
    prompt_snapshot: Mapping[str, Any] | None = None,
    skill_snapshot: Sequence[Mapping[str, Any]] | None = None,
) -> ShadowImportCapture | None:
    """TX1：材料 get-or-create + 建 run（``pending`` → ``parsing``）并提交。

    - ``request`` 为空或模式为 ``off`` → 返回 ``None``（**不开会话、不写行、不查新表**）；
    - 命中同幂等键的现有 run：未终结 → ``duplicate``（不新增任何行）；
      已终结（``failed``/``cancelled``）→ 新建 run（``parent_run_id`` 指旧 run、
      ``idempotency_key=None``，Q3 裁决：部分唯一索引本就排除 NULL，链式语义更强）；
    - **绝不抛**：任何异常都 rollback + warning + 失败指标，返回 ``None``（此时还没有
      run 可标 failed）。

    参数 ``db`` 刻意不使用：影子写入必须在独立会话 / 独立事务里，与旧导入彻底隔离；
    保留该参数以对齐计划签名（也便于未来做只读预检）。
    """

    if request is None or not request.enabled:
        return None

    try:
        config_hash = compute_compiler_config_hash(
            pipeline_version=request.pipeline_version,
            model_snapshot=model_snapshot,
            prompt_snapshot=prompt_snapshot,
            skill_snapshot=skill_snapshot,
        )
        idempotency_key = compute_idempotency_key(
            tenant_id=request.tenant_id,
            rule_set_id=request.rule_set_id,
            content_hash=request.content_hash,
            compiler_config_hash=config_hash,
        )
    except Exception:
        logger.warning("计算影子幂等键失败，本次不写影子数据", exc_info=True)
        return None

    session = None
    try:
        session = _shadow_session(request.tenant_id)
        artifact = _get_or_create_artifact(session, request, idempotency_key=idempotency_key)

        existing = _find_run_by_key(session, request.tenant_id, idempotency_key)
        if existing is not None and existing.status not in RUN_TERMINAL_STATUSES:
            # 命中幂等键且上一次尚未终结：**不新增任何行**。先取出 id 再回滚，
            # 避免回滚后访问已过期的 ORM 实例。
            duplicate = (existing.id, artifact.id, artifact.content_hash)
            session.rollback()
            return ShadowImportCapture(
                tenant_id=request.tenant_id,
                rule_set_id=request.rule_set_id,
                artifact_id=duplicate[1],
                run_id=duplicate[0],
                correlation_id=request.correlation_id,
                pipeline_version=request.pipeline_version,
                task_id=request.task_id,
                artifact_content_hash=duplicate[2],
                duplicate=True,
            )

        # 已终态的同键 run：Q3 裁决 → 子 run，且不再占用幂等键。
        # parent 指向**最近一次尝试**（不是持有幂等键的祖先），否则重试链会退化成星形。
        retry_of = (
            _latest_attempt(
                session,
                tenant_id=request.tenant_id,
                artifact_id=artifact.id,
                holder=existing,
            )
            if existing is not None
            else None
        )
        run = RuleCompilationRun(
            tenant_id=request.tenant_id,
            rule_set_id=request.rule_set_id,
            source_artifact_id=artifact.id,
            parent_run_id=retry_of.id if retry_of is not None else None,
            status="pending",
            model_snapshot=dict(model_snapshot or {}),
            prompt_snapshot=dict(prompt_snapshot or {}),
            feature_flags_snapshot=_flat_flags(request.flags_snapshot),
            skill_snapshot=[dict(item) for item in (skill_snapshot or []) if isinstance(item, Mapping)],
            pipeline_version=str(request.pipeline_version or SHADOW_EXTRACTOR_VERSION),
            stats={},
            correlation_id=request.correlation_id,
            idempotency_key=None if retry_of is not None else idempotency_key,
        )
        session.add(run)
        session.flush()
        transition_run(
            session,
            tenant_id=request.tenant_id,
            run_id=run.id,
            target_status="parsing",
            reason_code="run_started",
            expected_statuses=("pending",),
            correlation_id=request.correlation_id,
        )
        session.commit()

        capture = ShadowImportCapture(
            tenant_id=request.tenant_id,
            rule_set_id=request.rule_set_id,
            artifact_id=artifact.id,
            run_id=run.id,
            correlation_id=request.correlation_id,
            pipeline_version=run.pipeline_version,
            task_id=request.task_id,
            artifact_content_hash=artifact.content_hash,
            parser_snapshot=parser_snapshot or SHADOW_PARSER_SNAPSHOT,
            model_snapshot=dict(model_snapshot or {}),
            prompt_snapshot=dict(prompt_snapshot or {}),
            skill_snapshot=skill_snapshot,
        )
        return capture
    except Exception:
        logger.warning(
            "影子导入初始化失败（不影响旧导入）: artifact_source=%s",
            getattr(request, "source_type", None),
            exc_info=True,
        )
        if session is not None:
            try:
                session.rollback()
            except Exception:  # pragma: no cover
                pass
        _record_failure_metric(
            tenant_id=request.tenant_id,
            rule_set_id=request.rule_set_id,
            correlation_id=request.correlation_id,
            pipeline_version=request.pipeline_version,
            task_id=request.task_id,
            run_id=None,
        )
        return None
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:  # pragma: no cover
                pass


def _record_failure_metric(
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    correlation_id: str | None,
    pipeline_version: str | None,
    task_id: str | None,
    run_id: uuid.UUID | None,
) -> None:
    """影子失败指标（自建会话，best-effort；绝不抛）。"""

    try:
        record_event_safely(
            tenant_id=tenant_id,
            stage=SHADOW_METRIC_STAGE,
            event_type=SHADOW_METRIC_FAILURE,
            counts={"shadow_run_failed": 1},
            refs={
                "run_id": run_id,
                "rule_set_id": rule_set_id,
                "task_id": task_id,
            },
            reason_code="import_error",
            correlation_id=correlation_id,
            pipeline_version=pipeline_version,
            # run 已知才去重（同一 run 的失败只记一次）；begin 阶段失败没有 run，
            # 不能按规则集去重——那会把"反复初始化失败"静默成只记一次
            dedup_key=f"shadow-failure:{run_id}" if run_id is not None else None,
        )
    except Exception:  # pragma: no cover - 指标绝不阻断
        logger.warning("影子失败指标写入异常（已忽略）", exc_info=True)


def _record_success_metric(capture: ShadowImportCapture, *, candidate_counts: Mapping[str, int]) -> None:
    """影子成功指标：复用 ``import_summary`` + **disjoint counts**（Q4 裁决）。"""

    try:
        record_event_safely(
            tenant_id=capture.tenant_id,
            stage=SHADOW_METRIC_STAGE,
            event_type=SHADOW_METRIC_OK,
            counts=dict(candidate_counts),
            refs={
                "run_id": capture.run_id,
                "rule_set_id": capture.rule_set_id,
                "task_id": capture.task_id,
            },
            reason_code="ok",
            correlation_id=capture.correlation_id,
            pipeline_version=capture.pipeline_version,
            dedup_key=f"shadow:{capture.run_id}",
        )
    except Exception:  # pragma: no cover - 指标绝不阻断
        logger.warning("影子成功指标写入异常（已忽略）", exc_info=True)


def _candidate_ast(record: _RuleRecord, capture: ShadowImportCapture) -> dict[str, Any]:
    """候选 AST = 投影 + ``provenance.legacy`` 映射（§7 的载体，不参与 fingerprint）。"""

    ast = copy.deepcopy(record.projection.canonical_ast)
    provenance = ast.get("provenance")
    provenance = dict(provenance) if isinstance(provenance, Mapping) else {}
    legacy = provenance.get("legacy")
    legacy = dict(legacy) if isinstance(legacy, Mapping) else {}
    legacy.update(
        {
            "outcome": record.outcome,
            "live_rule_id": record.live_rule_id,
            "live_rule_code": record.live_rule_code,
            "merged_into_rule_id": record.merged_into_rule_id,
            "live_rule_status": record.live_status,
            "live_rule_enabled": record.live_enabled,
            "legacy_error": record.error,
            "candidate_status": record.candidate_status,
        }
    )
    provenance["legacy"] = legacy
    ast["provenance"] = provenance
    return ast


def _candidate_findings(capture: ShadowImportCapture) -> list[tuple[FindingDraft, int | None]]:
    """批次内全部 FindingDraft → (draft, candidate_no)。"""

    drafts: list[tuple[FindingDraft, int | None]] = []
    for record in capture.records:
        for draft in record.findings:
            drafts.append((draft, record.view.rule_index))
    artifact_ref = capture.artifact_ref
    for defect in capture.batch_defects:
        drafts.append(
            (
                map_legacy_defect(
                    defect=defect,
                    # 保留旧下标（批次级为 None，孤儿缺陷保留它指向的序号）：
                    # 目标是 run（无候选可挂），但证据必须可回溯到旧 defects[]
                    rule_index=_defect_rule_index(defect),
                    candidate_no=None,
                    projection=None,
                    artifact=artifact_ref,
                ),
                None,
            )
        )
    for draft in map_source_coverage(
        coverage=capture.source_coverage,
        source_rows=capture.source_rows,
        artifact=artifact_ref,
    ):
        drafts.append((draft, draft.candidate_no))
    for draft in map_ontology_declarations(
        ontology=capture.ontology,
        projections=[record.projection for record in capture.records],
    ):
        drafts.append((draft, draft.candidate_no))
    return drafts


def _write_batch(db: Any, capture: ShadowImportCapture) -> dict[str, int]:
    """TX2：候选 + 状态推进 + Finding + 统计重算（一个事务，失败整批回滚）。"""

    from ..schemas.rule_lifecycle import FindingUpsertInput

    transition_run(
        db,
        tenant_id=capture.tenant_id,
        run_id=capture.run_id,
        target_status="validating",
        reason_code="parse_stage_completed",
        expected_statuses=("parsing",),
        correlation_id=capture.correlation_id,
    )

    records = sorted(capture.records, key=lambda item: item.view.rule_index)
    candidates: list[Any] = []
    for record in records:
        candidates.append(
            CandidateRuleRevision(
                tenant_id=capture.tenant_id,
                rule_set_id=capture.rule_set_id,
                run_id=capture.run_id,
                candidate_no=record.view.rule_index,
                schema_version=AST_SCHEMA_VERSION,
                canonical_ast=_candidate_ast(record, capture),
                source_refs=list(record.projection.source_refs),
                fingerprint=record.projection.fingerprint,
                status="parsed",
                origin="compiler",  # REVISION_ORIGINS 合法值：本批候选由旧单遍编译器产出
            )
        )
    db.add_all(candidates)
    db.flush()

    candidate_ids: dict[int, uuid.UUID] = {
        record.view.rule_index: candidate.id
        for record, candidate in zip(records, candidates)
    }

    for record, candidate in zip(records, candidates):
        transition_candidate(
            db,
            tenant_id=capture.tenant_id,
            candidate_id=candidate.id,
            target_status="validating",
            reason_code="candidate_validation_started",
            expected_statuses=("parsed",),
        )
        transition_candidate(
            db,
            tenant_id=capture.tenant_id,
            candidate_id=candidate.id,
            target_status=record.candidate_status,
            reason_code=record.candidate_reason,
            expected_statuses=("validating",),
        )

    drafts = _candidate_findings(capture)
    for draft, candidate_no in drafts:
        candidate_id = candidate_ids.get(candidate_no) if candidate_no is not None else None
        upsert_finding(
            db,
            tenant_id=capture.tenant_id,
            incoming=FindingUpsertInput(
                rule_set_id=capture.rule_set_id,
                run_id=capture.run_id,
                finding_type=draft.finding_type,
                reason_code=draft.reason_code,
                target_kind=draft.target_kind,
                target_ref=draft.target_ref,
                severity=draft.severity,
                blocking=draft.blocking,
                candidate_id=candidate_id,
                discriminator=draft.discriminator,
                proposals=[dict(item) for item in draft.proposals],
                recommended_action=draft.recommended_action,
                impact=dict(draft.impact),
                evidence=[dict(item) for item in draft.evidence],
                cluster_key=None,
                confidence_gap=None,
            ),
        )

    transition_run(
        db,
        tenant_id=capture.tenant_id,
        run_id=capture.run_id,
        target_status="resolving",
        reason_code="validation_stage_completed",
        expected_statuses=("validating",),
        correlation_id=capture.correlation_id,
    )

    # 快照刷新（非 status 列，不受状态守卫管辖；仍只写标识与哈希）
    run = db.execute(
        select(RuleCompilationRun).where(
            RuleCompilationRun.id == capture.run_id,
            RuleCompilationRun.tenant_id == capture.tenant_id,
        )
    ).scalars().one()
    model_snapshot = dict(capture.model_snapshot or {})
    model_snapshot["chunk_calls"] = int(capture.chunk_calls)
    run.model_snapshot = model_snapshot
    if capture.prompt_snapshot:
        run.prompt_snapshot = copy.deepcopy(dict(capture.prompt_snapshot))
    db.flush()

    # stats 的唯一写入者：整字典覆盖（绝不把 coverage / ontology 塞进来）
    stats = recompute_run_stats(
        db, capture.run_id, tenant_id=capture.tenant_id, persist=True
    ).counts

    counts = {
        "shadow_candidate_total": int(stats.get("candidate_total", 0)),
        "shadow_candidate_accepted": int(stats.get("candidate_accepted", 0)),
        "shadow_candidate_escalated": int(stats.get("candidate_escalated", 0)),
        "shadow_candidate_rejected": int(stats.get("candidate_rejected", 0)),
        "shadow_finding_total": int(stats.get("finding_total", 0)),
        "shadow_finding_blocking_open": int(stats.get("finding_blocking_open", 0)),
    }
    return counts


def finalize_shadow_import(capture: ShadowImportCapture | None) -> ShadowRunOutcome:
    """TX2 + 指标。**绝不抛**：失败整批回滚 → 新会话把 run 标 ``failed`` → 失败指标。"""

    if capture is None:
        return ShadowRunOutcome(state="off")
    if capture.duplicate:
        return ShadowRunOutcome(
            state="duplicate",
            run_id=capture.run_id,
            artifact_id=capture.artifact_id,
        )

    session = None
    try:
        session = _shadow_session(capture.tenant_id)
        counts = _write_batch(session, capture)
        session.commit()
    except Exception as exc:
        logger.warning(
            "影子批次写入失败（已整批回滚，不影响旧导入）: run=%s", capture.run_id, exc_info=True
        )
        if session is not None:
            try:
                session.rollback()
            except Exception:  # pragma: no cover
                pass
        _mark_run_failed(capture, error=exc)
        _record_failure_metric(
            tenant_id=capture.tenant_id,
            rule_set_id=capture.rule_set_id,
            correlation_id=capture.correlation_id,
            pipeline_version=capture.pipeline_version,
            task_id=capture.task_id,
            run_id=capture.run_id,
        )
        return ShadowRunOutcome(
            state="failed",
            run_id=capture.run_id,
            artifact_id=capture.artifact_id,
            error=f"{type(exc).__name__}: {exc}"[:2000],
        )
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:  # pragma: no cover
                pass

    _record_success_metric(capture, candidate_counts=counts)
    return ShadowRunOutcome(
        state="resolving",
        run_id=capture.run_id,
        artifact_id=capture.artifact_id,
        candidates=counts["shadow_candidate_total"],
        findings=counts["shadow_finding_total"],
        blocking_open=counts["shadow_finding_blocking_open"],
    )


def abort_shadow_import(
    capture: ShadowImportCapture | None, *, error: Any = None
) -> ShadowRunOutcome:
    """旧导入自身异常（含"未解析出任何规则"）→ 影子 run 标 failed，**绝不抛**。"""

    if capture is None:
        return ShadowRunOutcome(state="off")
    if capture.duplicate:
        return ShadowRunOutcome(
            state="duplicate", run_id=capture.run_id, artifact_id=capture.artifact_id
        )
    message = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else str(error)
    _mark_run_failed(capture, error=error)  # best-effort：失败态落库绝不抛
    _record_failure_metric(
        tenant_id=capture.tenant_id,
        rule_set_id=capture.rule_set_id,
        correlation_id=capture.correlation_id,
        pipeline_version=capture.pipeline_version,
        task_id=capture.task_id,
        run_id=capture.run_id,
    )
    # 旧导入失败 ⇒ 影子批次就是 failed（``error`` 带原因；DB 标记失败时只 warning）
    return ShadowRunOutcome(
        state="failed",
        run_id=capture.run_id,
        artifact_id=capture.artifact_id,
        error=message[:2000] or None,
    )


def _mark_run_failed(capture: ShadowImportCapture, *, error: Any) -> bool:
    """新会话把 run 标 failed（按**观察到的**状态映射原因码）+ stats 归零。绝不抛。"""

    message = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else str(error)
    session = None
    try:
        session = _shadow_session(capture.tenant_id)
        run = session.execute(
            select(RuleCompilationRun).where(
                RuleCompilationRun.id == capture.run_id,
                RuleCompilationRun.tenant_id == capture.tenant_id,
            )
        ).scalars().first()
        if run is None:
            return False
        status = str(run.status)
        if status in RUN_TERMINAL_STATUSES:
            return True  # 已是终态：不重复转换（原因码会与事实不符）
        reason = _FAILURE_REASONS.get(status)
        if reason is not None:
            transition_run(
                session,
                tenant_id=capture.tenant_id,
                run_id=capture.run_id,
                target_status="failed",
                reason_code=reason,
                expected_statuses=(status,),
                error=message[:2000] or None,
                correlation_id=capture.correlation_id,
            )
        else:  # pragma: no cover - 影子 run 不会停在 ready_to_publish（R2）
            logger.warning("影子 run 停在 %s，无法标 failed（仅记录）", status)
        recompute_run_stats(session, capture.run_id, tenant_id=capture.tenant_id, persist=True)
        session.commit()
        return True
    except Exception:
        logger.warning(
            "标记影子 run 失败态时再次出错（已忽略）: run=%s", capture.run_id, exc_info=True
        )
        if session is not None:
            try:
                session.rollback()
            except Exception:  # pragma: no cover
                pass
        return False
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:  # pragma: no cover
                pass


# ============================================================================
# C2-③ 读侧映射查询
# ============================================================================


def _mapping_from_candidate(candidate: Any) -> LegacyRuleMapping:
    ast = candidate.canonical_ast if isinstance(candidate.canonical_ast, Mapping) else {}
    provenance = ast.get("provenance")
    legacy = provenance.get("legacy") if isinstance(provenance, Mapping) else None
    legacy = legacy if isinstance(legacy, Mapping) else {}
    return LegacyRuleMapping(
        candidate_id=candidate.id,
        candidate_no=int(candidate.candidate_no),
        fingerprint=str(candidate.fingerprint),
        legacy_outcome=legacy.get("outcome"),
        live_rule_id=legacy.get("live_rule_id"),
        live_rule_code=legacy.get("live_rule_code"),
        merged_into_rule_id=legacy.get("merged_into_rule_id"),
    )


def list_run_legacy_mappings(
    db: Any, *, tenant_id: uuid.UUID, run_id: uuid.UUID
) -> list[LegacyRuleMapping]:
    """一次 run 内"旧规则 ↔ 候选"的完整映射（走 ``ix_candidate_rule_revisions_run_id``）。"""

    rows = (
        db.execute(
            select(CandidateRuleRevision)
            .where(
                CandidateRuleRevision.tenant_id == tenant_id,
                CandidateRuleRevision.run_id == run_id,
            )
            .order_by(CandidateRuleRevision.candidate_no)
        )
        .scalars()
        .all()
    )
    return [_mapping_from_candidate(row) for row in rows]


def find_candidates_for_live_rule(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    live_rule_id: uuid.UUID | str,
    limit: int = 50,
) -> list[LegacyRuleMapping]:
    """按 live rule 反查候选（JSONB 表达式查询；GIN 索引延后到 E2.7，Q5 裁决）。"""

    rows = (
        db.execute(
            select(CandidateRuleRevision)
            .where(
                CandidateRuleRevision.tenant_id == tenant_id,
                CandidateRuleRevision.rule_set_id == rule_set_id,
                CandidateRuleRevision.canonical_ast["provenance"]["legacy"]["live_rule_id"].astext
                == str(live_rule_id),
            )
            .order_by(CandidateRuleRevision.created_at.desc())
            .limit(max(1, min(int(limit), 200)))
        )
        .scalars()
        .all()
    )
    return [_mapping_from_candidate(row) for row in rows]
