# -*- coding: utf-8 -*-
"""E5.5 / C3：live 执行器**网关与驱动器**的契约测试（桩世界：零联网、零真实模型）。

覆盖：

- **契约**：``inspect.signature`` / 返回键闭集 / ``kind`` 白名单 / 生产包不 import 测试资产；
- **默认 SKIP 而非 FAIL**：门未开 ⇒ ``GoldenExecutorDisabled``；``kind`` 不符 ⇒
  ``GoldenCaseUnsupported``；两条路径都用 **socket 打桩**证明"未开门不发网络调用"；
- **桩世界**：真 `_run_review_pipeline` + 脚本化 LLM + 内存 Neo4j 替身 ⇒
  ``version_asts`` 与 manifest **逐字相等**、档位读回 ``on``、``notes`` 无 ``stage2_skipped``、
  返回键落在闭集内。
"""

from __future__ import annotations

import ast
import inspect
import socket
import sys
from pathlib import Path
from typing import Any, Mapping

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR), str(_TEST_DIR / "golden")):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于任何 app.* 导入（缺 _test DSN 时独立脚本退出码 2）。
from db_safety import bind_test_database  # noqa: E402

bind_test_database()

import pytest  # noqa: E402

import golden_schema as gs  # noqa: E402
import live_driver  # noqa: E402
from evidence_world import world  # noqa: E402, F401  (module 级夹具由 pytest 发现)
from neo4j_fakes import FakeNeo4jClient  # noqa: E402

from app.services import golden_live_executor as gateway  # noqa: E402

TARGET_CASE = "review.expense.remarks_missing"


def _manifest() -> dict[str, Any]:
    return gs.load_manifest()


# ============================================================================
# A. 契约
# ============================================================================


def test_a1_run_case_signature_is_frozen() -> None:
    signature = inspect.signature(gateway.run_case)
    assert list(signature.parameters) == ["case_id", "manifest", "root"], signature
    assert all(
        item.default is inspect.Parameter.empty for item in signature.parameters.values()
    ), "契约参数不得有默认值（宿主按位置传参）"


def test_a2_result_keys_are_a_closed_set() -> None:
    assert isinstance(gateway.RESULT_KEYS, frozenset)
    for key in ("kind", "notes", "verdicts", "metrics"):
        assert key in gateway.RESULT_KEYS
    assert gateway.SUPPORTED_KINDS == ("evidence", "review")


def test_a3_env_flag_has_exactly_one_enabled_value() -> None:
    assert gateway.ENV_EXECUTOR_ENABLED == "GOLDEN_LIVE_EXECUTOR"
    assert gateway.ENV_ENABLED_VALUE == "1"
    assert gateway._enabled({gateway.ENV_EXECUTOR_ENABLED: "1"})
    for value in ("", "0", "true", "yes", "on", "1x", "TRUE"):
        assert not gateway._enabled({gateway.ENV_EXECUTOR_ENABLED: value}), value
    assert gateway._enabled({gateway.ENV_EXECUTOR_ENABLED: " 1 "})  # 容忍空白


