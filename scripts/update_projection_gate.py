#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""``tests/golden/manifest.yaml`` 的 ``projection_gate`` 块**产出工具**（Task E3.4 / C4）。

**为什么是脚本产出而不是人写**（Q3b / 红线 1）：豁免清单
（``legacy_expressible_false[]``：今天 15 条"旧引擎不可表达"的原子规则）是**实测事实**，
不是人填的表。人手写会立刻腐化：改一条规则 / 改一次编译器，清单就与事实不符，而门禁
会拿它去**少扣分母**。因此：**工具按实测数据产出，人只提交 diff**
（与 ``tests/golden/generate_samples.py --update-manifest`` 同先例）。

## 用法

```bash
# ① 默认：用黄金集 manifest 的原子规则走**纯函数编译器**实测（零 DB / 零网络），打印 YAML
backend/.venv/bin/python scripts/update_projection_gate.py

# ② 离线 census（CI 可用）：读 ``plan_census_for_version`` 的 JSON 响应
backend/.venv/bin/python scripts/update_projection_gate.py --census-file /tmp/census.json

# ③ 显式连库（**必须先导出 TEST_DATABASE_URL**，否则退出码 2，绝不连开发库）
export TEST_DATABASE_URL="postgresql+psycopg2://postgres:<PW>@localhost:5432/doc_review_test"
backend/.venv/bin/python scripts/update_projection_gate.py --db \
    --tenant-id <uuid> --rule-set-id <uuid>

# ④ 写回 manifest（原地替换 ``projection_gate`` 块，最小 diff；``cases:`` 之前）
backend/.venv/bin/python scripts/update_projection_gate.py --write

# ⑤ 漂移检查（CI）：实测 vs manifest 不一致 ⇒ 退出码 1，并打印逐行差异
backend/.venv/bin/python scripts/update_projection_gate.py --check
```

退出码：``0`` 一致 / 成功；``1`` 漂移或参数错误；``2`` 数据库不安全（``db_safety`` 口径）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (str(_REPO_ROOT / "tests"), str(_REPO_ROOT / "backend")):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# ⚠️ 安全闸门：必须在**任何 app.\* 导入之前**（独立脚本入口缺 *_test DSN 时退出码 2）。
from db_safety import (  # noqa: E402
    EXIT_CODE_UNSAFE_DATABASE,
    bind_test_database,
    database_name_of,
)

_BOUND_DSN = bind_test_database()

import yaml  # noqa: E402

from app.services import graph_projection_compare as gpc  # noqa: E402

EXIT_DRIFT = 1
MANIFEST_PATH = _REPO_ROOT / "tests" / "golden" / "manifest.yaml"
_BLOCK_KEY = "projection_gate"


def _load_manifest(path: Path) -> dict[str, Any]:
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise SystemExit(f"[ERROR] manifest 不是映射: {path}")
    return payload


def _census_offline(manifest: dict[str, Any]) -> dict[str, Any]:
    """默认路径：黄金集原子规则 → 纯函数编译器实测（零 DB / 零网络）。"""

    census = gpc.golden_census(manifest)
    if census is None:
        raise SystemExit("[ERROR] 黄金集 manifest 缺少 kind: rule 的 atomic_rules")
    return census


def _census_file(path: Path) -> dict[str, Any]:
    """离线 census 文件：``plan_census_for_version`` 的 JSON 响应。"""

    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise SystemExit(f"[ERROR] census 文件不是 JSON 对象: {path}")
    # 端点响应形状 → 对比服务内部形状（只做搬运，不重算）
    plans = payload.get("plans")
    if not isinstance(plans, list):
        plans = []
        for row in (payload.get("census") or {}).get("plans") or []:
            if isinstance(row, dict):
                plans.append(
                    {
                        "rule_key": row.get("rule_key"),
                        "atomic_id": None,
                        "status": row.get("status"),
                        "planner": row.get("planner"),
                        "legacy_expressible": row.get("legacy_expressible"),
                        "reason": row.get("reason"),
                    }
                )
    return {
        "source": "census_file",
        "plan_total": int(payload.get("plan_total") or len(plans)),
        "plans": plans,
        "legacy_incompatible": list(payload.get("legacy_incompatible") or []),
        "legacy_incompatible_total": len(payload.get("legacy_incompatible") or []),
        "status_counts": dict((payload.get("census") or {}).get("status_counts") or {}),
        "planner_counts": dict((payload.get("census") or {}).get("planner_counts") or {}),
        "primitive_counts": dict((payload.get("census") or {}).get("primitive_counts") or {}),
        "plan_set_hash": payload.get("plan_set_hash_recomputed"),
        "plan_set_hash_stored": payload.get("plan_set_hash_stored"),
        "plan_set_hash_matches": payload.get("plan_set_hash_matches"),
    }


