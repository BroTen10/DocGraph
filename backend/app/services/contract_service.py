"""合同与文档管理服务。"""

from __future__ import annotations

import logging
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import settings
from ..constants import REQUIRED_DOC_TYPES
from ..models import Contract, Document, DocumentType, RuleSet
from ..tenant_scope import tenant_get
from ..schemas.contract import (
    ContractBrief,
    ContractDetail,
    ContractUploadResponse,
    DocumentBrief,
)
from .contract_normalizer import (
    extract_contract_numbers,
    merge_aliases,
    normalize_contract_no,
)
from .file_classifier import classify_file, get_file_type
from . import legacy_branch_probe as probe
from .doc_normalizer import normalize_doc_type, normalize_document_fields
from . import evidence_ingest_service as evidence
from . import evidence_projection as projection
from .refactor_metrics import capture_task_context

logger = logging.getLogger(__name__)


def _safe_filename(filename: str) -> str:
    """清洗文件名，保留中文但移除路径分隔符。"""
    # 移除路径分隔符与危险字符
    bad = ['/', '\\', ':', '*', '?', '"', '<', '>', '|']
    out = "".join("_" if c in bad else c for c in filename)
    return out.strip() or f"file_{uuid.uuid4().hex[:8]}"


def _load_doc_type_registry(
    db: Session,
    tenant_id: uuid.UUID,
) -> dict[str, bool]:
    """从 DocumentType 动态清单构建 name → is_required 注册表（active + pending_review）。
    批次 10 Phase B：新发现的类型无需改代码即可参与文件分类。"""
    rows = db.execute(
        select(DocumentType.name, DocumentType.is_required).where(
            DocumentType.tenant_id == tenant_id,
            DocumentType.status.in_(("active", "pending_review"))
        )
    ).all()
    return {name: bool(is_required) for name, is_required in rows}


