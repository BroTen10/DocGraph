# -*- coding: utf-8 -*-
"""兼容投影服务（Task E4.2 / Q8）：把无损证据层投影回 ``documents`` 的旧列。

**为什么需要它**：证据层（10 张表）是唯一事实源，但前端与旧审查链路仍然读
``documents.extracted_fields / ocr_text / ocr_layout``。E4.1 已把这几列降级为
**兼容投影**并落了标记列 ``documents.evidence_projection``；本模块是 E4.2 的写入者。

三条硬规则（Q8 / R9）：

1. **只有 ``present`` / ``truncated`` 写值**：``truncated`` 写 ``raw_text``（归一化值不可信）；
   ``conflicting`` / ``illegible`` / ``unprocessed`` / ``not_found`` **一律不写值，也不写状态标记**
   ——前端 ``DocumentCompare`` 只过滤 ``__inferred_doc_type__``，且 ``saveFields`` 会把
   ``extracted_fields`` 整表回传，写进去的状态标记会被当成真实字段写回库。
   ``absent``（票面确实没有）**删除**该键：这是"人工删掉一个字段"唯一能反映到旧列的方式。
2. **本模块是 live 档唯一写旧列的地方**（``project_document``）；``detect_projection_drift``
   **只 SELECT 只报告**，绝不改数据。
3. **不伪造**：没有 bbox 的行（DOCX）不进 layout（前端解构不能为 ``undefined``）；
   坐标一律归一化到 0-1（前端只吃这个比例），模型里的绝对坐标留在证据层。

``build_projection`` 是**纯函数**（不吃 session、不写库），drift 检测与投影共用同一实现 ⇒
"投影结果"与"漂移判定"永远不会两套口径。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Document
from ..models.evidence import (
    EVIDENCE_PROJECTION_COLUMN,
    PROJECTION_DRIFT_KEY_NORMALIZED,
    CanonicalFact,
    DocumentPage,
    DocumentRevision,
    EvidenceSpan,
    sha256_text,
)

logger = logging.getLogger(__name__)

#: 投影版本（写进 marker 与 layout 的 ``version``：形状不变、版本号说明来源）。
PROJECTION_VERSION = 2

#: 模式字面量（与 ``evidence_ingest_service`` 同一口径；此处复制常量避免循环依赖）。
MODE_LIVE = "live"
MODE_SHADOW = "shadow"

#: marker 状态码。
PROJECTION_STATUS_PROJECTED = "projected"
PROJECTION_STATUS_SHADOW = "shadow"
PROJECTION_STATUS_FAILED = "failed"
PROJECTION_STATUS_SHADOW_FAILED = "shadow_failed"

#: 写值的事实状态（其余状态一律不写值也不写标记）。
_VALUE_STATUSES = ("present", "truncated")

#: 兼容投影槽位键：印章是文档级布尔列，不是字段键。
HAS_STAMP_FIELD_KEY = "has_stamp"

#: 内部键：由 run stats 投影，不来自候选/裁决。
INFERRED_DOC_TYPE_KEY = "__inferred_doc_type__"

#: 文本区间在 marker 里的键（页 → ``ocr_text`` 字符区间；含空页的零宽区间）。
TEXT_PAGE_RANGES_KEY = "text_page_ranges"

#: 投影后 ``ocr_text`` 的内容哈希（drift 据此发现"旧列被旁路改写"）。
TEXT_SHA256_KEY = "text_sha256"

#: 旧列名：只允许出现在 :data:`LEGACY_PROJECTION_ALLOWED_FUNCTIONS` 里（AST 守卫）。
LEGACY_PROJECTION_ALLOWED_FUNCTIONS: tuple[str, ...] = (
    # 唯一**写**点
    "project_document",
    # 只读：续跑时从旧 ocr_text + 区间恢复"未重跑页的原文"
    "previous_page_texts",
    # 只读：原始 SQL 快照（drift 与测试共用）
    "legacy_row_snapshot",
    # 只读：漂移检测
    "detect_projection_drift",
    # 只读：E4.3 门③ 在**没有本次 run 原文**时回填比较基线（自证相符才回填）
    "recover_page_texts",
)

#: drift 差异码。
DRIFT_TEXT_MISMATCH = "text_mismatch"
DRIFT_LAYOUT_MISMATCH = "layout_mismatch"
DRIFT_FIELD_MISMATCH = "field_mismatch"
DRIFT_STAMP_MISMATCH = "has_stamp_mismatch"
DRIFT_NEVER_PROJECTED = "never_projected"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _as_float(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _rounded(value: float) -> float:
    return round(max(0.0, min(1.0, value)), 6)


def _page_lines(page: Any, spans: Sequence[Any]) -> list[dict]:
    """把某页的 span 变成 0-1 比例的行（无 bbox / 无页尺寸的行**不进** layout）。"""

    width = _as_float(getattr(page, "width", None))
    height = _as_float(getattr(page, "height", None))
    if not width or not height or width <= 0 or height <= 0:
        return []
    lines: list[dict] = []
    for span in spans:
        left = _as_float(getattr(span, "bbox_left", None))
        top = _as_float(getattr(span, "bbox_top", None))
        right = _as_float(getattr(span, "bbox_right", None))
        bottom = _as_float(getattr(span, "bbox_bottom", None))
        if None in (left, top, right, bottom):
            continue  # DOCX：无横向几何 ⇒ 不进 layout（不伪造）
        text = str(getattr(span, "text", "") or "")
        if not text:
            continue
        lines.append(
            {
                "text": text,
                "bbox": [
                    _rounded(left / width),
                    _rounded(top / height),
                    _rounded(right / width),
                    _rounded(bottom / height),
                ],
            }
        )
    return lines


def text_from_pages(
    pages: Sequence[Any], page_texts: Mapping[int, str] | None
) -> tuple[str, list[dict]]:
    """按页序拼接**原文**（``{page_no: text}``），并给出页→字符区间。

    与 ``ocr_service.join_page_texts`` 同构：页间一个 ``\n``，空页是零宽区间，
    ``ranges[-1]["end"] == len(text)`` ⇒ 区间**覆盖全文**（含 span 里没有的 VLM 独有文本）。
    """

    texts = {int(key): str(value or "") for key, value in dict(page_texts or {}).items()}
    ordered = sorted(
        {int(getattr(page, "page_no", 0) or 0) for page in pages} | set(texts)
    )
    ordered = [page_no for page_no in ordered if page_no >= 1]
    parts: list[str] = []
    ranges: list[dict] = []
    cursor = 0
    for page_no in ordered:
        payload = texts.get(page_no, "")
        start = cursor
        if payload:
            parts.append(payload)
            cursor += len(payload) + 1
        ranges.append({"page": page_no, "start": start, "end": start + len(payload)})
    return "\n".join(parts), ranges


def _merge_has_stamp(previous: Any, incoming: Any) -> bool | None:
    """印章判定跨页/跨轮合并：``True`` 优先，其次 ``False``，都不知道才是 ``None``。

    与旧链路 ``has_stamp_any`` 的口径一致（"任一处看到章"就不该被后一页的没看到抹掉）。
    """

    if incoming is True or previous is True:
        return True
    if incoming is False or previous is False:
        return False
    return None


def build_projection(
    *,
    pages: Sequence[Any],
    spans: Sequence[Any],
    canonical_facts: Sequence[Any],
    run_fields: Mapping[str, Any] | None = None,
    has_stamp: Any = None,
    confidence: Any = None,
    inferred_doc_type: str | None = None,
    page_texts: Mapping[int, str] | None = None,
) -> dict:
    """纯函数：算出旧列应该是什么（不碰 session、不写任何东西）。

    ``canonical_facts`` 只应包含 **active**（``superseded_by_fact_id IS NULL``）的裁决行。

    ``page_texts``（Q8 修订 · Lead 裁决）：给出时 ``ocr_text`` 用**运行原文**按页拼接，
    而不是用 span 重建——span 只有本地 OCR 的行级结果，重建会系统性丢掉 VLM 独有文本
    （低置信 / 小框被过滤的行），那正是 E4"无损"要消灭的东西。未给出时退回 span 重建
    （纯函数在 drift / 单测里仍可用）。
    """

    fields: dict[str, Any] = {
        str(key): value for key, value in dict(run_fields or {}).items() if key
    }
    fields.pop(INFERRED_DOC_TYPE_KEY, None)
    stamp_from_canonical: Any = None
    has_stamp_canonical_seen = False
    for fact in canonical_facts:
        key = str(getattr(fact, "field_key", "") or "")
        status = str(getattr(fact, "status", "") or "")
        if not key:
            continue
        if key == HAS_STAMP_FIELD_KEY:
            has_stamp_canonical_seen = True
            stamp_from_canonical = (
                bool(getattr(fact, "normalized_value", None))
                if status in _VALUE_STATUSES
                else None
            )
            continue
        if status in _VALUE_STATUSES:
            # truncated：归一化值不可信 ⇒ 写原文
            value = (
                getattr(fact, "normalized_value", None)
                if status == "present"
                else None
            )
            if value is None:
                value = getattr(fact, "raw_text", None)
            fields[key] = value
        elif status == "absent":
            fields.pop(key, None)
        # conflicting / illegible / unprocessed / not_found：不写值、不写标记（R9）

    if inferred_doc_type:
        fields[INFERRED_DOC_TYPE_KEY] = inferred_doc_type

    pages_sorted = sorted(
        pages, key=lambda page: (int(getattr(page, "page_no", 0) or 0), str(getattr(page, "id", "")))
    )
    spans_by_page: dict[int, list[Any]] = {}
    for span in spans:
        page_no = int(getattr(span, "page_no", 0) or 0)
        if page_no >= 1:
            spans_by_page.setdefault(page_no, []).append(span)
    for bucket in spans_by_page.values():
        bucket.sort(key=lambda span: (int(getattr(span, "ordinal", 0) or 0), str(getattr(span, "id", ""))))

    ordered_texts: list[tuple[int, str]] = []
    layout_pages: list[dict] = []
    known_pages = {int(getattr(page, "page_no", 0) or 0) for page in pages_sorted}
    for page in pages_sorted:
        page_no = int(getattr(page, "page_no", 0) or 0)
        bucket = spans_by_page.get(page_no, [])
        lines = _page_lines(page, bucket)
        if lines:
            layout_pages.append({"page": page_no, "lines": lines})

    if page_texts is not None:
        # 原文优先（Lead 裁决）：页区间只描述这份原文，绝不因 span 少行而丢内容
        projected_text, ranges = text_from_pages(pages_sorted, page_texts)
    else:
        cursor = 0
        ranges = []
        for page in pages_sorted:
            page_no = int(getattr(page, "page_no", 0) or 0)
            bucket = spans_by_page.get(page_no, [])
            text = "\n".join(str(getattr(span, "text", "") or "") for span in bucket)
            text = text.strip("\n")
            start = cursor
            if text:
                ordered_texts.append((page_no, text))
                cursor += len(text) + 1  # +1 = 页间 "\n"
            ranges.append({"page": page_no, "start": start, "end": start + len(text)})
        for page_no in sorted(spans_by_page):
            if page_no in known_pages:
                continue  # 孤儿 span（页行已删）不进区间表，但文本照样拼接
            text = "\n".join(
                str(getattr(span, "text", "") or "") for span in spans_by_page[page_no]
            ).strip("\n")
            if text:
                ordered_texts.append((page_no, text))
                cursor += len(text) + 1
        projected_text = "\n".join(text for _page_no, text in ordered_texts)

    if has_stamp_canonical_seen:
        resolved_stamp = stamp_from_canonical
    else:
        resolved_stamp = has_stamp

    return {
        "fields": fields,
        "text": projected_text,
        "layout": {"version": PROJECTION_VERSION, "pages": layout_pages},
        "has_stamp": None if resolved_stamp is None else bool(resolved_stamp),
        "confidence": _as_float(confidence),
        "text_page_ranges": ranges,
        "counts": {
            "pages": len(pages_sorted),
            "pages_with_lines": len(layout_pages),
            "spans": sum(len(bucket) for bucket in spans_by_page.values()),
            "canonical": len(list(canonical_facts)),
            "fields": len(fields),
            "text_chars": len(projected_text),
        },
    }


# ============================================================================
# 读证据（SELECT only）
# ============================================================================


def current_revision(db: Session, document: Document) -> DocumentRevision | None:
    """当前修订 = ``MAX(revision_no)``（派生，不靠反规范化指针）。"""

    return db.execute(
        select(DocumentRevision)
        .where(
            DocumentRevision.tenant_id == document.tenant_id,
            DocumentRevision.document_id == document.id,
        )
        .order_by(DocumentRevision.revision_no.desc())
        .limit(1)
    ).scalars().first()


def load_active_canonical_facts(db: Session, document: Document) -> list[CanonicalFact]:
    return list(
        db.execute(
            select(CanonicalFact).where(
                CanonicalFact.tenant_id == document.tenant_id,
                CanonicalFact.document_id == document.id,
                CanonicalFact.superseded_by_fact_id.is_(None),
            )
        ).scalars()
    )


def project_document(
    db: Session,
    document: Document,
    *,
    run: Any = None,
    run_fields: Mapping[str, Any] | None = None,
    has_stamp: Any = None,
    confidence: Any = None,
    inferred_doc_type: str | None = None,
    mode: str = "live",
    status: str | None = None,
    replace_fields: bool = False,
    run_page_texts: Mapping[int, str] | None = None,
) -> dict:
    """把当前证据投影回旧列，并写标记列（**live 档唯一旧列写点**）。

    ``run_fields``：本次运行已经归一过的字段（可选）。``replace_fields=False``（默认）时
    **在已有旧值之上合并**——没有裁决覆盖的键保持不动（续跑、人工修正走这条）；
    ``True`` 时按旧链路语义**整字典替换**（一次覆盖全文的完整 OCR 运行走这条）。
    ``absent`` 裁决在两档下都会删键。
    """

    revision = current_revision(db, document)
    pages: list[DocumentPage] = []
    spans: list[EvidenceSpan] = []
    if revision is not None:
        pages = list(
            db.execute(
                select(DocumentPage)
                .where(
                    DocumentPage.tenant_id == document.tenant_id,
                    DocumentPage.revision_id == revision.id,
                )
                .order_by(DocumentPage.page_no)
            ).scalars()
        )
        spans = list(
            db.execute(
                select(EvidenceSpan)
                .where(
                    EvidenceSpan.tenant_id == document.tenant_id,
                    EvidenceSpan.revision_id == revision.id,
                )
                .order_by(EvidenceSpan.page_no, EvidenceSpan.ordinal)
            ).scalars()
        )
    canonical = load_active_canonical_facts(db, document)

    # 已有旧值作为基线：只有 present/truncated 覆盖、absent 删除，其余键原样保留。
    baseline: dict[str, Any] = (
        {} if replace_fields else dict(document.extracted_fields or {})
    )
    baseline.pop(INFERRED_DOC_TYPE_KEY, None)
    baseline.update(dict(run_fields or {}))
    page_texts = previous_page_texts(document)
    page_texts.update(
        {int(key): str(value or "") for key, value in dict(run_page_texts or {}).items()}
    )
    payload = build_projection(
        pages=pages,
        spans=spans,
        canonical_facts=canonical,
        page_texts=page_texts or None,
        run_fields=baseline,
        has_stamp=has_stamp if replace_fields else merge_existing_has_stamp(document, has_stamp),
        confidence=confidence if confidence is not None else document.ocr_confidence,
        inferred_doc_type=inferred_doc_type
        or str((getattr(run, "stats", None) or {}).get("inferred_doc_type") or "")
        or str(baseline.get(INFERRED_DOC_TYPE_KEY) or "")
        or None,
    )
    # ---- 写入（live 档唯一旧列写点；语句集中在这里，守卫按函数名钉死） ----
    document.extracted_fields = dict(payload.get("fields") or {})
    document.ocr_text = payload.get("text") or ""
    document.ocr_layout = dict(payload.get("layout") or {})
    if payload.get("has_stamp") is not None or document.has_stamp is not None:
        document.has_stamp = payload.get("has_stamp")
    if payload.get("confidence") is not None:
        document.ocr_confidence = payload.get("confidence")
    marker = build_marker(payload, run=run, revision=revision, mode=mode, status=status)
    if marker is not None:
        setattr(document, EVIDENCE_PROJECTION_COLUMN, marker)
    db.flush()
    return payload


def previous_page_texts(document: Document) -> dict[int, str]:
    """从旧 ``ocr_text`` + marker 的 ``text_page_ranges`` 恢复"每页原文"。

    恢复只重跑未完成页时，未重跑页的原文必须能续上，否则投影会把它们丢掉。
    """

    text = str(getattr(document, "ocr_text", "") or "")
    marker = getattr(document, EVIDENCE_PROJECTION_COLUMN, None) or {}
    if isinstance(marker, str):  # pragma: no cover - 防御 raw SQL 写入
        try:
            import json

            marker = json.loads(marker)
        except ValueError:
            marker = {}
    recovered: dict[int, str] = {}
    for entry in (marker.get(TEXT_PAGE_RANGES_KEY) or []) if isinstance(marker, dict) else []:
        try:
            page_no = int(entry.get("page"))
            start = int(entry.get("start"))
            end = int(entry.get("end"))
        except (AttributeError, TypeError, ValueError):
            continue
        if page_no >= 1 and 0 <= start <= end <= len(text):
            recovered[page_no] = text[start:end]
    return recovered


def recover_page_texts(document: Document) -> dict[int, str]:
    """E4.3 门③ 在**没有本次 run 原文**时回填逐页原文的比较基线。

    只在 marker **自证描述的就是当前旧列文本**（``text_sha256`` 与 ``ocr_text`` 相符）时
    才回填：否则区间可能来自"按 span 重建"的那一次投影（shadow 档的 marker 就是如此），
    切片会错位 ⇒ 宁可返回 ``{}``（"没查过"），也绝不拿错位切片当 VLM 原文去报案。
    """

    text = str(getattr(document, "ocr_text", "") or "")
    marker = getattr(document, EVIDENCE_PROJECTION_COLUMN, None) or {}
    if isinstance(marker, str):  # pragma: no cover - 防御 raw SQL 写入
        try:
            import json

            marker = json.loads(marker)
        except ValueError:
            marker = {}
    if not isinstance(marker, dict):
        return {}
    recorded = marker.get(TEXT_SHA256_KEY)
    if not recorded or str(recorded) != sha256_text(text):
        return {}
    return previous_page_texts(document)


def merge_existing_has_stamp(document: Document, incoming: Any) -> bool | None:
    """旧值 + 本次值：``True`` 优先（跨轮不丢"看到过章"这一事实）。"""

    return _merge_has_stamp(getattr(document, "has_stamp", None), incoming)


def build_marker(
    payload: Mapping[str, Any],
    *,
    run: Any = None,
    revision: DocumentRevision | None = None,
    mode: str = "live",
    status: str | None = None,
) -> dict:
    """标记列：只放"投影到哪里 / 何时 / 多少"的结构化事实（不放正文、不放思维链）。"""

    # 声明态 → 标记态（模式分支只允许出现在声明入口里，ast 守卫按函数名放行）
    resolved_status = status or (
        PROJECTION_STATUS_SHADOW if mode == MODE_SHADOW else PROJECTION_STATUS_PROJECTED
    )
    return {
        "version": PROJECTION_VERSION,
        "status": resolved_status,
        "mode": mode,
        "projected_at": _utcnow().isoformat(),
        "revision_id": str(revision.id) if revision is not None else None,
        "revision_no": int(getattr(revision, "revision_no", 0) or 0) or None,
        "run_id": str(getattr(run, "id", "") or "") or None,
        "run_kind": getattr(run, "run_kind", None),
        "counts": dict(payload.get("counts") or {}),
        TEXT_PAGE_RANGES_KEY: list(payload.get(TEXT_PAGE_RANGES_KEY) or []),
        TEXT_SHA256_KEY: sha256_text(str(payload.get("text") or "")),
    }


#: 人工修正降级标记（原文件不可读 ⇒ 保留旧写入；旧写入路径退役登记 E8）。
CORRECTION_FALLBACK_KEY = "correction_legacy_fallback"


def mark_correction_fallback(
    db: Session,
    document: Document,
    *,
    reason: str,
    mode: str = "live",
) -> dict:
    """人工修正降级为旧写入的留痕（**不静默**降级）。"""

    marker = dict(getattr(document, EVIDENCE_PROJECTION_COLUMN, None) or {})
    marker[CORRECTION_FALLBACK_KEY] = {
        "reason": str(reason)[:300],
        "at": _utcnow().isoformat(),
        "mode": mode,
    }
    setattr(document, EVIDENCE_PROJECTION_COLUMN, marker)
    db.flush()
    logger.warning("人工修正降级为旧写入（%s）: %s", CORRECTION_FALLBACK_KEY, reason)
    return marker


def mark_shadow(
    db: Session,
    document: Document,
    payload: Mapping[str, Any],
    *,
    run: Any = None,
    revision: DocumentRevision | None = None,
) -> dict:
    """影子档标记：**只写标记列**（旧结果零改动，投影内容不落旧列）。"""

    marker = build_marker(
        payload,
        run=run,
        revision=revision,
        mode="shadow",
        status=PROJECTION_STATUS_SHADOW,
    )
    setattr(document, EVIDENCE_PROJECTION_COLUMN, marker)
    db.flush()
    return marker


def record_shadow_failure(
    db: Session,
    document: Document,
    *,
    error: str,
    run: Any = None,
    mode: str = "shadow",
) -> dict:
    """影子档 V2 写失败：**保留旧结果**，只把失败事实记进标记列（+ 日志）。"""

    marker = dict(getattr(document, EVIDENCE_PROJECTION_COLUMN, None) or {})
    failures = list(marker.get("shadow_failures") or [])
    failures.append(
        {
            "at": _utcnow().isoformat(),
            "mode": mode,
            "run_id": str(getattr(run, "id", "") or "") or None,
            "error": str(error)[:500],
        }
    )
    marker.update(
        {
            "version": PROJECTION_VERSION,
            "status": PROJECTION_STATUS_SHADOW_FAILED,
            "mode": mode,
            "projected_at": _utcnow().isoformat(),
            "shadow_failures": failures[-10:],
        }
    )
    setattr(document, EVIDENCE_PROJECTION_COLUMN, marker)
    db.flush()
    logger.warning("证据投影 shadow 失败（旧结果保留）: %s", error)
    return marker


# ============================================================================
# 漂移检测（**只 SELECT 只报告**）
# ============================================================================


def legacy_row_snapshot(db: Session, document: Document) -> dict:
    """原始 SQL 读 6 个旧列（不触发 ORM 归一，用于逐字节比对）。"""

    from sqlalchemy import text

    row = db.execute(
        text(
            "SELECT ocr_status, has_stamp, ocr_confidence, ocr_text, ocr_layout, "
            "extracted_fields FROM documents WHERE id = :id"
        ),
        {"id": str(document.id)},
    ).mappings().one()
    return dict(row)


def detect_projection_drift(db: Session, document: Document) -> list[dict]:
    """比较"旧列现值"与"证据层应该投影出的值"；**绝不写任何东西**。

    差异码：``text_mismatch`` / ``layout_mismatch`` / ``field_mismatch`` /
    ``has_stamp_mismatch`` / ``never_projected``（错误级）与 ``key_normalized``（**info**：
    启动期键归一 ``database._migrate_canonical_types`` 是**已登记的第二写者**，
    键被归一不是漂移）。
    """

    from .doc_normalizer import normalize_extracted_keys

    revision = current_revision(db, document)
    if revision is None:
        return []
    row = legacy_row_snapshot(db, document)
    stored_fields = row.get("extracted_fields") or {}
    if isinstance(stored_fields, str):
        import json

        stored_fields = json.loads(stored_fields)
    reports: list[dict] = []

    normalized = normalize_extracted_keys(
        db, document.doc_type, stored_fields, tenant_id=document.tenant_id
    )
    if normalized != stored_fields:
        reports.append(
            {
                "code": PROJECTION_DRIFT_KEY_NORMALIZED,
                "severity": "info",
                "detail": "启动期键归一改写过该行（已登记的第二写者）",
            }
        )

    marker = getattr(document, EVIDENCE_PROJECTION_COLUMN, None) or {}
    if not marker:
        reports.append(
            {
                "code": DRIFT_NEVER_PROJECTED,
                "severity": "warning",
                "detail": "该文档从未投影过（E4.4 之前的存量文档属正常）",
            }
        )

    pages = list(
        db.execute(
            select(DocumentPage).where(
                DocumentPage.tenant_id == document.tenant_id,
                DocumentPage.revision_id == revision.id,
            )
        ).scalars()
    )
    spans = list(
        db.execute(
            select(EvidenceSpan).where(
                EvidenceSpan.tenant_id == document.tenant_id,
                EvidenceSpan.revision_id == revision.id,
            )
        ).scalars()
    )
    canonical = load_active_canonical_facts(db, document)
    expected = build_projection(
        pages=pages,
        spans=spans,
        canonical_facts=canonical,
        run_fields=normalized,
        has_stamp=document.has_stamp,
        confidence=row.get("ocr_confidence"),
        inferred_doc_type=str((normalized or {}).get(INFERRED_DOC_TYPE_KEY) or "") or None,
    )
    stored_text = str(row.get("ocr_text") or "")
    marker_sha = (marker or {}).get(TEXT_SHA256_KEY) if isinstance(marker, dict) else None
    if marker_sha:
        # 投影时记下的是"运行原文"的哈希（原文不在证据表里）⇒ 只比对哈希，
        # 能发现旁路改写，也不会把 VLM 独有文本误判成漂移。
        if sha256_text(stored_text) != marker_sha:
            reports.append(
                {
                    "code": DRIFT_TEXT_MISMATCH,
                    "severity": "warning",
                    "detail": "ocr_text 与投影时记录的原文哈希不一致（旧列被旁路改写）",
                }
            )
    elif stored_text != expected["text"]:
        reports.append(
            {
                "code": DRIFT_TEXT_MISMATCH,
                "severity": "warning",
                "detail": f"ocr_text 长度 {len(stored_text)} ≠ 证据拼接 {len(expected['text'])}",
            }
        )
    stored_layout = row.get("ocr_layout") or {}
    if isinstance(stored_layout, str):
        import json

        stored_layout = json.loads(stored_layout)
    if (stored_layout or {}) != (expected["layout"] or {}) and stored_layout:
        reports.append(
            {
                "code": DRIFT_LAYOUT_MISMATCH,
                "severity": "warning",
                "detail": "ocr_layout 与证据层不一致",
            }
        )
    if (normalized or {}) != (expected["fields"] or {}):
        # expected 由"同一归一后的旧值 + 裁决覆盖"推出 ⇒ 差异只可能来自裁决没落到旧列
        reports.append(
            {
                "code": DRIFT_FIELD_MISMATCH,
                "severity": "warning",
                "detail": "extracted_fields 与证据层的裁决不一致（投影未跑或被旁路改写）",
            }
        )
    if bool(row.get("has_stamp")) != bool(expected["has_stamp"]) and expected["has_stamp"] is not None:
        reports.append(
            {
                "code": DRIFT_STAMP_MISMATCH,
                "severity": "warning",
                "detail": "has_stamp 与证据层不一致",
            }
        )
    return reports


__all__ = [
    "CORRECTION_FALLBACK_KEY",
    "DRIFT_FIELD_MISMATCH",
    "DRIFT_LAYOUT_MISMATCH",
    "DRIFT_NEVER_PROJECTED",
    "DRIFT_STAMP_MISMATCH",
    "DRIFT_TEXT_MISMATCH",
    "HAS_STAMP_FIELD_KEY",
    "INFERRED_DOC_TYPE_KEY",
    "LEGACY_PROJECTION_ALLOWED_FUNCTIONS",
    "PROJECTION_STATUS_FAILED",
    "PROJECTION_STATUS_PROJECTED",
    "PROJECTION_STATUS_SHADOW",
    "PROJECTION_STATUS_SHADOW_FAILED",
    "PROJECTION_VERSION",
    "MODE_LIVE",
    "MODE_SHADOW",
    "build_marker",
    "build_projection",
    "current_revision",
    "detect_projection_drift",
    "legacy_row_snapshot",
    "load_active_canonical_facts",
    "mark_correction_fallback",
    "mark_shadow",
    "merge_existing_has_stamp",
    "project_document",
    "previous_page_texts",
    "record_shadow_failure",
    "text_from_pages",
]
