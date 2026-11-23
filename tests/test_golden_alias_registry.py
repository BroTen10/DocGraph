# -*- coding: utf-8 -*-
"""Task E8.2 增量 I1 的**黄金集覆盖**：别名迁到注册表之后，黄金集口径不变。

**形态（Lead 裁决 §1.5）**：用黄金集的**数据**、不用黄金集的 live 语义——

- 输入取自 ``golden_schema.load_manifest()``：manifest 里全部 ``role == rule_document``
  的**已提交**素材（``tests/golden/rules/*.md``），本文件不新增 manifest case、
  不改 ``tests/golden/**``；
- 期望是**机械判据**：黄金集文本真正提到的别名/规范名/字段别名，在"注册表为一等公民"
  的世界里必须解析出**与遗留常量表逐字相同**的结果，且 ``registry_parity_report`` 三集合全空；
- 覆盖本身要有牙：反向探针把种子里的一条**黄金集别名**删掉 ⇒ 黄金集覆盖必红。

运行（需 Postgres，``TEST_DATABASE_URL`` 指向 ``*_test`` 库）：
    backend/.venv/bin/python -m pytest tests/test_golden_alias_registry.py -q
"""

from __future__ import annotations

import copy
import sys
import uuid
from pathlib import Path
from typing import Any, Mapping

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
_GOLDEN_DIR = _TEST_DIR / "golden"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR), str(_GOLDEN_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须在任何 ``app.*`` 导入之前（详见 tests/db_safety.py）。
from db_safety import bind_test_database  # noqa: E402

bind_test_database()

import golden_schema as gs  # noqa: E402  （离线：不 import app / 网络）

from app import constants as C  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.services import doc_normalizer  # noqa: E402
from app.services import ontology_resolver as onto  # noqa: E402
from app.services.settings_service import seed_tenant_defaults  # noqa: E402
from refactor_metrics_world import World, world  # noqa: E402,F401  （模块级 schema 夹具）


# ============================================================================
# 黄金集输入（唯一来源：manifest）
# ============================================================================


def _golden_rule_texts() -> dict[str, str]:
    """manifest 里所有已提交的**纯文本**规则文档素材：``{artifact_path: 文本}``。

    manifest 里同一批规则还有 xlsx 形态（二进制）：只取 ``media_type`` 为 ``text/*``
    的素材——黄金集覆盖读的是"规则文本里真的提到了哪些别名"，不做二进制解析。
    """

    manifest = gs.load_manifest()
    texts: dict[str, str] = {}
    for case in manifest["cases"]:
        for source in case.get("sources") or []:
            if str(source.get("role") or "") != "rule_document":
                continue
            if not str(source.get("media_type") or "").startswith("text/"):
                continue
            artifact = str(source.get("artifact_path") or "")
            if not artifact or not source.get("committed"):
                continue
            texts[artifact] = (_REPO_ROOT / artifact).read_text(encoding="utf-8")
    return texts


def _golden_vocabulary(texts: Mapping[str, str]) -> dict[str, Any]:
    """黄金集文本**真正提到**的别名 / 规范名 / 字段别名（逐字子串匹配，不做语义猜测）。"""

    joined = "\n".join(texts.values())
    doc_aliases: dict[str, str] = {}
    for canonical, aliases in C.DOC_TYPE_ALIASES.items():
        for alias in aliases:
            if str(alias) in joined:
                doc_aliases[str(alias)] = str(canonical)
    field_aliases: dict[tuple[str, str], str] = {}
    for canonical, mapping in C.FIELD_ALIASES.items():
        for alias, value in dict(mapping).items():
            target = value.get("field") if isinstance(value, Mapping) else value
            if str(alias) in joined:
                field_aliases[(str(canonical), str(alias))] = str(target)
    canonicals = {name for name in C.ALL_DOC_TYPES if str(name) in joined}
    return {
        "doc_aliases": doc_aliases,
        "field_aliases": field_aliases,
        "canonicals": canonicals,
    }


def _seed_unresolved(seed: Mapping[str, Any], vocabulary: Mapping[str, Any]) -> list[str]:
    """种子数据对黄金集**别名词表**的覆盖缺口（空 = 黄金集提到的别名全被种子登记）。

    规范名不在本函数的范围：规范名由注册行（``document_types.name``）承载，
    不是种子条目的键——所以这里只对账"别名 → 规范名"。
    """

    doc_table = {
        str(canonical): {str(alias) for alias in aliases}
        for canonical, aliases in dict(seed.get("doc_type_aliases") or {}).items()
    }
    field_table = {
        str(canonical): {
            str(alias): str(
                value.get("field") if isinstance(value, Mapping) else value
            )
            for alias, value in dict(mapping or {}).items()
        }
        for canonical, mapping in dict(seed.get("field_aliases") or {}).items()
    }
    gaps: list[str] = []
    for alias, canonical in vocabulary["doc_aliases"].items():
        if alias not in doc_table.get(canonical, set()):
            gaps.append(f"{canonical}|{alias}")
    for (canonical, alias), target in vocabulary["field_aliases"].items():
        if field_table.get(canonical, {}).get(alias) != target:
            gaps.append(f"{canonical}|{alias}")
    return gaps


# ============================================================================
# 1）黄金集覆盖本身有牙
# ============================================================================


def test_golden_rule_documents_exercise_the_alias_tables() -> None:
    texts = _golden_rule_texts()
    assert len(texts) >= 2, sorted(texts)
    vocabulary = _golden_vocabulary(texts)
    # 黄金集规则文档**真的**提到了待迁移词表（否则这份覆盖是空转）
    assert vocabulary["doc_aliases"], sorted(texts)
    assert vocabulary["field_aliases"], sorted(texts)
    assert vocabulary["canonicals"], sorted(texts)
    assert set(vocabulary["doc_aliases"].values()) <= set(C.ALL_DOC_TYPES)


def test_golden_coverage_probe_has_teeth() -> None:
    """反向探针：删掉种子里的一条**黄金集别名** ⇒ 覆盖缺口必现。"""

    vocabulary = _golden_vocabulary(_golden_rule_texts())
    seed = onto.legacy_alias_seed()
    assert _seed_unresolved(seed, vocabulary) == []
    tainted = copy.deepcopy(seed)
    alias, canonical = sorted(vocabulary["doc_aliases"].items())[0]
    tainted["doc_type_aliases"][canonical] = [
        item for item in tainted["doc_type_aliases"][canonical] if item != alias
    ]
    assert _seed_unresolved(tainted, vocabulary) == [f"{canonical}|{alias}"]


# ============================================================================
# 2）黄金集口径在"注册表优先"的世界里逐字不变
# ============================================================================


def _make_tenant(name: str) -> uuid.UUID:
    from app.models import Tenant

    with SessionLocal() as seed:
        tenant = Tenant(name=name, status="active")
        seed.add(tenant)
        seed.commit()
        return tenant.id


def test_golden_vocabulary_is_served_by_the_registry(world: World) -> None:
    texts = _golden_rule_texts()
    vocabulary = _golden_vocabulary(texts)
    tenant_id = _make_tenant("e82-golden-registry")
    with SessionLocal() as db:
        seed_tenant_defaults(db, tenant_id)
        db.commit()
        assert onto.backfill_legacy_alias_registry(db, tenant_id=tenant_id)["added"] == {}
        index = doc_normalizer.build_doc_type_alias_index(db, tenant_id)
        for alias, canonical in vocabulary["doc_aliases"].items():
            assert index[alias] == canonical, alias
        for canonical in vocabulary["canonicals"]:
            assert doc_normalizer.normalize_doc_type(
                db, canonical, tenant_id=tenant_id
            ) == canonical
        for (canonical, alias), target in vocabulary["field_aliases"].items():
            assert doc_normalizer.resolve_field_aliases(
                db, canonical, tenant_id=tenant_id
            ).get(alias) == target, (canonical, alias)
        report = onto.registry_parity_report(db, tenant_id=tenant_id)
        assert report.is_empty(), report.as_payload()
        assert report.fallback_sources == ()
        # 黄金集提到的规范名都必须是种子域内的一等公民（别名/字段别名表里有它）
        assert set(vocabulary["canonicals"]) <= set(C.ALL_DOC_TYPES)


def test_golden_vocabulary_survives_a_missing_registry_row(world: World) -> None:
    """注册表缺行时**如实报红**（黄金集口径不靠"放水"保持绿）。"""

    vocabulary = _golden_vocabulary(_golden_rule_texts())
    tenant_id = _make_tenant("e82-golden-missing")
    with SessionLocal() as db:
        # 不落任何注册行：黄金集提到的别名一条都解析不出来，对账必须红
        report = onto.registry_parity_report(db, tenant_id=tenant_id)
        assert not report.is_empty()
        for alias in vocabulary["doc_aliases"]:
            assert any(item.endswith(f"|{alias}") for item in report.missing), (
                alias,
                report.missing,
            )