def _contract_upload_dir(
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    contract_id: uuid.UUID,
) -> Path:
    """合同文件存储目录：uploads/{tenant}/{ruleset}/{contract}/。"""
    root = settings.ensure_upload_root()
    d = root / str(tenant_id) / str(rule_set_id) / str(contract_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


async def upload_contract_folder(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    files: list[UploadFile],
) -> ContractUploadResponse:
    """上传合同文件夹：保存所有文件、分类、识别合同号、归一化、写库。

    一个合同文件夹 = 一个合同 = 一条 Contract 记录 + N 条 Document 记录。
    所有文件归属到指定 rule_set_id 命名空间下。
    """
    probe.begin(tenant_id, scope_id=str(rule_set_id), refs={"rule_set_id": rule_set_id})
    if not files:
        raise ValueError("未接收到任何文件")
    if tenant_get(db, RuleSet, rule_set_id, tenant_id) is None:
        raise ValueError("规则集不存在")

    # 动态文档类型注册表（批次 10 Phase B）
    registry = _load_doc_type_registry(db, tenant_id)

    # 1. 第一遍：保存文件 + 收集文件名用于合同号识别
    saved: list[tuple[str, Path, str, bool]] = []  # (orig_name, path, doc_type, is_required)
    contract_candidates: list[str] = []
    for f in files:
        orig_name = f.filename or f"file_{uuid.uuid4().hex[:8]}"
        safe_name = _safe_filename(orig_name)
        # 先存到临时目录，确定合同号后再移动
        tmp_dir = settings.ensure_upload_root() / "_tmp" / str(tenant_id)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / f"{uuid.uuid4().hex}_{safe_name}"
        content = await f.read()
        tmp_path.write_bytes(content)
        doc_type, is_required = classify_file(orig_name, registry=registry)
        # 批次 11：写时归一——分类结果映射到规范类型名（别名不再落库为并列类型）
        doc_type = normalize_doc_type(db, doc_type, tenant_id=tenant_id) or doc_type
        # 从文件名提取合同号
        contract_candidates.extend(extract_contract_numbers(orig_name))
        saved.append((orig_name, tmp_path, doc_type, is_required))

    # 2. 归一化合同号
    canonical, alias_list = normalize_contract_no(contract_candidates)
    if not canonical:
        # 文件名中无合同号，生成一个临时合同号
        canonical = f"UNKNOWN-{uuid.uuid4().hex[:8]}"
        alias_list = []

    # 3. 创建 Contract 记录（带 rule_set_id）
    contract = Contract(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        contract_no=canonical,
        alias_list=alias_list,
        status="uploaded",
    )
    db.add(contract)
    db.flush()  # 拿到 contract.id

    # 4. 把文件移动到合同目录，创建 Document 记录
    target_dir = _contract_upload_dir(tenant_id, rule_set_id, contract.id)
    classified_list: list[dict] = []
    for orig_name, tmp_path, doc_type, is_required in saved:
        safe_name = _safe_filename(orig_name)
        final_path = target_dir / safe_name
        # 重名追加序号
        if final_path.exists():
            stem = final_path.stem
            suffix = final_path.suffix
            final_path = target_dir / f"{stem}_{uuid.uuid4().hex[:4]}{suffix}"
        shutil.move(str(tmp_path), str(final_path))

        doc = Document(
            tenant_id=tenant_id,
            contract_id=contract.id,
            file_name=orig_name,
            file_path=str(final_path),
            file_type=get_file_type(orig_name),
            doc_type=doc_type,
            is_required=is_required,
            ocr_status="pending",
        )
        db.add(doc)
        classified_list.append(
            {
                "file_name": orig_name,
                "doc_type": doc_type,
                "is_required": is_required,
                "file_type": doc.file_type,
            }
        )

    # E8.1：上传路径的 legacy 分支命中（关键词分类 / constants 别名）随业务事务一起提交。
    probe.flush(
        db,
        stage="import",
        scope_id=str(rule_set_id),
        refs={"contract_id": contract.id, "rule_set_id": rule_set_id},
    )
    db.commit()
    db.refresh(contract)

    return ContractUploadResponse(
        contract_id=contract.id,
        contract_no=contract.contract_no,
        alias_list=contract.alias_list,
        file_count=len(saved),
        classified=classified_list,
        message=f"成功上传 {len(saved)} 个文件，合同号 {contract.contract_no}",
    )


def list_contracts(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: Optional[uuid.UUID] = None,
) -> list[ContractBrief]:
    """合同列表（含文件数），可按规则集过滤。"""
    stmt = (
        select(
            Contract,
            func.count(Document.id).label("file_count"),
        )
        .outerjoin(
            Document,
            (Document.contract_id == Contract.id)
            & (Document.tenant_id == Contract.tenant_id),
        )
        .where(Contract.tenant_id == tenant_id)
        .group_by(Contract.id)
        .order_by(Contract.upload_time.desc())
    )
    if rule_set_id is not None:
        stmt = stmt.where(Contract.rule_set_id == rule_set_id)
    rows = db.execute(stmt).all()
    out: list[ContractBrief] = []
    for contract, file_count in rows:
        b = ContractBrief.model_validate(contract)
        b.file_count = file_count or 0
        out.append(b)
    return out


def get_contract_detail(
    db: Session,
    tenant_id: uuid.UUID,
    contract_id: uuid.UUID,
) -> Optional[ContractDetail]:
    """合同详情（含文件清单）。"""
    contract = tenant_get(db, Contract, contract_id, tenant_id)
    if contract is None:
        return None
    docs = [
        DocumentBrief.model_validate(d) for d in sorted(contract.documents, key=lambda x: x.file_name)
    ]
    detail = ContractDetail.model_validate(contract)
    detail.documents = docs
    detail.file_count = len(docs)
    return detail


def delete_contract(
    db: Session,
    tenant_id: uuid.UUID,
    contract_id: uuid.UUID,
) -> bool:
    """删除合同及其文件。"""
    contract = tenant_get(db, Contract, contract_id, tenant_id)
    if contract is None:
        return False
    file_dirs = {
        Path(document.file_path).parent
        for document in contract.documents
        if document.file_path
    }
    db.delete(contract)
    db.commit()
    upload_root = settings.ensure_upload_root().resolve()
    for target_dir in file_dirs:
        try:
            resolved = target_dir.resolve()
            if resolved.is_relative_to(upload_root) and resolved.exists():
                shutil.rmtree(resolved, ignore_errors=True)
        except OSError:
            logger.warning("清理合同文件目录失败: %s", target_dir, exc_info=True)
    return True


def update_doc_type(
    db: Session,
    tenant_id: uuid.UUID,
    doc_id: uuid.UUID,
    doc_type: str,
) -> Optional[Document]:
    """修正单个文件的业务类型。"""
    doc = tenant_get(db, Document, doc_id, tenant_id)
    if doc is None:
        return None
    # 批次 11：写时归一——前端/接口传入的别名统一落库为规范名
    doc.doc_type = (
        normalize_doc_type(db, doc_type, tenant_id=tenant_id) or doc_type
    )
    doc.is_required = doc_type in REQUIRED_DOC_TYPES
    db.commit()
    db.refresh(doc)
    return doc


def _legacy_write_doc_fields(
    db: Session,
    doc: Document,
    tenant_id: uuid.UUID,
    fields: dict,
    *,
    has_stamp: Optional[bool],
    update_has_stamp: bool,
) -> None:
    """旧的人工修正写点（off 档与降级路径用；语句与重构前逐字一致）。"""

    doc.extracted_fields = normalize_document_fields(
        db, doc.doc_type, fields, tenant_id=tenant_id
    )
    if update_has_stamp:
        doc.has_stamp = has_stamp
    doc.extracted_at = datetime.now()


def _user_editable_keys(fields: dict) -> set[str]:
    """前端会展示/回传的字段键（内部键 ``__...__`` 不参与"删除键"判定）。"""

    return {
        str(key)
        for key in (fields or {})
        if key and not str(key).startswith("__")
    }


def update_doc_ocr_fields(
    db: Session,
    tenant_id: uuid.UUID,
    doc_id: uuid.UUID,
    extracted_fields: dict,
    has_stamp: Optional[bool] = None,
    update_has_stamp: bool = False,
    *,
    created_by: Optional[str] = None,
) -> Optional[Document]:
    """人工修正 OCR 结构化字段（OCR 对照界面保存入口）。

    复用与 OCR 写入一致的字段归一（别名映射 + 数值/日期规范化），
    保证审查读取的 extracted_fields 与自动提取路径口径一致。

    Task E4.2（红线 2）：``evidence.v2_mode`` 非 off 时，修正**不再整字典覆盖**，而是
    发 ``human_correction`` run + 新候选；被删掉的键落 ``absent`` 裁决；旧候选与旧裁决
    全部留痕，最后由兼容投影统一回写旧列。影子档只写候选，旧字段不动。
    原文件不可读（拿不到内容身份）时**降级保留旧写入**并记 ``correction_legacy_fallback``。

    Task E6.1（加性，仅审计归因）：``created_by`` 透传给 ``record_human_correction``，
    让"从收件箱发起的修正"在证据修订上可归因（``document_revisions.created_by``）；
    缺省 ``None`` ⇒ 与既有行为逐字节相同。
    """

    doc = tenant_get(db, Document, doc_id, tenant_id)
    if doc is None:
        return None

    fields = dict(extracted_fields or {})
    # 保留模型推断类型（前端字段编辑表不展示该内部键）
    if "__inferred_doc_type__" not in fields:
        prev = (doc.extracted_fields or {}).get("__inferred_doc_type__")
        if prev:
            fields["__inferred_doc_type__"] = prev

    flags_snapshot, _version = capture_task_context(db, tenant_id, "ocr")
    mode = evidence.resolve_evidence_mode(flags_snapshot)
    if mode == evidence.MODE_OFF:
        _legacy_write_doc_fields(
            db, doc, tenant_id, fields,
            has_stamp=has_stamp, update_has_stamp=update_has_stamp,
        )
        db.commit()
        db.refresh(doc)
        return doc

    normalized = normalize_document_fields(db, doc.doc_type, fields, tenant_id=tenant_id)
    previous_keys = _user_editable_keys(doc.extracted_fields or {})
    new_keys = _user_editable_keys(normalized or {})
    removed_keys = sorted(previous_keys - new_keys)
    try:
        evidence.record_human_correction(
            db,
            doc,
            fields=fields,
            normalized_fields=normalized or {},
            removed_keys=removed_keys,
            has_stamp=has_stamp,
            update_has_stamp=update_has_stamp,
            flags_snapshot=flags_snapshot,
            mode=mode,
            created_by=created_by,
        )
        doc.extracted_at = datetime.now()
        db.commit()
        db.refresh(doc)
        return doc
    except (OSError, ValueError) as exc:
        # 原文件不可读 / 内容身份取不到：**降级保留旧写入**（绝不静默丢修正），并留痕。
        db.rollback()
        doc = tenant_get(db, Document, doc_id, tenant_id)
        if doc is None:
            return None
        _legacy_write_doc_fields(
            db, doc, tenant_id, fields,
            has_stamp=has_stamp, update_has_stamp=update_has_stamp,
        )
        projection.mark_correction_fallback(db, doc, reason=str(exc), mode=mode)
        db.commit()
        db.refresh(doc)
        return doc


def update_contract_aliases(
    db: Session,
    tenant_id: uuid.UUID,
    contract_id: uuid.UUID,
    contract_no: str,
    alias_list: list[str],
) -> Optional[Contract]:
    """修正合同号归一化结果。"""
    contract = tenant_get(db, Contract, contract_id, tenant_id)
    if contract is None:
        return None
    # 合并别名（保留原有 + 用户传入）
    merged = merge_aliases(contract.alias_list or [], alias_list or [])
    # 确保新主号在别名中
    if contract_no not in merged:
        merged.insert(0, contract_no)
    contract.contract_no = contract_no
    contract.alias_list = merged
    db.commit()
    db.refresh(contract)
    return contract


def get_document(
    db: Session,
    tenant_id: uuid.UUID,
    doc_id: uuid.UUID,
) -> Optional[Document]:
    """读取当前租户的单个文档；供下载和 OCR 详情路由复用。"""
    return tenant_get(db, Document, doc_id, tenant_id)
