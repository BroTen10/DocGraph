# -*- coding: utf-8 -*-
"""页级证据采集与 checkpoint（Task E4.2 / Q2–Q9 裁决）。

本模块把"一次 OCR 运行"从**一次性覆盖 6 个旧列**升级为**每页都有状态、可断点续跑**的
证据采集：

1. **修订（``document_revisions``）**：按文件字节 ``sha256`` 内容寻址；同字节复用同一修订
   （不重渲染、页与 span 全部复用）；换字节才升 ``revision_no``（``documents`` 行
   ``FOR UPDATE`` 串行化分配，撞唯一约束重读重试一次）。
2. **页（``document_pages``）**：内容列（尺寸 / 坐标系 / 渲染形态 / 图引用 / 单位）
   一次落定即冻结（ORM 守卫 + DB 触发器双重），状态列（``ingest_status`` /
   ``attempt_count`` / ``error`` / 起止时间）就是 checkpoint。
3. **run（``ocr_runs``）**：记录引擎 / 模型 / 参数 / 开关快照 / 提示词身份；``page_scope``
   指出这次到底处理了哪些页；``attempt`` 与 ``parent_run_id`` 构成重试链。
4. **只重跑未完成页**：判据是**页状态**（``pending`` / ``failed`` / ``partial`` 或
   ``running`` 且 claim 陈旧），不是"有没有 span"——零 span 的页也可能已经处理完
   （空白页、纯图页）。
5. **文档状态不得虚标完成**：``compute_document_ocr_status`` 是唯一判定点，
   ``done ⇔ pages 非空 ∧ 每页 done ∧ run done``；``apply_document_ocr_status`` 是 live 档
   唯一写 ``documents.ocr_status`` 的地方。
6. **模式只来自任务启动快照**（``resolve_evidence_mode``，纯函数）：运行期绝不读设置；
   ``off`` 档本模块**一次都不会被调用**（调用点前置判断），因此旧链路逐字节不变。

红线 2（人工修正沉淀）：:func:`record_human_correction` 发 ``human_correction`` run +
新候选，被删键写 ``absent`` 裁决，旧候选与旧裁决**全部留痕**（不 UPDATE 不可变族）。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import settings as app_settings
from ..models import Contract, Document
from ..models.evidence import (
    CANDIDATE_ORIGINS,
    FACT_TYPES,
    PAGE_INGEST_STATUSES,
    REVISION_INGEST_SOURCES,
    RUN_KINDS,
    CanonicalFact,
    DocumentPage,
    DocumentRevision,
    EvidenceSpan,
    FactCandidate,
    OcrRun,
    candidate_fingerprint,
    canonical_json,
    sha256_spec,
    sha256_text,
    span_fingerprint,
)
from . import evidence_projection as projection
from .evidence_projection import (
    HAS_STAMP_FIELD_KEY,
    build_projection,
)

logger = logging.getLogger(__name__)

#: 模式来源：**只**读任务启动快照（``OcrTask.feature_flags_snapshot`` /
#: ``ReviewTask.feature_flags_snapshot`` / E3.3 的 ``pipeline_snapshot.flags``）。
MODE_KEY = "evidence.v2_mode"

MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_LIVE = "live"

#: ``running`` 页超过该时长仍无进展 ⇒ 视为 claim 陈旧，可以重跑。
STALE_CLAIM_MINUTES = 30

#: 本模块允许改写的 ``documents`` 列（其余列：旧投影列归 ``evidence_projection``，
#: 页/span/候选归证据表）。AST 守卫据此检查"live 档唯一写点"。
DOCUMENTS_STATUS_COLUMN = "ocr_status"

#: 页渲染图的相对目录片段（相对 ``upload_root``）。
EVIDENCE_DIRNAME = "_evidence"

#: 候选归一化标记：VLM 自报低置信字段（**不给候选编造 confidence**）。
LOW_CONFIDENCE_FLAG = "low_confidence"

#: 页级失败原因码。
PAGE_ERROR_NO_RESULT = "no_result"
PAGE_ERROR_INTERRUPTED = "interrupted"

#: 显式 ``content_hash``（E4.4 存量回填）的形态：64 位小写十六进制（不伪造内容身份）。
_CONTENT_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")


def _utcnow() -> datetime:
    return datetime.now().replace(microsecond=0)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


# ============================================================================
# 模式解析（纯函数，快照唯一来源）
# ============================================================================


def _flag_entry(flags_snapshot: Any, key: str) -> Any:
    if not isinstance(flags_snapshot, Mapping):
        return None
    for container in (flags_snapshot.get("flags"), flags_snapshot):
        if isinstance(container, Mapping) and key in container:
            return container[key]
    return None


def _entry_effective(entry: Any) -> str | None:
    if isinstance(entry, str):
        return entry.strip().lower() or None
    if isinstance(entry, Mapping):
        for name in ("effective", "mode", "value"):
            value = entry.get(name)
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
        return None
    for name in ("effective", "mode"):
        value = getattr(entry, name, None)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return None


def _kill_switch_on(flags_snapshot: Any) -> bool:
    if not isinstance(flags_snapshot, Mapping):
        return False
    global_block = flags_snapshot.get("global")
    if isinstance(global_block, Mapping) and bool(global_block.get("kill_switch")):
        return True
    return bool(flags_snapshot.get("pipeline.kill_switch"))


def resolve_evidence_mode(flags_snapshot: Any) -> str:
    """``off`` / ``shadow`` / ``live``（``canary`` 由快照解析后等同 ``on``）。

    fail-closed：空快照、缺键、非法值、Kill Switch ⇒ ``off``（旧链路逐字节不变）。
    """

    if _kill_switch_on(flags_snapshot):
        return MODE_OFF
    effective = _entry_effective(_flag_entry(flags_snapshot, MODE_KEY))
    if effective == "shadow":
        return MODE_SHADOW
    if effective in ("on", "canary"):
        return MODE_LIVE
    return MODE_OFF


# ============================================================================
# 页材质（跨模块的单一结构；ocr_service 生产、本模块消费）
# ============================================================================


@dataclass
class PageMaterial:
    """一页的**素材**：页材质（渲染形态/尺寸/坐标系）+ 逐字行 + 本页抽取结果。

    ``coord_space`` 一律 ``absolute``（R8：归一化只在投影里做）；单位由 ``unit``
    显式声明（``pdf_points`` / ``image_pixels`` / ``none``），落 ``document_pages.quality``。
    """

    page_no: int
    render_kind: str = "text_layer"
    coord_space: str = "absolute"
    unit: str = "pdf_points"
    width: float | None = None
    height: float | None = None
    rotation: int = 0
    page_kind: str = "page"
    sheet_name: str | None = None
    # [{"text": str, "bbox": [l, t, r, b] | None, "bbox_source": str | None, "confidence": float | None}]
    lines: list[dict] = field(default_factory=list)
    text: str = ""
    image_bytes: bytes | None = None
    image_suffix: str = "png"
    image_ref: str | None = None
    status: str = "done"
    error: str | None = None
    fields: dict = field(default_factory=dict)
    normalized_fields: dict | None = None
    low_confidence_fields: list[str] = field(default_factory=list)
    has_stamp: bool | None = None
    confidence: float | None = None
    quality: dict = field(default_factory=dict)

    def page_kwargs(self) -> dict:
        quality = dict(self.quality or {})
        quality.setdefault("unit", self.unit)
        return {
            "page_no": int(self.page_no),
            "page_kind": self.page_kind,
            "sheet_name": self.sheet_name,
            "width": self.width,
            "height": self.height,
            "rotation": int(self.rotation or 0),
            "coord_space": self.coord_space,
            "render_kind": self.render_kind,
            "image_ref": self.image_ref,
            "quality": quality,
        }

    def bbox_source_of(self, line: Mapping[str, Any]) -> str | None:
        return line.get("bbox_source")


def material_from_dict(payload: Mapping[str, Any]) -> PageMaterial:
    """dict → :class:`PageMaterial`（供 ``process_document`` 的返回值与测试使用）。"""

    known = {f for f in PageMaterial.__dataclass_fields__}  # type: ignore[attr-defined]
    return PageMaterial(**{k: v for k, v in dict(payload).items() if k in known})


# ============================================================================
# 文件与页图路径
# ============================================================================


def task_run_key(prefix: str, task_id: uuid.UUID, doc_id: uuid.UUID | None = None) -> str:
    """任务驱动的幂等键（``ocr_runs.idempotency_key`` 是 ``varchar(64)``）。

    用 UUID 的 16 位十六进制前缀而不是完整 UUID：完整 ``task:doc`` 形态会超列宽
    （``DataError``），而同一租户内 64 位前缀碰撞概率可忽略；``reconcile`` 仍能按
    ``"{key}:"`` 前缀找回批量运行的每一行。
    """

    key = f"{prefix}:{uuid.UUID(str(task_id)).hex[:16]}"
    if doc_id is not None:
        key = f"{key}:{uuid.UUID(str(doc_id)).hex[:16]}"
    return key


def sha256_file(path: str | os.PathLike[str]) -> str:
    """文件字节的 sha256（内容寻址的单一输入）。读不了就抛（不伪造内容身份）。"""

    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def page_count_of(path: str | os.PathLike[str], file_type: str) -> int:
    """页数（PDF 用 fitz；图片 / DOCX 视为单页）。"""

    if file_type == "pdf":
        import fitz

        doc = fitz.open(str(path))
        try:
            return int(doc.page_count)
        finally:
            doc.close()
    return 1


def evidence_upload_root() -> Path:
    return app_settings.ensure_upload_root().resolve()


def evidence_page_relpath(
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    contract_id: uuid.UUID,
    document_id: uuid.UUID,
    revision_no: int,
    page_no: int,
    suffix: str = "png",
) -> str:
    """页图落盘的**相对**路径（相对 ``upload_root``；绝不写绝对路径进库）。"""

    return "/".join(
        [
            str(tenant_id),
            str(rule_set_id),
            str(contract_id),
            EVIDENCE_DIRNAME,
            str(document_id),
            f"r{int(revision_no)}",
            f"p{int(page_no)}.{suffix}",
        ]
    )


def resolve_evidence_image_ref(ref: str | os.PathLike[str]) -> Path:
    """把 ``image_ref`` 解析为绝对路径；**拒绝绝对路径与 ``..``**，并兜底 ``is_relative_to``。"""

    raw = str(ref or "")
    if not raw:
        raise ValueError("image_ref 不能为空")
    candidate = Path(raw)
    if candidate.is_absolute():
        raise ValueError(f"image_ref 必须是相对 upload_root 的路径: {raw!r}")
    if any(part == ".." for part in candidate.parts):
        raise ValueError(f"image_ref 不允许包含 '..': {raw!r}")
    root = evidence_upload_root()
    resolved = (root / candidate).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"image_ref 逃出 upload_root: {raw!r}")
    return resolved


def relative_upload_ref(path: str | os.PathLike[str]) -> str | None:
    """文件在 ``upload_root`` 内则返回相对引用，否则 ``None``（**绝不**存绝对路径进库）。"""

    try:
        resolved = Path(path).resolve()
        root = evidence_upload_root()
    except OSError:  # pragma: no cover - 路径不可解析
        return None
    if not resolved.is_relative_to(root):
        return None
    return resolved.relative_to(root).as_posix()


def _document_scope(db: Session, document: Document) -> tuple[uuid.UUID, uuid.UUID]:
    """取 ``(rule_set_id, contract_id)``（页图目录分层用）。"""

    contract = db.execute(
        select(Contract).where(
            Contract.tenant_id == document.tenant_id, Contract.id == document.contract_id
        )
    ).scalars().first()
    rule_set_id = getattr(contract, "rule_set_id", None) or uuid.UUID(int=0)
    return rule_set_id, document.contract_id


def persist_page_image(
    db: Session,
    document: Document,
    *,
    revision: DocumentRevision,
    page_no: int,
    payload: bytes,
    suffix: str = "png",
) -> str:
    """把页渲染图写到 ``_evidence/{doc}/r{n}/p{n}.png``，返回相对引用。"""

    rule_set_id, contract_id = _document_scope(db, document)
    rel = evidence_page_relpath(
        tenant_id=document.tenant_id,
        rule_set_id=rule_set_id,
        contract_id=contract_id,
        document_id=document.id,
        revision_no=revision.revision_no,
        page_no=page_no,
        suffix=suffix,
    )
    target = resolve_evidence_image_ref(rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return rel


# ============================================================================
# 修订（内容寻址）
# ============================================================================


def ensure_revision(
    db: Session,
    document: Document,
    *,
    ingest_source: str,
    page_count: int = 0,
    original_ref: str | None = None,
    created_by: str | None = None,
    content_hash: str | None = None,
) -> DocumentRevision:
    """按内容身份复用修订；未命中则分配 ``revision_no``（串行化 + 撞键重试一次）。

    ``content_hash``（**E4.4 加性参数**，默认 ``None`` ⇒ 逐字现状）：显式给出内容身份时
    **不读文件字节**（存量回填的内容身份是旧载荷文本，文件可能已被替换）；身份不是文件字节
    ⇒ ``byte_size`` 如实留 ``None``（不把新字节挂到旧文本上）。给值必须是 64 位小写十六进制。
    """

    if ingest_source not in REVISION_INGEST_SOURCES:
        raise ValueError(f"非法 ingest_source: {ingest_source!r}")
    if content_hash is None:
        content_hash = sha256_file(document.file_path)
        try:
            byte_size: int | None = os.path.getsize(document.file_path)
        except OSError:  # pragma: no cover - 文件刚被删
            byte_size = None
    else:
        content_hash = str(content_hash)
        if not _CONTENT_HASH_PATTERN.fullmatch(content_hash):
            raise ValueError(f"非法 content_hash: {content_hash!r}（须为 64 位小写十六进制）")
        byte_size = None

    def _find() -> DocumentRevision | None:
        return db.execute(
            select(DocumentRevision).where(
                DocumentRevision.tenant_id == document.tenant_id,
                DocumentRevision.document_id == document.id,
                DocumentRevision.content_hash == content_hash,
            )
        ).scalars().first()

    existing = _find()
    if existing is not None:
        return existing

    # ``documents`` 行 FOR UPDATE：同文档并发上传时串行化 revision_no 分配。
    db.execute(
        select(Document.id).where(Document.id == document.id).with_for_update()
    ).scalar()
    existing = _find()
    if existing is not None:
        return existing

    max_no = db.execute(
        select(func.max(DocumentRevision.revision_no)).where(
            DocumentRevision.tenant_id == document.tenant_id,
            DocumentRevision.document_id == document.id,
        )
    ).scalar()
    revision = DocumentRevision(
        tenant_id=document.tenant_id,
        document_id=document.id,
        revision_no=int(max_no or 0) + 1,
        content_hash=content_hash,
        mime_type=document.file_type,
        page_count=int(page_count or 0),
        byte_size=byte_size,
        original_ref=original_ref if original_ref is not None else document.file_path,
        ingest_source=ingest_source,
        created_by=created_by,
    )
    savepoint = db.begin_nested()
    db.add(revision)
    try:
        db.flush()
        savepoint.commit()
    except IntegrityError:
        # 并发插入撞唯一约束：回退到既有行（**重读重试一次**，不吞异常也不换内容身份）
        savepoint.rollback()
        found = _find()
        if found is None:
            raise
        return found
    return revision


# ============================================================================
# 页（内容列一次落定 + 状态列 checkpoint）
# ============================================================================


def ensure_pages(
    db: Session,
    revision: DocumentRevision,
    specs: Iterable[PageMaterial | Mapping[str, Any]],
) -> dict[int, DocumentPage]:
    """按 ``page_no`` 幂等建页（已存在的行**不更新内容列**——内容列是不可变事实）。"""

    existing = {
        int(page.page_no): page
        for page in db.execute(
            select(DocumentPage).where(
                DocumentPage.tenant_id == revision.tenant_id,
                DocumentPage.revision_id == revision.id,
            )
        ).scalars()
    }
    for spec in specs:
        material = spec if isinstance(spec, PageMaterial) else material_from_dict(spec)
        kwargs = material.page_kwargs()
        page_no = int(kwargs["page_no"])
        if page_no in existing:
            continue
        page = DocumentPage(
            tenant_id=revision.tenant_id, revision_id=revision.id, **kwargs
        )
        db.add(page)
        existing[page_no] = page
    db.flush()
    return existing


def pages_of_revision(db: Session, revision: DocumentRevision) -> dict[int, DocumentPage]:
    return {
        int(page.page_no): page
        for page in db.execute(
            select(DocumentPage).where(
                DocumentPage.tenant_id == revision.tenant_id,
                DocumentPage.revision_id == revision.id,
            )
        ).scalars()
    }


def claim_page_for_ingest(db: Session, page: DocumentPage | None) -> None:
    """首次处理也计入 ``attempt_count``（语义＝"该页被处理的次数"，含首次）。

    页行可能在识别**之后**才建（raster 页要先落图才能过 CHECK），因此不能只靠
    ``mark_page(running)`` 计数；done 页不会被重新 claim ⇒ 恢复时计数不变。
    """

    if page is None:
        return
    if int(page.attempt_count or 0) == 0 and page.started_at is None:
        page.attempt_count = 1
        page.started_at = _utcnow()
        db.flush()


def mark_page(
    db: Session,
    page: DocumentPage | None,
    status: str,
    *,
    error: str | None = None,
    touch_attempt: bool = False,
    now: datetime | None = None,
) -> None:
    """推进页状态（只写状态列；内容列由 ORM 守卫 + DB 触发器冻结）。"""

    if status not in PAGE_INGEST_STATUSES:
        raise ValueError(f"非法页状态: {status!r}")
    if page is None:
        return
    stamp = now or _utcnow()
    if status == "running":
        page.started_at = page.started_at or stamp
        if touch_attempt:
            page.attempt_count = int(page.attempt_count or 0) + 1
    if status in ("done", "failed", "partial"):
        page.finished_at = stamp
    page.ingest_status = status
    page.error = error
    db.flush()


# ============================================================================
# run
# ============================================================================


def latest_run(db: Session, revision: DocumentRevision) -> OcrRun | None:
    return db.execute(
        select(OcrRun)
        .where(
            OcrRun.tenant_id == revision.tenant_id,
            OcrRun.revision_id == revision.id,
        )
        .order_by(OcrRun.created_at.desc())
        .limit(1)
    ).scalars().first()


def claim_run(
    db: Session,
    *,
    document: Document,
    revision: DocumentRevision,
    run_kind: str,
    page_scope: Sequence[int],
    flags_snapshot: Mapping[str, Any] | None = None,
    engine: str | None = None,
    model_name: str | None = None,
    prompt_snapshot: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
    stats: Mapping[str, Any] | None = None,
    attempt: int | None = None,
    parent_run_id: uuid.UUID | None = None,
    idempotency_key: str | None = None,
) -> OcrRun:
    """创建（或幂等命中）一次运行，并把它置为 ``running``。"""

    if run_kind not in RUN_KINDS:
        raise ValueError(f"非法 run_kind: {run_kind!r}（词表冻结 5 值，不得新增）")
    if idempotency_key is not None:
        existing = db.execute(
            select(OcrRun).where(
                OcrRun.tenant_id == document.tenant_id,
                OcrRun.idempotency_key == idempotency_key,
            )
        ).scalars().first()
        if existing is not None:
            return existing
    if attempt is None:
        previous = db.execute(
            select(func.max(OcrRun.attempt)).where(
                OcrRun.tenant_id == document.tenant_id,
                OcrRun.revision_id == revision.id,
                OcrRun.run_kind == run_kind,
            )
        ).scalar()
        attempt = int(previous or 0) + 1
    if parent_run_id is None:
        previous_run = latest_run(db, revision)
        parent_run_id = previous_run.id if previous_run is not None else None
    run = OcrRun(
        tenant_id=document.tenant_id,
        document_id=document.id,
        revision_id=revision.id,
        parent_run_id=parent_run_id,
        run_kind=run_kind,
        status="running",
        attempt=int(attempt),
        page_scope=[int(no) for no in page_scope],
        engine=engine,
        model_name=model_name,
        prompt_snapshot=dict(prompt_snapshot or {}),
        config=dict(config or {}),
        feature_flags_snapshot=dict(flags_snapshot or {}),
        stats=dict(stats or {}),
        idempotency_key=idempotency_key,
        started_at=_utcnow(),
    )
    db.add(run)
    db.flush()
    return run


def finish_run(
    db: Session,
    run: OcrRun,
    *,
    status: str,
    error: str | None = None,
    stats: Mapping[str, Any] | None = None,
) -> OcrRun:
    run.status = status
    run.error = error
    if stats:
        merged = dict(run.stats or {})
        merged.update(dict(stats))
        run.stats = merged
    run.finished_at = _utcnow()
    db.flush()
    return run


# ============================================================================
# span / 候选（追加型；指纹幂等）
# ============================================================================


def persist_spans(
    db: Session,
    *,
    revision: DocumentRevision,
    pages_by_no: Mapping[int, DocumentPage],
    run: OcrRun | None,
    materials: Iterable[PageMaterial],
    ordinal_offset: int = 0,
) -> dict[int, list[EvidenceSpan]]:
    """逐页落 ``kind='line'`` 的 span（指纹幂等；**逐字存 OCR 原文，不改写**）。

    ``ordinal_offset``（**E5.2 加性参数**，默认 ``0`` ⇒ 默认路径逐字不变）：新运行要给
    同一页追加 span 时必须偏移 ordinal —— ``span_fingerprint`` 是**修订级**的
    （``revision, page_no, kind, ordinal, text_sha256``），同 ordinal 同文本的新 run
    会被旧指纹吞掉（丢 run 溯源）。偏移量由调用方给（``evidence_retriever`` 取该页
    现有最大 ordinal + 1）。
    """

    offset = int(ordinal_offset)
    if offset < 0:
        raise ValueError("ordinal_offset 不能为负")
    known = {
        str(row)
        for row in db.execute(
            select(EvidenceSpan.span_fingerprint).where(
                EvidenceSpan.tenant_id == revision.tenant_id,
                EvidenceSpan.revision_id == revision.id,
            )
        ).scalars()
    }
    created: dict[int, list[EvidenceSpan]] = {}
    for material in materials:
        page = pages_by_no.get(int(material.page_no))
        if page is None:
            continue
        bucket: list[EvidenceSpan] = []
        for index, line in enumerate(material.lines or []):
            text = str(line.get("text") or "")
            if not text:
                continue
            ordinal = offset + index
            text_hash = sha256_text(text)
            fingerprint = span_fingerprint(
                revision_id=revision.id,
                page_no=int(material.page_no),
                kind="line",
                ordinal=ordinal,
                text_sha256=text_hash,
            )
            if fingerprint in known:
                continue
            bbox = line.get("bbox")
            bbox = list(bbox) if isinstance(bbox, (list, tuple)) and len(bbox) == 4 else None
            source = line.get("bbox_source") if bbox is not None else None
            if bbox is not None and source is None:
                source = "native_pdf" if material.render_kind == "text_layer" else "rapidocr"
            confidence = line.get("confidence")
            try:
                confidence = None if confidence is None else float(confidence)
            except (TypeError, ValueError):  # pragma: no cover - 桩数据异常
                confidence = None
            span = EvidenceSpan(
                tenant_id=revision.tenant_id,
                revision_id=revision.id,
                page_id=page.id,
                page_no=int(material.page_no),
                ocr_run_id=run.id if run is not None else None,
                kind="line",
                ordinal=ordinal,
                text=text,
                text_sha256=text_hash,
                bbox_left=None if bbox is None else float(bbox[0]),
                bbox_top=None if bbox is None else float(bbox[1]),
                bbox_right=None if bbox is None else float(bbox[2]),
                bbox_bottom=None if bbox is None else float(bbox[3]),
                bbox_source=source,
                coord_space=material.coord_space,
                confidence=confidence,
                span_fingerprint=fingerprint,
            )
            db.add(span)
            known.add(fingerprint)
            bucket.append(span)
        created[int(material.page_no)] = bucket
    db.flush()
    return created


def _raw_text_of(value: Any) -> str:
    if isinstance(value, str):
        return value
    return canonical_json(value)


def persist_candidates(
    db: Session,
    *,
    document: Document,
    revision: DocumentRevision,
    run: OcrRun,
    fields_by_page: Mapping[int | None, Mapping[str, Any]],
    normalized_by_page: Mapping[int | None, Mapping[str, Any]] | None = None,
    low_confidence_by_page: Mapping[int | None, Iterable[str]] | None = None,
    origin: str = "llm_field_extract",
    need_id: uuid.UUID | None = None,
    sheet_name_by_page: Mapping[int | None, str | None] | None = None,
    normalization_by_key: Mapping[str, Mapping[str, Any]] | None = None,
    fact_type_by_key: Mapping[str, str] | None = None,
) -> list[FactCandidate]:
    """落候选（多页多值**并存**：指纹含页号，绝不互相覆盖）。

    ``normalization_by_key`` / ``fact_type_by_key``（**E4.4 加性参数**，默认 ``None`` ⇒
    逐字现状）：按字段键**覆盖**归一化字典（如 ``legacy_projection`` / ``legacy_filename_override``）
    与事实类型（如印章 ``boolean``）。存量回填**不猜**类型与置信度——只有已知事实才声明。
    """

    if origin not in CANDIDATE_ORIGINS:
        raise ValueError(f"非法候选来源: {origin!r}")
    known = {
        str(row)
        for row in db.execute(
            select(FactCandidate.candidate_fingerprint).where(
                FactCandidate.tenant_id == document.tenant_id,
                FactCandidate.ocr_run_id == run.id,
            )
        ).scalars()
    }
    created: list[FactCandidate] = []
    for page_no, fields in fields_by_page.items():
        normalized = dict((normalized_by_page or {}).get(page_no) or {})
        low_confidence = {
            str(name) for name in ((low_confidence_by_page or {}).get(page_no) or [])
        }
        sheet_name = (sheet_name_by_page or {}).get(page_no)
        for key, value in dict(fields or {}).items():
            key = str(key)
            if not key or key.startswith("__"):
                continue  # 内部键（__inferred_doc_type__ 等）走 run stats，不是字段
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            raw_text = _raw_text_of(value)
            normalized_value = normalized.get(key, value)
            if normalized_value is None:
                normalized_value = value
            normalization: dict[str, Any] = {
                "converter": "llm_field_extract",
                "replayable": True,
            }
            overrides = (normalization_by_key or {}).get(key)
            if isinstance(overrides, Mapping):
                normalization.update(dict(overrides))
            if key in low_confidence:
                # 低置信只标事实、**不编造 confidence**（页级/文档级置信度不下放）
                normalization["flags"] = [LOW_CONFIDENCE_FLAG]
            fact_type: str | None = None
            declared_type = (fact_type_by_key or {}).get(key)
            if declared_type is not None:
                if declared_type not in FACT_TYPES:
                    raise ValueError(f"非法 fact_type: {declared_type!r}")
                fact_type = str(declared_type)
            fingerprint = candidate_fingerprint(
                field_key=key,
                page_no=None if page_no is None else int(page_no),
                sheet_name=sheet_name,
                raw_text=raw_text,
                normalized_value=normalized_value,
                status="present",
            )
            if fingerprint in known:
                continue
            candidate = FactCandidate(
                tenant_id=document.tenant_id,
                document_id=document.id,
                revision_id=revision.id,
                ocr_run_id=run.id,
                need_id=need_id,
                field_key=key,
                fact_type=fact_type,
                raw_text=raw_text,
                normalized_value=normalized_value,
                normalization=normalization,
                status="present",
                confidence=None,
                page_no=None if page_no is None else int(page_no),
                sheet_name=sheet_name,
                origin=origin,
                candidate_fingerprint=fingerprint,
            )
            db.add(candidate)
            known.add(fingerprint)
            created.append(candidate)
    db.flush()
    return created


# ============================================================================
# 页状态机 / 文档状态（唯一判定点与唯一写点）
# ============================================================================


def compute_document_ocr_status(
    pages: Sequence[Any], run: Any, expected_page_count: int | None = None
) -> str:
    """``done ⇔ pages 非空 ∧ **不缺页** ∧ 每页 done ∧ run done``（**唯一判定点**）。

    ``expected_page_count``（Q6 加固）：应有页数大于已落库页行数时**不得 done**——
    缺失页行（还没跑到 / 落库失败）不是"这一页完成了"，而是"这一页没有状态"。
    其余顺序：有任何 ``done`` 页 ⇒ ``partial``；全非 done 且有 ``failed``（页或 run）⇒
    ``failed``；页面/运行显式 ``partial`` ⇒ ``partial``；否则 ``pending``。
    """

    if not pages or run is None:
        return "pending"
    statuses = [str(getattr(page, "ingest_status", "") or "") for page in pages]
    run_status = str(getattr(run, "status", "") or "")
    expected = int(expected_page_count or 0)
    pages_complete = expected <= 0 or len(pages) >= expected
    if pages_complete and all(status == "done" for status in statuses) and run_status == "done":
        return "done"
    if any(status == "done" for status in statuses):
        return "partial"
    if any(status == "failed" for status in statuses) or run_status == "failed":
        return "failed"
    if any(status == "partial" for status in statuses) or run_status == "partial":
        return "partial"
    return "pending"


def apply_document_ocr_status(
    db: Session,
    document: Document,
    pages: Sequence[Any],
    run: Any,
    expected_page_count: int | None = None,
) -> str:
    """live 档**唯一**写 ``documents.ocr_status`` 的地方。"""

    status = compute_document_ocr_status(pages, run, expected_page_count)
    if getattr(document, DOCUMENTS_STATUS_COLUMN, None) != status:
        setattr(document, DOCUMENTS_STATUS_COLUMN, status)
        db.flush()
    return status


def submittable_pages(pages: Sequence[Any]) -> list[int]:
    """``(pending, failed, partial)`` ∪（``running`` 且 claim 陈旧）——判据是**页状态**。"""

    now = _utcnow()
    out: list[int] = []
    for page in pages:
        status = str(getattr(page, "ingest_status", "") or "pending")
        page_no = int(getattr(page, "page_no", 0) or 0)
        if page_no < 1:
            continue
        if status in ("pending", "failed", "partial"):
            out.append(page_no)
        elif status == "running":
            started = getattr(page, "started_at", None)
            if started is None or (now - started) > timedelta(minutes=STALE_CLAIM_MINUTES):
                out.append(page_no)
    return sorted(set(out))


def resumable_page_numbers(
    db: Session,
    revision: DocumentRevision,
    *,
    expected_page_count: int | None = None,
    run: OcrRun | None = None,
) -> list[int]:
    """恢复时要跑的页号：未完成页 + 尚未建行的页（缺失即 pending）。"""

    if run is None:
        run = latest_run(db, revision)
    pages = pages_of_revision(db, revision)
    scope = set(submittable_pages(list(pages.values())))
    if expected_page_count:
        scope |= set(range(1, int(expected_page_count) + 1)) - set(pages)
    if run is not None and str(run.status) == "failed":
        # 上一次 run 已判失败：running 页即便未超时也一并重跑（否则永远卡在 running）
        scope |= {
            int(page.page_no) for page in pages.values() if page.ingest_status == "running"
        }
    return sorted(scope)


# ============================================================================
# 采集编排
# ============================================================================


@dataclass
class IngestContext:
    mode: str
    ingest_source: str
    revision: DocumentRevision
    run: OcrRun
    pages: dict[int, DocumentPage]
    resume_scope: list[int]
    expected_page_count: int
    low_confidence_by_page: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def begin_ingest(
    db: Session,
    *,
    document: Document,
    mode: str,
    ingest_source: str,
    run_kind: str,
    page_count: int,
    flags_snapshot: Mapping[str, Any] | None = None,
    engine: str | None = None,
    model_name: str | None = None,
    prompt_snapshot: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
    idempotency_key: str | None = None,
    parent_run_id: uuid.UUID | None = None,
    materials: Iterable[PageMaterial] | None = None,
    page_scope: Sequence[int] | None = None,
) -> IngestContext:
    """建修订/页 + claim run + 标记 running（**页级 checkpoint 的起点**）。"""

    if mode == MODE_OFF:
        raise RuntimeError("off 档不得进入证据采集（旧链路逐字节不变）")
    revision = ensure_revision(
        db, document, ingest_source=ingest_source, page_count=int(page_count or 0)
    )
    material_list = list(materials or [])
    # 只有"内容列齐备"的页才能预建行：``render_kind='raster'`` 必须先落图
    # （CHECK 不允许无图 raster）⇒ 这类页在 :func:`ingest_page_material` 里建。
    ready = [
        material
        for material in material_list
        if not (material.render_kind == "raster" and not material.image_ref)
    ]
    if ready:
        ensure_pages(db, revision, ready)
    pages = pages_of_revision(db, revision)
    resume_scope = (
        [int(no) for no in page_scope]
        if page_scope is not None
        else resumable_page_numbers(db, revision, expected_page_count=int(page_count or 0))
    )
    run = claim_run(
        db,
        document=document,
        revision=revision,
        run_kind=run_kind,
        page_scope=resume_scope,
        flags_snapshot=flags_snapshot,
        engine=engine,
        model_name=model_name,
        prompt_snapshot=prompt_snapshot,
        config=config,
        parent_run_id=parent_run_id,
        idempotency_key=idempotency_key,
    )
    for page_no in resume_scope:
        page = pages.get(int(page_no))
        if page is not None and page.ingest_status in ("pending", "running", "failed", "partial"):
            mark_page(db, page, "running", touch_attempt=True)
    return IngestContext(
        mode=mode,
        ingest_source=ingest_source,
        revision=revision,
        run=run,
        pages=pages,
        resume_scope=resume_scope,
        expected_page_count=int(page_count or 0),
    )


def ingest_page_material(
    db: Session,
    ctx: IngestContext,
    material: PageMaterial,
    *,
    origin: str = "llm_field_extract",
) -> DocumentPage:
    """把一页的素材落库（建/取页行 → 落图 → 落 span → 落候选 → 推进页状态）。"""

    page_no = int(material.page_no)
    if material.render_kind == "embedded_image" and not material.image_ref:
        # PNG/JPG：不复制文件，引用原文件（相对 upload_root；不在根内则如实 NULL）
        document = _document_of(db, ctx)
        material.image_ref = relative_upload_ref(document.file_path)
    if material.image_bytes is not None and not material.image_ref:
        # 内容列在 INSERT 时必须齐备（``render_kind='raster'`` 无图会被 CHECK 拒绝），
        # 因此**先落图再建页行**；页行一旦落库，内容列即冻结（改内容必须新修订）。
        material.image_ref = persist_page_image(
            db,
            _document_of(db, ctx),
            revision=ctx.revision,
            page_no=page_no,
            payload=material.image_bytes,
            suffix=material.image_suffix,
        )
    pages = ensure_pages(db, ctx.revision, [material])
    ctx.pages.update(pages)
    page = ctx.pages[page_no]
    claim_page_for_ingest(db, page)
    persist_spans(
        db,
        revision=ctx.revision,
        pages_by_no={page_no: page},
        run=ctx.run,
        materials=[material],
    )
    persist_candidates(
        db,
        document=_document_of(db, ctx),
        revision=ctx.revision,
        run=ctx.run,
        fields_by_page={page_no: material.fields or {}},
        normalized_by_page={page_no: material.normalized_fields or {}},
        low_confidence_by_page={page_no: material.low_confidence_fields or []},
        origin=origin,
        sheet_name_by_page={page_no: material.sheet_name},
    )
    mark_page(
        db,
        page,
        "done" if material.status == "done" else ("partial" if material.status == "partial" else "failed"),
        error=material.error,
    )
    return page


def persist_document_fields(
    db: Session,
    ctx: IngestContext,
    fields: Mapping[str, Any],
    *,
    normalized_fields: Mapping[str, Any] | None = None,
    origin: str = "llm_field_extract",
) -> list[FactCandidate]:
    """文档级字段落候选（``page_no=None``）：绝不硬塞给某一页。"""

    if not fields:
        return []
    return persist_candidates(
        db,
        document=_document_of(db, ctx),
        revision=ctx.revision,
        run=ctx.run,
        fields_by_page={None: dict(fields)},
        normalized_by_page={None: dict(normalized_fields or {})},
        origin=origin,
    )


def _document_of(db: Session, ctx: IngestContext) -> Document:
    """按修订归属取回文档行（本模块只读它，写只写状态列）。"""

    return db.execute(
        select(Document).where(
            Document.tenant_id == ctx.revision.tenant_id,
            Document.id == ctx.revision.document_id,
        )
    ).scalars().one()


def finish_ingest(
    db: Session,
    ctx: IngestContext,
    *,
    materials: Iterable[PageMaterial],
    run_status: str,
    error: str | None = None,
    stats: Mapping[str, Any] | None = None,
    run_fields: Mapping[str, Any] | None = None,
    has_stamp: Any = None,
    confidence: Any = None,
    inferred_doc_type: str | None = None,
    replace_fields: bool = False,
    run_page_texts: Mapping[int, str] | None = None,
) -> dict:
    """收尾：补齐未产出的页 → run 终态 → 文档状态 → （live）投影 / （shadow）标记。

    ``replace_fields=True`` 表示"这次覆盖了全部页"⇒ live 投影按旧链路语义整字典替换字段。
    ``run_page_texts`` 是本次运行各页的**原文**（``{page_no: text}``）：``ocr_text`` 用原文，
    不用 span 重建（span 只有本地 OCR 行级结果，重建会丢 VLM 独有文本）。
    """

    document = _document_of(db, ctx)
    produced = {int(material.page_no) for material in materials}
    for page_no in range(1, max(ctx.expected_page_count, 0) + 1):
        page = ctx.pages.get(page_no)
        if page is None or page_no in produced:
            continue
        if page.ingest_status in ("running", "pending"):
            mark_page(db, page, "failed", error=PAGE_ERROR_NO_RESULT)
    finish_run(db, ctx.run, status=run_status, error=error, stats=stats)

    pages = pages_of_revision(db, ctx.revision)
    ctx.pages = pages
    if ctx.mode == MODE_LIVE:
        # live 档文档状态由页状态机唯一判定；shadow 档**不得**改官方 ocr_status
        document_status = apply_document_ocr_status(
            db, document, list(pages.values()), ctx.run, ctx.expected_page_count
        )
    else:
        document_status = str(getattr(document, DOCUMENTS_STATUS_COLUMN, "") or "pending")

    payload: dict | None = None
    if ctx.mode == MODE_LIVE:
        payload = projection.project_document(
            db,
            document,
            run=ctx.run,
            run_fields=run_fields,
            has_stamp=has_stamp,
            confidence=confidence,
            inferred_doc_type=inferred_doc_type,
            mode=ctx.mode,
            replace_fields=replace_fields,
            run_page_texts=run_page_texts,
        )
    else:  # shadow：只落标记（旧结果零改动）
        payload = build_projection(
            pages=list(pages.values()),
            spans=list(
                db.execute(
                    select(EvidenceSpan).where(
                        EvidenceSpan.tenant_id == ctx.revision.tenant_id,
                        EvidenceSpan.revision_id == ctx.revision.id,
                    )
                ).scalars()
            ),
            canonical_facts=projection.load_active_canonical_facts(db, document),
            run_fields=dict(run_fields or {}),
            has_stamp=has_stamp,
            confidence=confidence,
            inferred_doc_type=inferred_doc_type,
        )
        projection.mark_shadow(
            db, document, payload, run=ctx.run, revision=ctx.revision
        )
    return {
        "mode": ctx.mode,
        "run_id": ctx.run.id,
        "revision_id": ctx.revision.id,
        "document_status": document_status,
        "page_statuses": {
            int(page.page_no): page.ingest_status for page in pages.values()
        },
        "projection": payload,
    }


def ingest_after_legacy(
    db: Session,
    document: Document,
    result: Mapping[str, Any],
    *,
    mode: str,
    ingest_source: str = "local_ocr",
    run_kind: str = "scanned_ocr",
    flags_snapshot: Mapping[str, Any] | None = None,
    engine: str | None = None,
    model_name: str | None = None,
    prompt_snapshot: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
    idempotency_key: str | None = None,
    page_count: int | None = None,
    run_fields: Mapping[str, Any] | None = None,
    normalized_fields: Mapping[str, Any] | None = None,
    replace_fields: bool = True,
) -> dict:
    """一次性收口（无逐页回调时的入口：测试、审查链路的漏补 OCR）。

    ``result`` 是 ``process_document`` 的返回值；``result["page_materials"]`` 提供逐页素材。
    """

    if mode == MODE_OFF:
        raise RuntimeError("off 档不得进入证据采集（旧链路逐字节不变）")
    materials = [
        material_from_dict(item) for item in list(result.get("page_materials") or [])
    ]
    total = int(page_count or len(materials) or 1)
    ctx = begin_ingest(
        db,
        document=document,
        mode=mode,
        ingest_source=ingest_source,
        run_kind=run_kind,
        page_count=total,
        flags_snapshot=flags_snapshot,
        engine=engine,
        model_name=model_name,
        prompt_snapshot=prompt_snapshot,
        config=config,
        idempotency_key=idempotency_key,
        materials=materials,
    )
    db.commit()  # 修订 + run + 页 claim 先落库：影子失败也能看见"跑过哪一次"
    for material in materials:
        # **刻意不**把文档级归一值灌给页素材（旧写法在这里 `material.normalized_fields =
        # dict(normalized_fields)`）：`persist_candidates` 按 `material.fields` 的键取
        # `normalized_fields` ⇒ 有页级字段的页会把**别的页**看到的值安到这一页头上（实测
        # 影子档 page-1 候选的 normalized_value 变成末页值），既伪造"这一页看到了这个值"，
        # 也让多页异值在证据层消失（E4.3 门⑤ 在 shadow 档因此看不见冲突）；而没有页级字段的
        # 页本就不会由它产生候选（死赋值）。
        # 文档级字段在下面的 `document_fields` 分支单独落库，并**显式**带 normalized_fields。
        ingest_page_material(db, ctx, material)
    document_fields = result.get("document_fields")
    if document_fields is None and not any(material.fields for material in materials):
        # 文本 PDF / DOCX（以及 `_ensure_fields` 补提）：字段是**文档级**的 ⇒ page_no=None，
        # 绝不硬塞给某一页（那会伪造"这一页看到了这个值"）。
        document_fields = dict(run_fields or {})
    if document_fields:
        persist_candidates(
            db,
            document=document,
            revision=ctx.revision,
            run=ctx.run,
            fields_by_page={None: dict(document_fields)},
            normalized_by_page={None: dict(normalized_fields or {})},
            origin="native_text" if ingest_source == "native_text" else "llm_field_extract",
        )
    if not materials:
        status = "failed"
    elif result.get("success") and all(material.status == "done" for material in materials):
        status = "done"
    else:
        status = "partial"
    return finish_ingest(
        db,
        ctx,
        materials=materials,
        run_page_texts={
            int(material.page_no): str(material.text or "")
            for material in materials
            if material.text
        },
        run_status=status,
        error=None if result.get("success") else str(result.get("error") or "OCR 失败"),
        stats={
            "pages": len(materials),
            "spans": sum(len(material.lines or []) for material in materials),
            "fields": len(run_fields or {}),
            "confidence": result.get("confidence"),
            "has_stamp": result.get("has_stamp"),
        },
        run_fields=run_fields,
        has_stamp=result.get("has_stamp"),
        confidence=result.get("confidence"),
        replace_fields=bool(replace_fields and len(ctx.resume_scope) >= int(ctx.expected_page_count or 0)),
    )


# ============================================================================
# 提示词身份（Q9b：只存 key / 哈希 / 来源，**不存正文、不伪造 version 字段**）
# ============================================================================


def prompt_keys_for(file_type: str) -> tuple[str, ...]:
    """某类文件用到的提示词 key（image 路径 / text 路径）。"""

    if file_type in ("png", "jpg", "jpeg"):
        return (
            "ocr.image.system",
            "ocr.image.fields_hint",
            "ocr.image.infer_hint",
            "ocr.image.infer_hint_free",
        )
    if file_type == "pdf":
        return (
            "ocr.image.system",
            "ocr.image.fields_hint",
            "ocr.image.infer_hint",
            "ocr.image.infer_hint_free",
            "ocr.text.system_template",
            "ocr.text.user_template",
            "ocr.text.system_free",
            "ocr.text.user_free",
        )
    return (
        "ocr.text.system_template",
        "ocr.text.user_template",
        "ocr.text.system_free",
        "ocr.text.user_free",
    )


def build_prompt_identity(
    db: Session | None, tenant_id: uuid.UUID | None, *, keys: Sequence[str]
) -> dict:
    """``{"prompt_keys": [...], "rendered_sha256": ..., "resolved_version": ...}``。

    ``rendered_sha256`` 在**任务启动时**取（运行期漂移登记 E8）；``PROMPT_META`` 没有
    version 字段 ⇒ ``resolved_version`` 取覆盖行的 ``updated_at`` 或 ``"builtin"``，
    **不伪造版本号**（内容身份＝哈希）。
    """

    rendered: dict[str, str] = {}
    resolved_version = "builtin"
    if db is not None and tenant_id is not None:
        from .settings_service import get_prompt

        for key in keys:
            try:
                rendered[key] = str(get_prompt(db, tenant_id, key) or "")
            except Exception:  # pragma: no cover - 读取失败不阻断任务创建
                rendered[key] = ""
        try:
            from ..models import SystemSetting

            rows = list(
                db.execute(
                    select(SystemSetting).where(
                        SystemSetting.tenant_id == tenant_id,
                        SystemSetting.key.in_(list(keys)),
                    )
                ).scalars()
            )
            stamps = [
                getattr(row, "updated_at", None)
                for row in rows
                if getattr(row, "updated_at", None) is not None
            ]
            if stamps:
                resolved_version = max(stamps).isoformat()
        except Exception:  # pragma: no cover - 覆盖行读取失败按 builtin
            resolved_version = "builtin"
    return {
        "prompt_keys": [str(key) for key in keys],
        "rendered_sha256": sha256_spec(rendered),
        "resolved_version": resolved_version,
    }


# ============================================================================
# 中断回收（页/run/文档三处一致）
# ============================================================================


def reconcile_evidence_state(
    db: Session,
    *,
    task_ids: Sequence[uuid.UUID],
    tenant_id: uuid.UUID | None = None,
) -> dict:
    """把中断任务的 run 置 failed、``running`` 页置 failed，并按模式重算文档状态。"""

    keys = {task_run_key("ocr-task", task_id) for task_id in task_ids}
    prefixes = tuple(f"{key}:" for key in keys)
    stmt = select(OcrRun).where(
        OcrRun.status.in_(("pending", "running")),
    )
    if tenant_id is not None:
        stmt = stmt.where(OcrRun.tenant_id == tenant_id)
    runs = [
        run
        for run in db.execute(stmt).scalars()
        if str(run.idempotency_key or "") in keys
        or str(run.idempotency_key or "").startswith(prefixes)
    ]
    recovered_runs = 0
    recovered_pages = 0
    documents: dict[uuid.UUID, tuple[Document, str]] = {}
    for run in runs:
        run.status = "failed"
        run.error = run.error or f"任务中断（{PAGE_ERROR_INTERRUPTED}）"
        run.finished_at = _utcnow()
        recovered_runs += 1
        pages = list(
            db.execute(
                select(DocumentPage).where(
                    DocumentPage.tenant_id == run.tenant_id,
                    DocumentPage.revision_id == run.revision_id,
                )
            ).scalars()
        )
        for page in pages:
            if page.ingest_status == "running":
                mark_page(db, page, "failed", error=PAGE_ERROR_INTERRUPTED)
                recovered_pages += 1
        document = db.execute(
            select(Document).where(
                Document.tenant_id == run.tenant_id, Document.id == run.document_id
            )
        ).scalars().first()
        if document is None:
            continue
        mode = resolve_evidence_mode(run.feature_flags_snapshot)
        if mode == MODE_LIVE:
            apply_document_ocr_status(db, document, pages, run)
            documents[document.id] = (document, mode)
    db.flush()
    return {
        "runs": recovered_runs,
        "pages": recovered_pages,
        "documents": len(documents),
    }


# ============================================================================
# 红线 2：人工修正沉淀（新 run + 新候选 + 删除键落 absent 裁决）
# ============================================================================


def correction_idempotency_key(
    document: Document, fields: Mapping[str, Any], *, has_stamp: Any, update_has_stamp: bool
) -> str:
    """同一次修正重复提交 ⇒ 命中同一条 run（重放不是新证据）。"""

    payload = {
        "document_id": str(document.id),
        "fields": dict(fields or {}),
        "has_stamp": has_stamp if update_has_stamp else None,
    }
    return f"hc:{document.id.hex}:{sha256_spec(payload)[:24]}"


def record_human_correction(
    db: Session,
    document: Document,
    *,
    fields: Mapping[str, Any],
    normalized_fields: Mapping[str, Any],
    removed_keys: Sequence[str],
    has_stamp: Any = None,
    update_has_stamp: bool = False,
    flags_snapshot: Mapping[str, Any] | None = None,
    decided_by: str = "human",
    created_by: str | None = None,
    mode: str = MODE_LIVE,
) -> dict:
    """人工修正走证据通道：新修订/新 run/新候选 + ``absent`` 裁决 + 重投影。

    旧候选与旧裁决**全部留痕**：候选是追加型（不 UPDATE），裁决用两段式取代
    （先标记 supersede 并 flush，再插新 active 行——部分唯一索引不能 DEFERRABLE）。

    ``mode='shadow'``：**只写候选**（+ 影子标记），不落裁决、不改旧列——影子档对官方结果
    零副作用（Q8 红线 2 裁决）。
    """

    revision = ensure_revision(
        db,
        document,
        ingest_source="human_correction",
        page_count=peak_page_count(db, document),
        created_by=created_by,
    )
    idempotency_key = correction_idempotency_key(
        document, fields, has_stamp=has_stamp, update_has_stamp=update_has_stamp
    )
    existing = db.execute(
        select(OcrRun).where(
            OcrRun.tenant_id == document.tenant_id,
            OcrRun.idempotency_key == idempotency_key,
        )
    ).scalars().first()
    if existing is not None:
        return {"run_id": existing.id, "replayed": True, "revision_id": revision.id}

    run = claim_run(
        db,
        document=document,
        revision=revision,
        run_kind="human_correction",
        page_scope=[],
        flags_snapshot=flags_snapshot,
        engine="human",
        model_name=None,
        prompt_snapshot=None,
        config={"fields": sorted(str(key) for key in fields.keys())},
        idempotency_key=idempotency_key,
    )
    persist_candidates(
        db,
        document=document,
        revision=revision,
        run=run,
        fields_by_page={None: dict(fields or {})},
        normalized_by_page={None: dict(normalized_fields or {})},
        origin="human_correction",
    )
    if update_has_stamp and has_stamp is not None:
        persist_candidates(
            db,
            document=document,
            revision=revision,
            run=run,
            fields_by_page={None: {HAS_STAMP_FIELD_KEY: bool(has_stamp)}},
            normalized_by_page={None: {HAS_STAMP_FIELD_KEY: bool(has_stamp)}},
            origin="human_correction",
        )
    if mode != MODE_LIVE:
        payload = build_projection(
            pages=list(pages_of_revision(db, revision).values()),
            spans=[],
            canonical_facts=[],
            run_fields=dict(fields or {}),
            has_stamp=has_stamp,
        )
        projection.mark_shadow(db, document, payload, run=run, revision=revision)
        finish_run(db, run, status="done", stats={"fields": len(fields or {}), "shadow": True})
        return {
            "run_id": run.id,
            "revision_id": revision.id,
            "replayed": False,
            "superseded": 0,
            "document_status": getattr(document, DOCUMENTS_STATUS_COLUMN, "pending"),
            "projection": payload,
            "shadow": True,
        }
    superseded = 0
    for key in [str(name) for name in removed_keys if str(name).strip()]:
        if key == HAS_STAMP_FIELD_KEY:
            continue
        superseded += _supersede_slot(db, document, key, status="absent", run=run, decided_by=decided_by)
    for key in [str(name) for name in (fields or {}) if str(name).strip()]:
        superseded += _supersede_slot(
            db,
            document,
            key,
            status="present",
            run=run,
            decided_by=decided_by,
            normalized_fields=normalized_fields,
        )
    if update_has_stamp:
        # 明确把章判成"未知"（None）⇒ 落 absent 裁决：投影里 has_stamp 变 NULL，
        # 而不是伪造一个 False。
        superseded += _supersede_slot(
            db,
            document,
            HAS_STAMP_FIELD_KEY,
            status="present" if has_stamp is not None else "absent",
            run=run,
            decided_by=decided_by,
            normalized_fields={HAS_STAMP_FIELD_KEY: has_stamp},
        )
    finish_run(db, run, status="done", stats={"fields": len(fields or {}), "absent": len(removed_keys)})
    pages = list(pages_of_revision(db, revision).values())
    document_status = apply_document_ocr_status(
        db, document, pages, run
    ) if pages else getattr(document, DOCUMENTS_STATUS_COLUMN, "pending")
    payload = projection.project_document(
        db,
        document,
        run=run,
        run_fields=None,
        has_stamp=merge_correction_has_stamp(document, has_stamp, update_has_stamp),
        confidence=None,
        mode=MODE_LIVE,
    )
    return {
        "run_id": run.id,
        "revision_id": revision.id,
        "replayed": False,
        "superseded": superseded,
        "document_status": document_status,
        "projection": payload,
    }


def merge_correction_has_stamp(document: Document, has_stamp: Any, update_has_stamp: bool) -> Any:
    """修正里的印章结论：只有显式更新才带值（None = 明确判"未知"）。"""

    if not update_has_stamp:
        return None
    return bool(has_stamp) if has_stamp is not None else None


def peak_page_count(db: Session, document: Document) -> int:
    """历史最大页数（人工修正沿用当前修订的页规模，不重读原文件）。"""

    revision = projection.current_revision(db, document)
    if revision is None:
        return 0
    value = db.execute(
        select(func.max(DocumentPage.page_no)).where(
            DocumentPage.tenant_id == document.tenant_id,
            DocumentPage.revision_id == revision.id,
        )
    ).scalar()
    return int(value or 0)


def _slot_key(field_key: str, *, page_no: int | None = None, sheet_name: str | None = None) -> str:
    scope = "document" if page_no is None else f"page:{int(page_no)}"
    if sheet_name:
        scope = f"{scope}:sheet:{sheet_name}"
    return f"{field_key}@{scope}"


def _supersede_slot(
    db: Session,
    document: Document,
    field_key: str,
    *,
    status: str,
    run: OcrRun | None,
    decided_by: str = "human",
    normalized_fields: Mapping[str, Any] | None = None,
    conflicting: Mapping[str, Any] | None = None,
    # ---- Task E5.4 的**加性**入参：全部默认 None/() ⇒ E4.3 人工修正路径零行为变化 ----
    need_id: uuid.UUID | None = None,
    plan_id: uuid.UUID | None = None,
    fact_type: str | None = None,
    raw_text: str | None = None,
    page_no: int | None = None,
    sheet_name: str | None = None,
    currency: str | None = None,
    unit: str | None = None,
    confidence: float | None = None,
    normalization: Mapping[str, Any] | None = None,
    source_span_ids: Sequence[str] = (),
    supporting_candidate_ids: Sequence[str] = (),
    selected_candidate_id: uuid.UUID | None = None,
) -> int:
    """两段式取代一个槽位（``slot_key`` 上的 active 部分唯一）。

    **E4.3 门⑤ / E5.4 共用同一槽位与同一取代链**：``status='conflicting'`` 时由
    ``conflicting`` 给出 ``raw_text``（按页序 ``" / "`` 连接）、``page_no``、``currency``
    与引用集合，``selected_candidate_id`` 如实 NULL（冲突没有"被选中的那一个"）。

    E5.4 只把"这一条裁决属于谁 / 裁决内容是什么"做成**加性入参**（默认值即旧行为）：
    ``need_id`` / ``plan_id`` 登记归属，``raw_text`` / ``page_no`` / ``currency`` / ``unit`` /
    ``fact_type`` / ``normalization`` / ``confidence`` / ``source_span_ids`` /
    ``selected_candidate_id`` 让"候选级证据"能落成"槽位级裁决"。
    """

    slot_key = _slot_key(field_key)
    active = db.execute(
        select(CanonicalFact).where(
            CanonicalFact.tenant_id == document.tenant_id,
            CanonicalFact.document_id == document.id,
            CanonicalFact.slot_key == slot_key,
            CanonicalFact.superseded_by_fact_id.is_(None),
        )
    ).scalars().first()
    selected: FactCandidate | None = None
    if status == "present" and run is not None:
        selected = db.execute(
            select(FactCandidate)
            .where(
                FactCandidate.tenant_id == document.tenant_id,
                FactCandidate.ocr_run_id == run.id,
                FactCandidate.field_key == field_key,
            )
            .order_by(FactCandidate.created_at.desc())
            .limit(1)
        ).scalars().first()
    if status == "conflicting":
        payload = dict(conflicting or {})
        new_fact = CanonicalFact(
            tenant_id=document.tenant_id,
            document_id=document.id,
            plan_id=plan_id,
            need_id=need_id,
            field_key=field_key,
            slot_key=slot_key,
            status="conflicting",
            fact_type=None,
            raw_text=payload.get("raw_text"),
            # 冲突**不投影选中值**（R9）：normalized_value 留空，谁都不冒充"选中的值"
            normalized_value=None,
            normalization={"converter": "quality_gate"},
            confidence=None,
            currency=payload.get("currency"),
            page_no=payload.get("page_no"),
            sheet_name=payload.get("sheet_name"),
            selected_candidate_id=None,
            supporting_candidate_ids=[
                str(item) for item in payload.get("supporting_candidate_ids") or []
            ],
            source_span_ids=[str(item) for item in payload.get("source_span_ids") or []],
            decided_by=decided_by,
        )
        if active is not None:
            new_fact.id = uuid.uuid4()
            active.superseded_by_fact_id = new_fact.id
            active.superseded_at = _utcnow()
            db.flush()
            db.add(new_fact)
            db.flush()
            return 1
        db.add(new_fact)
        db.flush()
        return 0
    value = None
    if normalized_fields is not None and field_key in normalized_fields:
        value = normalized_fields.get(field_key)
    if value is None and selected is not None:
        value = selected.normalized_value
    resolved_raw = raw_text
    if resolved_raw is None and selected is not None:
        resolved_raw = selected.raw_text
    new_fact = CanonicalFact(
        tenant_id=document.tenant_id,
        document_id=document.id,
        plan_id=plan_id,
        need_id=need_id,
        field_key=field_key,
        slot_key=slot_key,
        status=status,
        fact_type=fact_type,
        raw_text=resolved_raw,
        normalized_value=value if status == "present" else None,
        normalization=(
            dict(normalization)
            if normalization is not None
            else {"converter": "human_correction"}
        ),
        confidence=confidence,
        currency=currency,
        unit=unit,
        page_no=page_no,
        sheet_name=sheet_name,
        selected_candidate_id=(
            selected_candidate_id
            if selected_candidate_id is not None
            else (selected.id if selected is not None else None)
        ),
        supporting_candidate_ids=[str(item) for item in supporting_candidate_ids or ()],
        source_span_ids=[str(item) for item in source_span_ids or ()],
        decided_by=decided_by,
    )
    if active is not None:
        # 两段式：先给新行定 id、标记旧行 superseded 并 flush（active 部分唯一索引
        # 不能 DEFERRABLE），再插新的 active 行；FK 是 DEFERRED，flush 时新行还不存在。
        new_fact.id = uuid.uuid4()
        active.superseded_by_fact_id = new_fact.id
        active.superseded_at = _utcnow()
        db.flush()
        db.add(new_fact)
        db.flush()
        return 1
    db.add(new_fact)
    db.flush()
    return 0


def upsert_conflicting_canonical_fact(
    db: Session,
    document: Document,
    *,
    field_key: str,
    raw_text: str,
    page_no: int | None = None,
    sheet_name: str | None = None,
    currency: str | None = None,
    supporting_candidate_ids: Sequence[str] = (),
    source_span_ids: Sequence[str] = (),
    run: OcrRun | None = None,
    decided_by: str = "system",
) -> int:
    """把"同一字段多页异值"落成文档级槽位的 ``conflicting`` 裁决（**E5 共用槽位**）。

    复用 :func:`_supersede_slot` 的**同一条取代链**（两段式 flush + ``slot_key`` 上
    active 部分唯一）：E4.3 负责**发现**（确定性可重放），E5.4 负责**裁决**（选中 / 写
    ``present`` / 取代这一行）。返回被取代的 active 行数（0/1）。
    """

    return _supersede_slot(
        db,
        document,
        field_key,
        status="conflicting",
        run=run,
        decided_by=decided_by,
        conflicting={
            "raw_text": raw_text,
            "page_no": page_no,
            "sheet_name": sheet_name,
            "currency": currency,
            "supporting_candidate_ids": list(supporting_candidate_ids),
            "source_span_ids": list(source_span_ids),
        },
    )


def upsert_canonical_fact(
    db: Session,
    document: Document,
    *,
    field_key: str,
    status: str,
    run: OcrRun | None = None,
    decided_by: str = "system",
    plan_id: uuid.UUID | None = None,
    need_id: uuid.UUID | None = None,
    normalized_fields: Mapping[str, Any] | None = None,
    raw_text: str | None = None,
    page_no: int | None = None,
    sheet_name: str | None = None,
    currency: str | None = None,
    unit: str | None = None,
    fact_type: str | None = None,
    confidence: float | None = None,
    normalization: Mapping[str, Any] | None = None,
    source_span_ids: Sequence[str] = (),
    supporting_candidate_ids: Sequence[str] = (),
    selected_candidate_id: uuid.UUID | None = None,
) -> int:
    """**Task E5.4 的唯一公共 canonical 写入口**（E4.3 的人工修正路径原样保留）。

    - ``status == "conflicting"`` ⇒ 委托既有 :func:`upsert_conflicting_canonical_fact`
      （E4.3 门⑤ 的同一条取代链与同一槽位语义）；
    - 其余状态 ⇒ 委托 :func:`_supersede_slot`（两段式 flush + ``slot_key`` 上 active 部分唯一）；
    - 首版只写 ``@document`` 作用域（页级槽位登记给后续 Task）。

    返回被取代的 active 行数（0/1）。本函数只做**参数分派**，不复制取代逻辑。
    """

    if status == "conflicting":
        return upsert_conflicting_canonical_fact(
            db,
            document,
            field_key=field_key,
            raw_text=raw_text,
            page_no=page_no,
            sheet_name=sheet_name,
            currency=currency,
            supporting_candidate_ids=supporting_candidate_ids,
            source_span_ids=source_span_ids,
            run=run,
            decided_by=decided_by,
        )
    return _supersede_slot(
        db,
        document,
        field_key,
        status=status,
        run=run,
        decided_by=decided_by,
        normalized_fields=normalized_fields,
        need_id=need_id,
        plan_id=plan_id,
        fact_type=fact_type,
        raw_text=raw_text,
        page_no=page_no,
        sheet_name=sheet_name,
        currency=currency,
        unit=unit,
        confidence=confidence,
        normalization=normalization,
        source_span_ids=source_span_ids,
        supporting_candidate_ids=supporting_candidate_ids,
        selected_candidate_id=selected_candidate_id,
    )


__all__ = [
    "DOCUMENTS_STATUS_COLUMN",
    "EVIDENCE_DIRNAME",
    "LOW_CONFIDENCE_FLAG",
    "MODE_KEY",
    "MODE_LIVE",
    "MODE_OFF",
    "MODE_SHADOW",
    "PAGE_ERROR_INTERRUPTED",
    "PAGE_ERROR_NO_RESULT",
    "IngestContext",
    "PageMaterial",
    "apply_document_ocr_status",
    "begin_ingest",
    "build_prompt_identity",
    "claim_page_for_ingest",
    "claim_run",
    "compute_document_ocr_status",
    "correction_idempotency_key",
    "ensure_pages",
    "ensure_revision",
    "evidence_page_relpath",
    "evidence_upload_root",
    "finish_ingest",
    "finish_run",
    "ingest_after_legacy",
    "ingest_page_material",
    "mark_page",
    "material_from_dict",
    "page_count_of",
    "pages_of_revision",
    "persist_candidates",
    "persist_page_image",
    "persist_spans",
    "prompt_keys_for",
    "reconcile_evidence_state",
    "relative_upload_ref",
    "record_human_correction",
    "resolve_evidence_mode",
    "resolve_evidence_image_ref",
    "resumable_page_numbers",
    "sha256_file",
    "submittable_pages",
    "task_run_key",
    "upsert_canonical_fact",
    "upsert_conflicting_canonical_fact",
]