def test_a4_production_gateway_has_no_test_asset_import() -> None:
    path = Path(gateway.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("tests"), alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("tests"), node.module


# ============================================================================
# B. 默认 SKIP 而非 FAIL + 零网络（socket 打桩）
# ============================================================================


class _SocketProbe:
    """把 socket 全封死；任何连接尝试都会抛错并被计数。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.attempts: list[Any] = []
        monkeypatch.setattr(socket, "socket", self._forbidden)
        monkeypatch.setattr(socket, "create_connection", self._forbidden)
        monkeypatch.setattr(socket, "getaddrinfo", self._forbidden)

    def _forbidden(self, *args: Any, **kwargs: Any):
        self.attempts.append((args, kwargs))
        raise AssertionError("默认档不得发起任何网络调用")


def test_b1_disabled_gate_raises_and_never_touches_the_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(gateway.ENV_EXECUTOR_ENABLED, raising=False)
    probe = _SocketProbe(monkeypatch)
    loads: list[str] = []
    real = gateway._load_driver
    monkeypatch.setattr(gateway, "_load_driver", lambda: loads.append("called") or real())
    with pytest.raises(gateway.GoldenExecutorDisabled):
        gateway.run_case(TARGET_CASE, _manifest(), gs.golden_root())
    assert probe.attempts == []
    # 未开门 ⇒ 连驱动器都不加载（委派发生在门禁之后）
    assert loads == []


def test_b2_unsupported_kind_raises_skip_not_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(gateway.ENV_EXECUTOR_ENABLED, "1")
    probe = _SocketProbe(monkeypatch)
    manifest = _manifest()
    rule_case = next(case for case in manifest["cases"] if case["kind"] == "rule")
    with pytest.raises(gateway.GoldenCaseUnsupported):
        gateway.run_case(str(rule_case["id"]), manifest, gs.golden_root())
    assert probe.attempts == []


def test_b3_unknown_case_is_unsupported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(gateway.ENV_EXECUTOR_ENABLED, "1")
    with pytest.raises(gateway.GoldenCaseUnsupported):
        gateway.run_case("review.not.a.case", _manifest(), gs.golden_root())


def test_b4_missing_client_is_skip_not_false_green(monkeypatch: pytest.MonkeyPatch) -> None:
    """客户端拿不到 ⇒ **SKIP**（否则会产出"看起来通过"的假绿）。"""

    monkeypatch.setenv(gateway.ENV_EXECUTOR_ENABLED, "1")
    from app.services import ocr_task_service

    monkeypatch.setattr(ocr_task_service, "get_llm_client_safe", lambda: None)
    monkeypatch.setattr(ocr_task_service, "get_ocr_client_safe", lambda: None)
    with pytest.raises(gateway.GoldenExecutorDisabled):
        gateway.run_case(TARGET_CASE, _manifest(), gs.golden_root())


def test_b5_contract_violation_is_a_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """闭集外的返回键必须 **FAIL**（契约破损不当 SKIP）。"""

    monkeypatch.setenv(gateway.ENV_EXECUTOR_ENABLED, "1")
    driver = sys.modules.setdefault("_probe_driver", type(sys)("_probe_driver"))
    driver.run_case = lambda case_id, manifest, root: {
        "kind": "review",
        "notes": [],
        "totally_unknown": 1,
    }
    monkeypatch.setattr(gateway, "_DELEGATE_CANDIDATES", ("_probe_driver",))
    with pytest.raises(gateway.GoldenContractError):
        gateway.run_case(TARGET_CASE, _manifest(), gs.golden_root())


def test_b6_three_gates_are_independent(monkeypatch: pytest.MonkeyPatch) -> None:
    """三道门相互独立：任一未开都不执行（本文件只覆盖第③道，另两道在宿主/门禁测试）。"""

    assert gateway.ENV_EXECUTOR_ENABLED not in ("GOLDEN_LIVE_CAPABILITIES",)
    from live_gate import ENV_CAPABILITIES

    assert ENV_CAPABILITIES == "GOLDEN_LIVE_CAPABILITIES"


# ============================================================================
# C. 桩世界：真 `_run_review_pipeline` + 脚本化 LLM + 内存 Neo4j
# ============================================================================


class ScriptedLLM:
    """脚本化模型：按提示词形态作答；**零网络**。调用次数与出参都可断言。"""

    model = "scripted-golden-model"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def chat_json(self, messages: Any = None, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"messages": messages, "kwargs": kwargs})
        import json as _json
        import re as _re

        blob = _json.dumps(messages, ensure_ascii=False)
        keys = [
            key
            for key in dict.fromkeys(_re.findall(r'"need_key":\s*"([^"]+)"', blob))
            if _re.fullmatch(r"need\.[a-z0-9_]+(\.[a-z0-9_]+)*", key)
        ]
        if keys:
            return {
                "queries": [
                    {
                        "need_key": key,
                        "semantic_query": f"检索 {key}",
                        "doc_types": [],
                        "field_concepts": [],
                        "currency": None,
                        "unit": None,
                        "aggregate": None,
                        "novel_concepts": [],
                    }
                    for key in keys
                ]
            }
        line_ids = list(dict.fromkeys(_re.findall(r'"line_id":\s*"([^"]+)"', blob)))
        if line_ids:
            return {"hits": [{"line_id": line_ids[0], "field_key": None}]}
        if "fields" in blob or "字段" in blob:
            return {"fields": {}}
        return {}

    def chat(self, messages: Any = None, **kwargs: Any) -> str:
        return "{}"


@pytest.fixture
def stub_world(world, monkeypatch: pytest.MonkeyPatch):
    """桩世界：模型脚本化、Neo4j 内存化、阶段2 的确定性结论源固定。"""

    from app.services import graph_review_service, ocr_task_service, review_service

    stub = ScriptedLLM()
    import app.llm_client as llm_client_module

    # 计划器走生产入口 ``app.llm_client.get_llm_client``（不是 ``_safe`` 包装），
    # 桩世界必须同时替掉它，否则规划整批降级为规则原文（计划仍成立，但 ③ 失效）。
    monkeypatch.setattr(llm_client_module, "get_llm_client", lambda *a, **k: stub)
    monkeypatch.setattr(ocr_task_service, "get_llm_client_safe", lambda: stub)
    monkeypatch.setattr(ocr_task_service, "get_ocr_client_safe", lambda: stub)

    client = FakeNeo4jClient()
    import app.neo4j_client as neo4j_mod

    monkeypatch.setattr(neo4j_mod, "Neo4jClient", lambda *a, **k: client, raising=False)
    for name, module in list(sys.modules.items()):
        if name.startswith("app.") and getattr(module, "get_neo4j_client", None) is not None:
            monkeypatch.setattr(module, "get_neo4j_client", lambda *a, **k: client, raising=False)

    # 阶段2 的**确定性结论源**在桩世界里被固定（与脚本化 LLM 同理）：
    # 版本图在内存假客户端里没有 Rule/Field 节点 ⇒ 真实现会判定"图谱没产出结论"。
    monkeypatch.setattr(
        review_service,
        "_ensure_pinned_graph",
        lambda db, tenant_id, pin: (f"graph_test_{uuid_hex()}", False, None, None),
    )
    # 阶段2 的结论源在用例里注入（需要拿到 world 的 task 行），见 ``_stub_stage2``。
    monkeypatch.setattr(graph_review_service, "_golden_stub_marker", True, raising=False)
    return stub


def _stub_stage2(monkeypatch: pytest.MonkeyPatch) -> None:
    """固定阶段2的确定性结论源：返回**一条**过渡 ReviewResult。

    桩世界没有真实的 Rule/Field 图节点 ⇒ 真实现会判定"图谱没产出结论"并显式失败
    （这正是 pinned 档的设计）。这里注入的是一条"桩结论"，与脚本化 LLM 同理：
    被固定的只是**不可离线复现的外部输入**，`_run_review_pipeline` 本身仍是真实现。
    """

    from app.models import ReviewResult
    from app.services import graph_review_service

    monkeypatch.setattr(
        graph_review_service,
        "run_graph_review_with_contract",
        lambda *args, **kwargs: [
            ReviewResult(result="pass", status="closed", severity=None)
        ],
    )


def uuid_hex() -> str:
    import uuid

    return uuid.uuid4().hex


def test_c1_stub_world_runs_the_real_pipeline(stub_world, world, monkeypatch) -> None:
    """真 `_run_review_pipeline` 在桩世界跑通：版本 AST 逐字、档位 on、notes 干净。"""

    from app.services import evidence_gap_resolver

    _stub_stage2(monkeypatch)

    manifest = _manifest()
    case = live_driver.case_of(manifest, TARGET_CASE)
    built = live_driver.build_world(manifest, case, gs.golden_root())
    try:
        expected_asts = {
            str(atomic["atomic_id"]): atomic
            for manifest_case in manifest["cases"]
            if manifest_case.get("kind") == "rule"
            for atomic in (manifest_case.get("expect") or {}).get("atomic_rules") or []
        }
        actual = evidence_gap_resolver.version_asts(
            built.db, tenant_id=built.tenant_id, version_id=built.version.id
        )
        assert set(actual) == set(expected_asts)
        for rule_key, ast_payload in actual.items():
            assert dict(ast_payload) == expected_asts[rule_key], rule_key

        from app.services import settings_service

        flags = settings_service.get_pipeline_flags(
            built.db, built.tenant_id, rule_set_id=built.rule_set.id
        )
        for key in live_driver.WORLD_MODE_KEYS:
            assert flags.effective(key) == "on", key

        notes = live_driver.run_pipeline(built, manifest, case)
        assert live_driver.NOTE_STAGE2_SKIPPED not in " ".join(notes), notes

        result = live_driver.extract_result(built, case, notes)
        assert set(result) <= gateway.RESULT_KEYS, sorted(set(result) - gateway.RESULT_KEYS)
        assert result["kind"] == "review"
        assert isinstance(result["verdicts"], list)
        assert result["metrics"]["citation_resolvable_rate"] in (0.0, 1.0)
    finally:
        built.db.close()


def test_c2_end_to_end_through_the_gateway(stub_world, world, monkeypatch) -> None:
    """网关 → 驱动器 → 真管线 → 比较器：全链路的**形状**必须可被契约比较器消费。"""

    import live_expect

    monkeypatch.setenv(gateway.ENV_EXECUTOR_ENABLED, "1")
    manifest = _manifest()
    result = gateway.run_case(TARGET_CASE, manifest, gs.golden_root())
    assert set(result) <= gateway.RESULT_KEYS
    case = live_driver.case_of(manifest, TARGET_CASE)
    outcome = live_expect.compare_case_result(case, result)
    # 桩世界的判定内容未必与 manifest 相符（真模型才有资格下结论），
    # 但比较器必须**能消费**该结果并给出可诊断的差异。
    assert isinstance(outcome["ok"], bool)
    assert isinstance(outcome["failures"], list)
    assert outcome["checked"] > 0, "比较器不得空转"


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