def _census_db(tenant_id: str, rule_set_id: str) -> dict[str, Any]:
    """显式连库（``--db``）：**先过 db_safety**，库名不以 ``_test`` 结尾一律拒绝。"""

    name = database_name_of(_BOUND_DSN or os.environ.get("DATABASE_URL"))
    if not name.endswith("_test"):
        print(
            f"[db-safety] 拒绝连库：DATABASE_URL 指向 {name!r}（不以 _test 结尾）。"
            "请先 export TEST_DATABASE_URL=.../doc_review_test",
            file=sys.stderr,
        )
        raise SystemExit(EXIT_CODE_UNSAFE_DATABASE)
    import uuid

    from sqlalchemy import select

    from app.database import SessionLocal
    from app.models import RuleSetVersion
    from app.services import versioned_graph_service as vgs

    tenant = uuid.UUID(str(tenant_id))
    rule_set = uuid.UUID(str(rule_set_id))
    with SessionLocal() as db:
        version = vgs.active_published_version(db, tenant_id=tenant, rule_set_id=rule_set)
        if version is None:
            row = db.execute(
                select(RuleSetVersion)
                .where(
                    RuleSetVersion.tenant_id == tenant,
                    RuleSetVersion.rule_set_id == rule_set,
                )
                .order_by(RuleSetVersion.version_no.desc())
                .limit(1)
            ).scalars().first()
            if row is None:
                raise SystemExit("[ERROR] 该规则集没有任何版本，无法产出 census")
            version = row
        return gpc.census_for_version(db, tenant_id=tenant, version_id=version.id)


def _splice_block(text: str, block_yaml: str) -> str:
    """把 ``projection_gate`` 块**原地**替换/插入到 ``cases:`` 之前（保留注释与排版）。"""

    lines = text.split("\n")
    body = block_yaml.rstrip("\n").split("\n")
    start = None
    end = None
    for index, line in enumerate(lines):
        if line.startswith(f"{_BLOCK_KEY}:"):
            start = index
            for cursor in range(index + 1, len(lines)):
                candidate = lines[cursor]
                if candidate and not candidate[0].isspace():
                    end = cursor
                    break
            else:
                end = len(lines)
            break
    if start is not None:
        # 保留块与下一个顶层键之间的空行（否则每次 --write 都会吃掉一个空行 → 假 diff）
        tail = lines[end:]
        if not (tail and tail[0] == ""):
            tail = [""] + tail
        return "\n".join(lines[:start] + body + tail)
    # 首次插入：放在 `cases:` 之前（Q3b：块必须在 cases 之前）
    for index, line in enumerate(lines):
        if line.startswith("cases:"):
            return "\n".join(lines[:index] + body + [""] + lines[index:])
    raise SystemExit("[ERROR] manifest 里找不到 cases: 锚点，拒绝写入")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="产出/校验 projection_gate 块（E3.4）")
    parser.add_argument("--manifest", default=str(MANIFEST_PATH), help="manifest 路径")
    parser.add_argument("--census-file", default=None, help="离线 census JSON（端点响应）")
    parser.add_argument("--db", action="store_true", help="显式连库取 census（需 TEST_DATABASE_URL）")
    parser.add_argument("--tenant-id", default=None)
    parser.add_argument("--rule-set-id", default=None)
    parser.add_argument("--min-cases", type=int, default=8, help="Tier A 最少对比场景数")
    parser.add_argument(
        "--scenario-source",
        default=gpc.DEFAULT_SCENARIO_SOURCE,
        help="Tier A 场景数据源（<路径>:<变量名>）",
    )
    parser.add_argument("--write", action="store_true", help="原地写回 manifest（最小 diff）")
    parser.add_argument("--check", action="store_true", help="漂移检查（0 一致 / 1 漂移）")
    args = parser.parse_args(argv)

    path = Path(args.manifest)
    manifest = _load_manifest(path)
    if args.db:
        if not args.tenant_id or not args.rule_set_id:
            print("[ERROR] --db 需要 --tenant-id 与 --rule-set-id", file=sys.stderr)
            return EXIT_DRIFT
        census = _census_db(args.tenant_id, args.rule_set_id)
    elif args.census_file:
        census = _census_file(Path(args.census_file))
    else:
        census = _census_offline(manifest)

    block = gpc.build_gate_block(
        manifest,
        census,
        min_cases=args.min_cases,
        scenario_source=args.scenario_source,
    )
    block_yaml = gpc.render_gate_block_yaml(block)
    current = manifest.get(_BLOCK_KEY)
    drift = not isinstance(current, dict) or current != block

    if args.check:
        if not drift:
            print("[projection-gate] 一致（0）")
            return 0
        print("[projection-gate] 漂移（1）：实测 vs manifest 不一致", file=sys.stderr)
        print("--- 实测（measured）---", file=sys.stderr)
        print(block_yaml, file=sys.stderr)
        print("--- manifest 现值（current）---", file=sys.stderr)
        print(
            yaml.safe_dump(
                {_BLOCK_KEY: current} if current is not None else {_BLOCK_KEY: None},
                allow_unicode=True,
                sort_keys=False,
                width=120,
            ),
            file=sys.stderr,
        )
        return EXIT_DRIFT

    if args.write:
        text = path.read_text(encoding="utf-8")
        updated = _splice_block(text, block_yaml)
        if updated == text:
            print("[projection-gate] 无变化，未写入")
        else:
            path.write_text(updated, encoding="utf-8")
            print(f"[projection-gate] 已写回 {path}（豁免 {len(block['legacy_expressible_false'])} 条）")
        return 0

    print(block_yaml, end="")
    print(
        f"# 豁免 {len(block['legacy_expressible_false'])} 条 / 分母 "
        f"{block['denominator']['total']} 条 / census 来源 {block['census_source']}"
        + ("（manifest 当前值与此不同 ⇒ 需要 --write）" if drift else "（与 manifest 一致）"),
        file=sys.stderr,
    )
    # 纯产出模式恒为 0（便于 `... > block.yaml` 串联）；漂移检查请用 --check。
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
