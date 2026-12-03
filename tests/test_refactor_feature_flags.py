# -*- coding: utf-8 -*-
"""Task E0.3：四态 Feature Flag 与运行快照测试。

背景（docs/DocGraph智能规则与证据架构重构-开发任务拆解.md §1.3 / Task E0.3）：
主要能力不使用简单布尔开关，而统一使用四态模式 ``off → shadow → canary → on``；
所有新链路入口必须能被统一开关控制，并在任务启动时把**不可变快照**写进运行记录。

本文件只验证"运行开关 + 通用元数据"这一层，不含任何业务规则 / 关键词 / 别名：

1. 十个 V2 开关默认全 off，元数据（kind/options/risk/retire_condition…）可被前端通用渲染；
2. 一次读取生成不可变快照：租户隔离、稳定 canary、Kill Switch、租户/规则集 allowlist 范围；
3. 读取失败一律 fail-closed（全 off、绝不抛、不 rollback）；
4. 写入端只对新增 kind（mode/list）做闸门校验，旧 kind 清洗语义不变；
5. 快照与 E0.1 ``capture_feature_flags_snapshot`` 的真实集成（source == "provider"）。

运行（需 Postgres，TEST_DATABASE_URL 指向 *_test 库）：
    pytest tests/test_refactor_feature_flags.py -q
"""

from __future__ import annotations

import ast
import json
import re
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models import (
    AuditLog,
    Contract,
    Document,
    ReviewTask,
    RuleSet,
    SystemSetting,
    Tenant,
)
from app.services import refactor_metrics as metrics
from app.services import settings_service
from app.services.settings_service import (
    CANARY_SALT,
    MODE_KEYS,
    MODE_VALUES,
    PIPELINE_FLAG_KEYS,
    canary_bucket,
    get_pipeline_flags,
    update_settings,
    update_settings_with_report,
)

# canary 回归字面量：salt + 固定租户 → 固定桶（变更 salt 等于全体重排，属破坏性运维动作）
PINNED_TENANT_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
PINNED_BUCKET = 16

KILL_SWITCH_KEY = "pipeline.kill_switch"
CANARY_PERCENT_KEY = "pipeline.canary_percent"
TENANT_ALLOWLIST_KEY = "pipeline.tenant_allowlist"
ALLOW_FULL_ON_KEY = "pipeline.allow_full_on"
PARSER_MODE_KEY = "rules.parser_v2_mode"
PARSER_ALLOWLIST_KEY = "rules.parser_v2_mode.rule_set_allowlist"
LIFECYCLE_MODE_KEY = "rules.lifecycle_v2_mode"


# ---------------------------------------------------------------- 夹具与 helper


@dataclass(frozen=True)
class FlagWorld:
    tenant_a: uuid.UUID
    tenant_b: uuid.UUID
    tenant_pinned: uuid.UUID
    rule_set_a: uuid.UUID
    rule_set_b: uuid.UUID
    contract_a: uuid.UUID
    document_a: uuid.UUID


@pytest.fixture
def flags_world(migrated_db, two_tenants) -> FlagWorld:
    """两租户 + 一个固定 UUID 的 canary 回归租户 + 两个规则集 + 合同与文档。"""
    tenant_a, tenant_b = two_tenants
    pinned = Tenant(id=PINNED_TENANT_ID, name="canary 回归租户", status="active")
    rule_set_a = RuleSet(tenant_id=tenant_a.id, name=f"flags-a-{uuid4().hex[:8]}")
    rule_set_b = RuleSet(tenant_id=tenant_b.id, name=f"flags-b-{uuid4().hex[:8]}")
    migrated_db.add_all([pinned, rule_set_a, rule_set_b])
    migrated_db.flush()
    contract_a = Contract(
        tenant_id=tenant_a.id,
        rule_set_id=rule_set_a.id,
        contract_no=f"FLAGS-{uuid4().hex[:8]}",
    )
    migrated_db.add(contract_a)
    migrated_db.flush()
    document_a = Document(
        tenant_id=tenant_a.id,
        contract_id=contract_a.id,
        file_name="flags.pdf",
        file_path="/tmp/flags.pdf",
        file_type="pdf",
        doc_type="其他",
    )
    migrated_db.add(document_a)
    migrated_db.commit()
    return FlagWorld(
        tenant_a=tenant_a.id,
        tenant_b=tenant_b.id,
        tenant_pinned=pinned.id,
        rule_set_a=rule_set_a.id,
        rule_set_b=rule_set_b.id,
        contract_a=contract_a.id,
        document_a=document_a.id,
    )


def _put_raw(db, tenant_id, key: str, value) -> None:
    """直写一行设置（模拟历史数据 / 手工配置），绕过写入端闸门。"""
    row = db.execute(
        select(SystemSetting).where(
            SystemSetting.tenant_id == tenant_id,
            SystemSetting.key == key,
        )
    ).scalar_one_or_none()
    if row is None:
        db.add(
            SystemSetting(
                tenant_id=tenant_id,
                key=key,
                value=value,
                group="实验特性",
                label=key,
                kind="text",
            )
        )
    else:
        row.value = value
    db.commit()


def _setting_row(db, tenant_id, key: str) -> SystemSetting | None:
    return db.execute(
        select(SystemSetting).where(
            SystemSetting.tenant_id == tenant_id,
            SystemSetting.key == key,
        )
    ).scalar_one_or_none()


def _enable_full_on(db, tenant_id) -> None:
    """写入端闸门：只有 allow_full_on=true 之后 mode="on" 才允许落库。"""
    result = update_settings_with_report(
        db, tenant_id, [{"key": ALLOW_FULL_ON_KEY, "value": True}]
    )
    assert result.rejected == ()
    assert _setting_row(db, tenant_id, ALLOW_FULL_ON_KEY).value is True


class _FakeResult:
    def __init__(self, rows) -> None:
        self._rows = list(rows)

    def all(self):
        return list(self._rows)


class _FakeSession:
    """只实现 get_pipeline_flags 需要的那一次 execute()。"""

    def __init__(self, rows=None, error: Exception | None = None) -> None:
        self.rows = list(rows or [])
        self.error = error
        self.calls = 0
        self.commits = 0
        self.rollbacks = 0

    def execute(self, statement):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return _FakeResult(self.rows)

    def commit(self) -> None:  # pragma: no cover - 断言"从未被调用"
        self.commits += 1

    def rollback(self) -> None:  # pragma: no cover - 断言"从未被调用"
        self.rollbacks += 1


# ---------------------------------------------------------------- 1) 默认全 off


def test_ten_mode_flags_default_off(migrated_db, flags_world: FlagWorld) -> None:
    assert len(MODE_KEYS) == 10
    snapshot = get_pipeline_flags(migrated_db, flags_world.tenant_a)

    assert snapshot.read_status == "ok"
    assert snapshot.read_warnings == ()
    assert set(snapshot.flags) == set(MODE_KEYS)
    for key in MODE_KEYS:
        flag = snapshot.flag(key)
        assert flag.key == key
        assert flag.mode == "off"
        assert flag.effective == "off"
        assert flag.reason == "MODE_OFF"
        assert flag.raw_value is None
        assert flag.is_default is True
        assert flag.bucket == canary_bucket(flags_world.tenant_a)
        assert flag.runs() is False
        assert flag.is_live() is False
        assert flag.is_shadow() is False

    assert snapshot.effective_map() == {key: "off" for key in MODE_KEYS}
    assert snapshot.live_keys() == ()
    assert snapshot.shadow_keys() == ()
    assert snapshot.kill_switch is False


def test_finalized_product_flags_force_only_requested_paths_on() -> None:
    snapshot = settings_service.PipelineFlagsSnapshot.all_off(
        tenant_id=uuid4(),
        rule_set_id=uuid4(),
    )

    finalized = settings_service.finalized_product_flags(
        snapshot,
        "review.version_pinned_mode",
        "graph.projection_v2_mode",
    )
    exported = settings_service.finalized_product_flags_snapshot(
        snapshot,
        PARSER_MODE_KEY,
    )

    assert snapshot.effective("review.version_pinned_mode") == "off"
    assert finalized.effective("review.version_pinned_mode") == "on"
    assert finalized.effective("graph.projection_v2_mode") == "on"
    assert finalized.effective(PARSER_MODE_KEY) == "off"
    assert finalized.snapshot_hash != snapshot.snapshot_hash
    assert exported["modes"][PARSER_MODE_KEY] == "on"
    assert exported["flags"][PARSER_MODE_KEY]["effective"] == "on"
    assert exported["finalized_product_path"] is True
    assert snapshot.allow_full_on is False
    assert snapshot.canary_percent == 0.0
    assert snapshot.tenant_allowlist == ()
    assert snapshot.snapshot_version == 1
    assert snapshot.captured_at.tzinfo is not None
    assert snapshot.captured_at.utcoffset().total_seconds() == 0

    # 未注册 key 一律 off，不抛异常
    assert snapshot.effective("not.a.registered.key") == "off"
    assert snapshot.runs("not.a.registered.key") is False
    unknown = snapshot.flag("not.a.registered.key")
    assert unknown.effective == "off" and unknown.mode == "off"


# ---------------------------------------------------------------- 2) 不可变


def test_snapshot_is_immutable(migrated_db, flags_world: FlagWorld) -> None:
    snapshot = get_pipeline_flags(migrated_db, flags_world.tenant_a)
    assert type(snapshot.flags) is MappingProxyType

    with pytest.raises(TypeError):
        snapshot.flags[PARSER_MODE_KEY] = None  # type: ignore[index]
    with pytest.raises(TypeError):
        snapshot.tenant_allowlist = ("x",)  # type: ignore[misc]
    with pytest.raises(TypeError):
        snapshot.kill_switch = True  # type: ignore[misc]
    with pytest.raises(TypeError):
        del snapshot.canary_percent  # type: ignore[misc]

    flag = snapshot.flag(PARSER_MODE_KEY)
    with pytest.raises(TypeError):
        flag.effective = "on"  # type: ignore[misc]

    # 快照对象自身不可变，但内容必须完整可读
    assert snapshot.flags[PARSER_MODE_KEY].effective == "off"


def test_snapshot_json_roundtrip_is_stable(migrated_db, flags_world: FlagWorld) -> None:
    snapshot = get_pipeline_flags(migrated_db, flags_world.tenant_a)
    payload = snapshot.to_json()
    encoded = json.dumps(payload, ensure_ascii=False)
    assert json.loads(encoded) == payload
    assert set(payload) == {
        "snapshot_version",
        "config_hash",
        "snapshot_hash",
        "captured_at",
        "tenant_id",
        "rule_set_id",
        "read_status",
        "read_warnings",
        "global",
        "modes",
        "flags",
    }
    assert set(payload["global"]) == {
        "kill_switch",
        "allow_full_on",
        "canary_percent",
        "tenant_allowlist",
        "rule_set_allowlists",
    }
    assert set(payload["modes"]) == set(MODE_KEYS)
    assert payload["tenant_id"] == str(flags_world.tenant_a)
    assert payload["rule_set_id"] is None
    assert set(payload["flags"][PARSER_MODE_KEY]) == {
        "key",
        "mode",
        "effective",
        "reason",
        "raw_value",
        "is_default",
        "bucket",
    }
    assert payload["flags"][PARSER_MODE_KEY]["bucket"] == canary_bucket(
        flags_world.tenant_a
    )
    assert payload["modes"][PARSER_MODE_KEY] == "off"


# ---------------------------------------------------------------- 3-4) 覆盖与隔离


def test_tenant_override_shadow_and_isolation(
    migrated_db, flags_world: FlagWorld
) -> None:
    update_settings(
        migrated_db,
        flags_world.tenant_a,
        [{"key": PARSER_MODE_KEY, "value": "shadow"}],
    )

    snapshot_a = get_pipeline_flags(migrated_db, flags_world.tenant_a)
    flag_a = snapshot_a.flag(PARSER_MODE_KEY)
    assert flag_a.mode == "shadow"
    assert flag_a.effective == "shadow"
    assert flag_a.reason == "MODE"
    assert flag_a.is_shadow() is True
    assert flag_a.is_live() is False
    assert flag_a.runs() is True
    assert flag_a.is_default is False
    assert flag_a.raw_value == "shadow"
    assert snapshot_a.shadow_keys() == (PARSER_MODE_KEY,)
    assert snapshot_a.live_keys() == ()

    # 租户隔离：B 无覆盖 → 全 off
    snapshot_b = get_pipeline_flags(migrated_db, flags_world.tenant_b)
    assert snapshot_b.flag(PARSER_MODE_KEY).effective == "off"
    assert snapshot_b.flag(PARSER_MODE_KEY).reason == "MODE_OFF"
    assert snapshot_b.shadow_keys() == ()


def test_tenant_isolation_with_full_on(migrated_db, flags_world: FlagWorld) -> None:
    _enable_full_on(migrated_db, flags_world.tenant_a)
    update_settings(
        migrated_db,
        flags_world.tenant_a,
        [{"key": PARSER_MODE_KEY, "value": "on"}],
    )

    snapshot_a = get_pipeline_flags(migrated_db, flags_world.tenant_a)
    assert snapshot_a.flag(PARSER_MODE_KEY).effective == "on"
    assert snapshot_a.flag(PARSER_MODE_KEY).reason == "MODE"
    assert snapshot_a.live_keys() == (PARSER_MODE_KEY,)

    snapshot_b = get_pipeline_flags(migrated_db, flags_world.tenant_b)
    assert snapshot_b.flag(PARSER_MODE_KEY).effective == "off"
    assert snapshot_b.allow_full_on is False


# ---------------------------------------------------------------- 5) Kill Switch


def test_kill_switch_overrides_everything(migrated_db, flags_world: FlagWorld) -> None:
    _enable_full_on(migrated_db, flags_world.tenant_a)
    update_settings(
        migrated_db,
        flags_world.tenant_a,
        [{"key": PARSER_MODE_KEY, "value": "on"}],
    )
    _put_raw(migrated_db, flags_world.tenant_a, CANARY_PERCENT_KEY, 100)
    _put_raw(
        migrated_db,
        flags_world.tenant_a,
        TENANT_ALLOWLIST_KEY,
        [str(flags_world.tenant_a)],
    )
    _put_raw(
        migrated_db,
        flags_world.tenant_a,
        f"{PARSER_MODE_KEY}.rule_set_allowlist",
        [str(flags_world.rule_set_a)],
    )
    _put_raw(migrated_db, flags_world.tenant_a, KILL_SWITCH_KEY, True)

    snapshot = get_pipeline_flags(
        migrated_db, flags_world.tenant_a, rule_set_id=flags_world.rule_set_a
    )
    assert snapshot.kill_switch is True
    assert snapshot.canary_percent == 100.0
    for key in MODE_KEYS:
        flag = snapshot.flag(key)
        assert flag.effective == "off"
        assert flag.reason == "KILL_SWITCH"
        assert flag.runs() is False
    assert snapshot.live_keys() == () and snapshot.shadow_keys() == ()


def test_kill_switch_outranks_invalid_mode_value(
    migrated_db, flags_world: FlagWorld
) -> None:
    """P1 压过 P2：某个开关写错值不能使"一键回旧链路"失效。"""
    _put_raw(migrated_db, flags_world.tenant_a, KILL_SWITCH_KEY, True)
    _put_raw(migrated_db, flags_world.tenant_a, PARSER_MODE_KEY, "banana")
    _put_raw(migrated_db, flags_world.tenant_a, LIFECYCLE_MODE_KEY, "canary")

    snapshot = get_pipeline_flags(migrated_db, flags_world.tenant_a)
    for key in MODE_KEYS:
        assert snapshot.flag(key).reason == "KILL_SWITCH"
        assert snapshot.flag(key).effective == "off"
    # 非法值仍然留痕（配置问题不能因为 Kill Switch 被掩盖）
    assert "FLAGS_INVALID_MODE_VALUE" in snapshot.read_warnings
    assert snapshot.to_json()["flags"][PARSER_MODE_KEY]["raw_value"] == "banana"


# ---------------------------------------------------------------- 6-8) 范围与白名单


def test_tenant_allowlist_scopes_participation(
    migrated_db, flags_world: FlagWorld
) -> None:
    _put_raw(
        migrated_db,
        flags_world.tenant_a,
        TENANT_ALLOWLIST_KEY,
        [str(flags_world.tenant_b)],
    )
    _put_raw(migrated_db, flags_world.tenant_a, PARSER_MODE_KEY, "on")
    # B 自己的设置里把 B 列进名单：名单是"该租户是否可参与实验"的硬范围
    _put_raw(
        migrated_db,
        flags_world.tenant_b,
        TENANT_ALLOWLIST_KEY,
        [str(flags_world.tenant_b)],
    )
    _put_raw(migrated_db, flags_world.tenant_b, PARSER_MODE_KEY, "on")

    outside = get_pipeline_flags(migrated_db, flags_world.tenant_a)
    assert outside.tenant_allowlist == (str(flags_world.tenant_b),)
    assert outside.flag(PARSER_MODE_KEY).effective == "off"
    assert outside.flag(PARSER_MODE_KEY).reason == "SCOPE_MISS_TENANT"
    # 名单是租户级硬范围：其余开关同样 off
    assert outside.effective_map() == {key: "off" for key in MODE_KEYS}

    inside = get_pipeline_flags(migrated_db, flags_world.tenant_b)
    flag = inside.flag(PARSER_MODE_KEY)
    assert flag.effective == "on"
    assert flag.reason == "ALLOWLIST_TENANT"


def test_rule_set_allowlist_only_affects_its_flag(
    migrated_db, flags_world: FlagWorld
) -> None:
    _put_raw(migrated_db, flags_world.tenant_a, PARSER_ALLOWLIST_KEY, [str(flags_world.rule_set_b)])
    _put_raw(migrated_db, flags_world.tenant_a, PARSER_MODE_KEY, "on")
    _put_raw(migrated_db, flags_world.tenant_a, LIFECYCLE_MODE_KEY, "on")

    miss = get_pipeline_flags(
        migrated_db, flags_world.tenant_a, rule_set_id=flags_world.rule_set_a
    )
    assert miss.flag(PARSER_MODE_KEY).effective == "off"
    assert miss.flag(PARSER_MODE_KEY).reason == "SCOPE_MISS_RULE_SET"
    # 其他开关不受该 flag 的规则集名单影响
    assert miss.flag(LIFECYCLE_MODE_KEY).effective == "on"
    assert miss.flag(LIFECYCLE_MODE_KEY).reason == "MODE"
    assert miss.live_keys() == (LIFECYCLE_MODE_KEY,)

    null_rule_set = get_pipeline_flags(migrated_db, flags_world.tenant_a, rule_set_id=None)
    assert null_rule_set.flag(PARSER_MODE_KEY).effective == "off"
    assert null_rule_set.flag(PARSER_MODE_KEY).reason == "SCOPE_MISS_RULE_SET_NULL"
    assert null_rule_set.flag(LIFECYCLE_MODE_KEY).effective == "on"

    hit = get_pipeline_flags(
        migrated_db, flags_world.tenant_a, rule_set_id=flags_world.rule_set_b
    )
    assert hit.flag(PARSER_MODE_KEY).effective == "on"
    assert hit.flag(PARSER_MODE_KEY).reason == "ALLOWLIST_RULE_SET"


def test_allowlist_hit_skips_canary_dice(migrated_db, flags_world: FlagWorld) -> None:
    _put_raw(migrated_db, flags_world.tenant_a, CANARY_PERCENT_KEY, 0)
    _put_raw(
        migrated_db,
        flags_world.tenant_a,
        TENANT_ALLOWLIST_KEY,
        [str(flags_world.tenant_a)],
    )
    _put_raw(migrated_db, flags_world.tenant_a, PARSER_MODE_KEY, "canary")

    snapshot = get_pipeline_flags(migrated_db, flags_world.tenant_a)
    flag = snapshot.flag(PARSER_MODE_KEY)
    assert flag.effective == "on"
    assert flag.reason == "ALLOWLIST_TENANT"
    assert snapshot.canary_percent == 0.0

    # 规则集名单同样跳过骰子，且 shadow 命中名单仍只给 shadow
    _put_raw(migrated_db, flags_world.tenant_a, TENANT_ALLOWLIST_KEY, [])
    _put_raw(migrated_db, flags_world.tenant_a, PARSER_MODE_KEY, "shadow")
    _put_raw(migrated_db, flags_world.tenant_a, PARSER_ALLOWLIST_KEY, [str(flags_world.rule_set_a)])
    snapshot_shadow = get_pipeline_flags(
        migrated_db, flags_world.tenant_a, rule_set_id=flags_world.rule_set_a
    )
    assert snapshot_shadow.flag(PARSER_MODE_KEY).effective == "shadow"
    assert snapshot_shadow.flag(PARSER_MODE_KEY).reason == "ALLOWLIST_RULE_SET"


# ---------------------------------------------------------------- 9-11) canary


def test_canary_bucket_is_stable_and_pinned() -> None:
    assert CANARY_SALT == "docgraph.rollout.v1"
    assert canary_bucket("11111111-1111-1111-1111-111111111111") == PINNED_BUCKET
    assert canary_bucket(PINNED_TENANT_ID) == PINNED_BUCKET
    assert canary_bucket("11111111-1111-1111-1111-111111111111".upper()) == PINNED_BUCKET
    for _ in range(3):
        assert canary_bucket(PINNED_TENANT_ID) == PINNED_BUCKET
    for _ in range(50):
        assert 0 <= canary_bucket(uuid4()) < 100


def test_canary_boundaries_and_monotonicity(
    migrated_db, flags_world: FlagWorld
) -> None:
    _put_raw(migrated_db, flags_world.tenant_pinned, PARSER_MODE_KEY, "canary")
    assert canary_bucket(flags_world.tenant_pinned) == PINNED_BUCKET

    # 边界：桶 16 → percent 16 不命中，percent 17 命中；0 恒不命中，100 恒命中
    for percent, expected, reason in (
        (0, "off", "CANARY_MISS"),
        (PINNED_BUCKET, "off", "CANARY_MISS"),
        (PINNED_BUCKET + 1, "on", "CANARY_HIT"),
        (100, "on", "CANARY_HIT"),
    ):
        _put_raw(migrated_db, flags_world.tenant_pinned, CANARY_PERCENT_KEY, percent)
        flag = get_pipeline_flags(migrated_db, flags_world.tenant_pinned).flag(
            PARSER_MODE_KEY
        )
        assert flag.mode == "canary"
        assert flag.effective == expected, percent
        assert flag.reason == reason, percent
        assert flag.bucket == PINNED_BUCKET

    # 阈值语义（用该租户的真实 bucket，不写死 16）：percent ≤ bucket → off，> bucket → on
    real_bucket = canary_bucket(flags_world.tenant_a)
    _put_raw(migrated_db, flags_world.tenant_a, PARSER_MODE_KEY, "canary")
    sequence = []
    for percent in (0, real_bucket, real_bucket + 1, 100):
        _put_raw(migrated_db, flags_world.tenant_a, CANARY_PERCENT_KEY, percent)
        sequence.append(
            get_pipeline_flags(migrated_db, flags_world.tenant_a)
            .flag(PARSER_MODE_KEY)
            .effective
        )
    assert sequence == ["off", "off", "on", "on"], (real_bucket, sequence)


def test_canary_is_independent_of_rule_set(migrated_db, flags_world: FlagWorld) -> None:
    _put_raw(migrated_db, flags_world.tenant_a, PARSER_MODE_KEY, "canary")
    _put_raw(migrated_db, flags_world.tenant_a, CANARY_PERCENT_KEY, 50)

    results = {
        get_pipeline_flags(migrated_db, flags_world.tenant_a, rule_set_id=rule_set)
        .flag(PARSER_MODE_KEY)
        .effective
        for rule_set in (None, flags_world.rule_set_a, flags_world.rule_set_b)
    }
    assert len(results) == 1
    expected = "on" if canary_bucket(flags_world.tenant_a) < 50 else "off"
    assert results == {expected}

    # 同一租户十个开关同进同出：换 flag 不改变桶
    buckets = {
        get_pipeline_flags(migrated_db, flags_world.tenant_a).flag(key).bucket
        for key in MODE_KEYS
    }
    assert buckets == {canary_bucket(flags_world.tenant_a)}


# ---------------------------------------------------------------- 12-14) 非法输入


def test_invalid_mode_value_fails_closed_without_affecting_others(
    migrated_db, flags_world: FlagWorld
) -> None:
    _put_raw(migrated_db, flags_world.tenant_a, PARSER_MODE_KEY, "banana")
    _put_raw(migrated_db, flags_world.tenant_a, LIFECYCLE_MODE_KEY, 123)

    snapshot = get_pipeline_flags(migrated_db, flags_world.tenant_a)
    flag = snapshot.flag(PARSER_MODE_KEY)
    assert flag.effective == "off"
    assert flag.reason == "FLAGS_INVALID_MODE_VALUE"
    assert flag.is_default is False
    assert flag.raw_value == "banana"
    assert snapshot.flag(LIFECYCLE_MODE_KEY).reason == "FLAGS_INVALID_MODE_VALUE"
    assert snapshot.read_warnings == ("FLAGS_INVALID_MODE_VALUE",)
    assert snapshot.effective_map() == {key: "off" for key in MODE_KEYS}
    # to_json 保留原始声明值，便于复现
    assert snapshot.to_json()["flags"][PARSER_MODE_KEY]["raw_value"] == "banana"

    # 其余开关照常工作
    _put_raw(migrated_db, flags_world.tenant_a, f"{LIFECYCLE_MODE_KEY}", "on")
    _put_raw(migrated_db, flags_world.tenant_a, KILL_SWITCH_KEY, False)
    assert (
        get_pipeline_flags(migrated_db, flags_world.tenant_a)
        .flag(LIFECYCLE_MODE_KEY)
        .effective
        == "on"
    )


def test_invalid_canary_percent_is_safe(migrated_db, flags_world: FlagWorld) -> None:
    _put_raw(migrated_db, flags_world.tenant_a, PARSER_MODE_KEY, "canary")

    for bad in ("not-a-number", -5, 150, 100.5):
        _put_raw(migrated_db, flags_world.tenant_a, CANARY_PERCENT_KEY, bad)
        snapshot = get_pipeline_flags(migrated_db, flags_world.tenant_a)
        # 越界不 clamp 到 100：配置错误必须 fail-closed（不能变成"全量放量"）
        assert snapshot.canary_percent == 0.0, bad
        assert snapshot.read_warnings == ("FLAGS_INVALID_PERCENT",), bad
        assert snapshot.flag(PARSER_MODE_KEY).effective == "off", bad
        assert snapshot.flag(PARSER_MODE_KEY).reason == "CANARY_MISS", bad

    # JSONB 存不了 NaN/∞，用假会话覆盖读取路径
    for non_finite in (float("nan"), float("inf"), float("-inf")):
        fake = _FakeSession(rows=[(CANARY_PERCENT_KEY, non_finite)])
        non_finite_snapshot = get_pipeline_flags(fake, flags_world.tenant_a)
        assert non_finite_snapshot.canary_percent == 0.0
        assert non_finite_snapshot.read_warnings == ("FLAGS_INVALID_PERCENT",)
        assert non_finite_snapshot.flag(PARSER_MODE_KEY).effective == "off"

    # 边界 100 是合法值（显式声明全量），与"越界被拒"区分开
    _put_raw(migrated_db, flags_world.tenant_a, CANARY_PERCENT_KEY, 100)
    boundary = get_pipeline_flags(migrated_db, flags_world.tenant_a)
    assert boundary.canary_percent == 100.0
    assert boundary.read_warnings == ()
    assert boundary.flag(PARSER_MODE_KEY).reason == "CANARY_HIT"


def test_invalid_allowlist_fails_closed_and_accepts_string_form(
    migrated_db, flags_world: FlagWorld
) -> None:
    _put_raw(migrated_db, flags_world.tenant_a, PARSER_MODE_KEY, "on")

    # dict / int → 视为"不匹配任何租户"
    for bad in ({"a": "b"}, 7):
        _put_raw(migrated_db, flags_world.tenant_a, TENANT_ALLOWLIST_KEY, bad)
        snapshot = get_pipeline_flags(migrated_db, flags_world.tenant_a)
        assert snapshot.tenant_allowlist == ()
        assert "FLAGS_INVALID_ALLOWLIST" in snapshot.read_warnings
        assert snapshot.flag(PARSER_MODE_KEY).effective == "off"
        assert snapshot.flag(PARSER_MODE_KEY).reason == "SCOPE_MISS_TENANT"

    # 非空但无一条合法 UUID → 同样 fail-closed
    _put_raw(migrated_db, flags_world.tenant_a, TENANT_ALLOWLIST_KEY, ["not-a-uuid", " "])
    snapshot = get_pipeline_flags(migrated_db, flags_world.tenant_a)
    assert snapshot.tenant_allowlist == ()
    assert snapshot.flag(PARSER_MODE_KEY).reason == "SCOPE_MISS_TENANT"

    _put_raw(migrated_db, flags_world.tenant_a, TENANT_ALLOWLIST_KEY, [])
    _put_raw(migrated_db, flags_world.tenant_a, PARSER_ALLOWLIST_KEY, {"bad": 1})
    rule_set_snapshot = get_pipeline_flags(
        migrated_db, flags_world.tenant_a, rule_set_id=flags_world.rule_set_a
    )
    assert rule_set_snapshot.flag(PARSER_MODE_KEY).reason == "SCOPE_MISS_RULE_SET"

    # 逗号 / 换行 / 空格分隔的字符串是合法输入
    _put_raw(migrated_db, flags_world.tenant_a, TENANT_ALLOWLIST_KEY, [])
    _put_raw(
        migrated_db,
        flags_world.tenant_a,
        PARSER_ALLOWLIST_KEY,
        f"{flags_world.rule_set_a}, {flags_world.rule_set_b}",
    )
    string_snapshot = get_pipeline_flags(
        migrated_db, flags_world.tenant_a, rule_set_id=flags_world.rule_set_a
    )
    assert string_snapshot.flag(PARSER_MODE_KEY).effective == "on"
    assert string_snapshot.flag(PARSER_MODE_KEY).reason == "ALLOWLIST_RULE_SET"

    _put_raw(migrated_db, flags_world.tenant_a, PARSER_ALLOWLIST_KEY, [])
    _put_raw(
        migrated_db,
        flags_world.tenant_a,
        TENANT_ALLOWLIST_KEY,
        f"{flags_world.tenant_b}\n{flags_world.tenant_a}",
    )
    tenant_snapshot = get_pipeline_flags(migrated_db, flags_world.tenant_a)
    assert tenant_snapshot.tenant_allowlist == tuple(
        sorted({str(flags_world.tenant_a), str(flags_world.tenant_b)})
    )
    assert tenant_snapshot.flag(PARSER_MODE_KEY).reason == "ALLOWLIST_TENANT"

    # 未知多余 key 被忽略
    _put_raw(migrated_db, flags_world.tenant_a, "pipeline.unknown_knob", "x")
    assert get_pipeline_flags(migrated_db, flags_world.tenant_a).read_status == "ok"


# ---------------------------------------------------------------- 15-16) 读取失败


def test_db_error_returns_all_off_without_raising(flags_world: FlagWorld) -> None:
    fake = _FakeSession(error=RuntimeError("connection reset"))
    snapshot = get_pipeline_flags(fake, flags_world.tenant_a)

    assert fake.calls == 1
    assert fake.rollbacks == 0 and fake.commits == 0
    assert snapshot.read_status == "db_error"
    assert snapshot.read_warnings == ("FLAGS_DB_ERROR",)
    assert snapshot.effective_map() == {key: "off" for key in MODE_KEYS}
    for key in MODE_KEYS:
        flag = snapshot.flag(key)
        assert flag.effective == "off"
        assert flag.reason == "DB_ERROR"
        assert flag.raw_value is None
    json.dumps(snapshot.to_json())


def test_missing_db_or_tenant_is_handled(migrated_db, flags_world: FlagWorld) -> None:
    without_db = get_pipeline_flags(None, flags_world.tenant_a, rule_set_id=flags_world.rule_set_a)
    assert without_db.read_status == "no_db"
    assert without_db.read_warnings == ()
    assert without_db.effective_map() == {key: "off" for key in MODE_KEYS}
    assert without_db.flag(PARSER_MODE_KEY).reason == "NO_DB"
    assert without_db.tenant_id == str(flags_world.tenant_a)
    assert without_db.rule_set_id == str(flags_world.rule_set_a)

    # 与 get_setting 既有契约一致：有会话就必须有租户
    with pytest.raises(ValueError, match="tenant_id"):
        get_pipeline_flags(migrated_db, None, rule_set_id=flags_world.rule_set_a)


# ---------------------------------------------------------------- 17-18) 快照不漂移 / 哈希语义


def test_running_snapshot_does_not_drift(migrated_db, flags_world: FlagWorld) -> None:
    before = get_pipeline_flags(migrated_db, flags_world.tenant_a)
    frozen = json.dumps(before.to_json(), ensure_ascii=False, sort_keys=True)

    _enable_full_on(migrated_db, flags_world.tenant_a)
    update_settings(
        migrated_db,
        flags_world.tenant_a,
        [
            {"key": PARSER_MODE_KEY, "value": "on"},
            {"key": CANARY_PERCENT_KEY, "value": 100},
        ],
    )

    assert json.dumps(before.to_json(), ensure_ascii=False, sort_keys=True) == frozen
    assert before.config_hash == get_pipeline_flags(
        migrated_db, flags_world.tenant_b
    ).config_hash

    after = get_pipeline_flags(migrated_db, flags_world.tenant_a)
    assert after.flag(PARSER_MODE_KEY).effective == "on"
    assert after.canary_percent == 100.0
    assert after.config_hash != before.config_hash
    assert after.snapshot_hash != before.snapshot_hash


def test_config_hash_covers_configuration_only(
    migrated_db, flags_world: FlagWorld
) -> None:
    snapshot_a = get_pipeline_flags(migrated_db, flags_world.tenant_a)
    snapshot_b = get_pipeline_flags(migrated_db, flags_world.tenant_b)
    assert snapshot_a.config_hash == snapshot_b.config_hash
    assert snapshot_a.snapshot_hash != snapshot_b.snapshot_hash

    update_settings(
        migrated_db,
        flags_world.tenant_a,
        [{"key": PARSER_MODE_KEY, "value": "shadow"}],
    )
    changed = get_pipeline_flags(migrated_db, flags_world.tenant_a)
    assert changed.config_hash != snapshot_a.config_hash
    assert (
        get_pipeline_flags(migrated_db, flags_world.tenant_b).config_hash
        == snapshot_a.config_hash
    )

    # 两个租户的配置完全相同时 config_hash 相同、snapshot_hash 不同
    update_settings(
        migrated_db,
        flags_world.tenant_b,
        [{"key": PARSER_MODE_KEY, "value": "shadow"}],
    )
    twin = get_pipeline_flags(migrated_db, flags_world.tenant_b)
    assert twin.config_hash == changed.config_hash
    assert twin.snapshot_hash != changed.snapshot_hash

    # 直写 DB（读端语义）：写入端闸门要求先 allow_full_on，读端不受影响
    _put_raw(migrated_db, flags_world.tenant_a, CANARY_PERCENT_KEY, 25)
    assert (
        get_pipeline_flags(migrated_db, flags_world.tenant_a).config_hash
        != changed.config_hash
    )

    # 规则集不同不改变 config_hash，但改变 snapshot_hash
    same_config_other_rule_set = get_pipeline_flags(
        migrated_db, flags_world.tenant_a, rule_set_id=flags_world.rule_set_a
    )
    assert same_config_other_rule_set.config_hash == get_pipeline_flags(
        migrated_db, flags_world.tenant_a
    ).config_hash
    assert same_config_other_rule_set.snapshot_hash != get_pipeline_flags(
        migrated_db, flags_world.tenant_a
    ).snapshot_hash


def test_snapshot_persists_into_review_task(
    migrated_db, flags_world: FlagWorld
) -> None:
    _put_raw(migrated_db, flags_world.tenant_a, PARSER_MODE_KEY, "shadow")
    snapshot = get_pipeline_flags(
        migrated_db, flags_world.tenant_a, rule_set_id=flags_world.rule_set_a
    )
    payload = snapshot.to_json()

    task = ReviewTask(
        tenant_id=flags_world.tenant_a,
        contract_id=flags_world.contract_a,
        status="pending",
        feature_flags_snapshot=payload,
    )
    migrated_db.add(task)
    migrated_db.commit()
    migrated_db.expire_all()

    stored = migrated_db.execute(
        select(ReviewTask).where(ReviewTask.id == task.id)
    ).scalar_one()
    assert stored.feature_flags_snapshot == payload
    assert stored.feature_flags_snapshot["flags"][PARSER_MODE_KEY]["effective"] == "shadow"
    assert stored.feature_flags_snapshot["config_hash"] == snapshot.config_hash


# ---------------------------------------------------------------- 19-20) 写入端


def test_write_side_rejects_new_kinds(migrated_db, flags_world: FlagWorld) -> None:
    tenant_id = flags_world.tenant_a
    result = update_settings_with_report(
        migrated_db,
        tenant_id,
        [
            {"key": PARSER_MODE_KEY, "value": "banana"},
            {"key": TENANT_ALLOWLIST_KEY, "value": ["not-a-uuid"]},
            {"key": TENANT_ALLOWLIST_KEY, "value": {"a": "b"}},
            {"key": PARSER_ALLOWLIST_KEY, "value": "also-bad"},
            {"key": TENANT_ALLOWLIST_KEY, "value": [str(flags_world.tenant_b)]},
        ],
    )
    assert {item.reason for item in result.rejected} == {"invalid_value"}
    assert (
        {item.key for item in result.rejected}
        == {PARSER_MODE_KEY, TENANT_ALLOWLIST_KEY, PARSER_ALLOWLIST_KEY}
    )
    assert all(item.value_preview for item in result.rejected)
    # 合法项照常落库（名单已归一化），被拒项不落库
    assert _setting_row(migrated_db, tenant_id, TENANT_ALLOWLIST_KEY).value == [
        str(flags_world.tenant_b)
    ]
    for key in (PARSER_MODE_KEY, PARSER_ALLOWLIST_KEY):
        assert _setting_row(migrated_db, tenant_id, key) is None
    update_settings_with_report(
        migrated_db, tenant_id, [{"key": TENANT_ALLOWLIST_KEY, "value": None}]
    )

    # mode="on" 且 allow_full_on=false → 拒收；闸门只认落库值（同批次放开也不行）
    gated = update_settings_with_report(
        migrated_db,
        tenant_id,
        [
            {"key": ALLOW_FULL_ON_KEY, "value": True},
            {"key": PARSER_MODE_KEY, "value": "on"},
        ],
    )
    assert [item.reason for item in gated.rejected] == ["not_allowed"]
    assert gated.rejected[0].key == PARSER_MODE_KEY
    assert _setting_row(migrated_db, tenant_id, PARSER_MODE_KEY) is None
    assert _setting_row(migrated_db, tenant_id, ALLOW_FULL_ON_KEY).value is True

    # 审计：settings.update 的 metadata 带 rejected 摘要（拒收可追溯）
    audits = migrated_db.execute(
        select(AuditLog).where(
            AuditLog.tenant_id == tenant_id, AuditLog.action == "settings.update"
        )
    ).scalars().all()
    gated_audits = [
        row
        for row in audits
        if any(
            entry.get("reason") == "not_allowed"
            for entry in row.metadata_json.get("rejected", [])
        )
    ]
    assert len(gated_audits) == 1
    audit = gated_audits[0]
    assert audit.metadata_json["rejected"] == [
        {
            "key": PARSER_MODE_KEY,
            "reason": "not_allowed",
            "value_preview": "on",
        }
    ]
    assert audit.metadata_json["keys"] == [ALLOW_FULL_ON_KEY]

    # allow_full_on 已落库为 true → on 可落库并生效
    allowed = update_settings_with_report(
        migrated_db, tenant_id, [{"key": PARSER_MODE_KEY, "value": "on"}]
    )
    assert allowed.rejected == ()
    assert _setting_row(migrated_db, tenant_id, PARSER_MODE_KEY).value == "on"
    assert (
        get_pipeline_flags(migrated_db, tenant_id).flag(PARSER_MODE_KEY).effective
        == "on"
    )

    # shadow 不受闸门限制，且允许重置（value=None 删除覆盖）
    shadowed = update_settings_with_report(
        migrated_db, tenant_id, [{"key": PARSER_MODE_KEY, "value": "shadow"}]
    )
    assert shadowed.rejected == ()
    reset = update_settings_with_report(
        migrated_db, tenant_id, [{"key": PARSER_MODE_KEY, "value": None}]
    )
    assert reset.rejected == ()
    assert _setting_row(migrated_db, tenant_id, PARSER_MODE_KEY) is None


def test_full_on_gate_also_covers_canary(migrated_db, flags_world: FlagWorld) -> None:
    """闸门关闭时，canary 与放量比例同样拒收——canary+percent=100 等于全量。"""
    tenant_id = flags_world.tenant_a
    closed = update_settings_with_report(
        migrated_db,
        tenant_id,
        [
            {"key": PARSER_MODE_KEY, "value": "canary"},
            {"key": CANARY_PERCENT_KEY, "value": 100},
            {"key": CANARY_PERCENT_KEY, "value": 5},
        ],
    )
    assert {item.reason for item in closed.rejected} == {"not_allowed"}
    assert {item.key for item in closed.rejected} == {PARSER_MODE_KEY, CANARY_PERCENT_KEY}
    assert _setting_row(migrated_db, tenant_id, PARSER_MODE_KEY) is None
    assert _setting_row(migrated_db, tenant_id, CANARY_PERCENT_KEY) is None

    # shadow / 0% 不需要闸门（最多停在影子，不产生真实生效）
    safe = update_settings_with_report(
        migrated_db,
        tenant_id,
        [
            {"key": PARSER_MODE_KEY, "value": "shadow"},
            {"key": CANARY_PERCENT_KEY, "value": 0},
        ],
    )
    assert safe.rejected == ()
    assert _setting_row(migrated_db, tenant_id, CANARY_PERCENT_KEY).value == 0.0

    # 白名单命中会跳过骰子直达 on：仍然受闸门约束（防止绕过）
    whitelisted = update_settings_with_report(
        migrated_db,
        tenant_id,
        [
            {"key": PARSER_MODE_KEY, "value": "canary"},
            {"key": TENANT_ALLOWLIST_KEY, "value": [str(tenant_id)]},
        ],
    )
    assert [item.reason for item in whitelisted.rejected] == ["not_allowed"]
    assert _setting_row(migrated_db, tenant_id, PARSER_MODE_KEY).value == "shadow"

    # 放开闸门后 canary + 100% 才允许落库（读端语义不变：白名单命中直达 on）
    _enable_full_on(migrated_db, tenant_id)
    opened = update_settings_with_report(
        migrated_db,
        tenant_id,
        [
            {"key": PARSER_MODE_KEY, "value": "canary"},
            {"key": CANARY_PERCENT_KEY, "value": 100},
        ],
    )
    assert opened.rejected == ()
    snapshot = get_pipeline_flags(migrated_db, tenant_id)
    assert snapshot.canary_percent == 100.0
    assert snapshot.flag(PARSER_MODE_KEY).effective == "on"


def test_write_side_rejects_invalid_values_for_new_pipeline_keys(
    migrated_db, flags_world: FlagWorld
) -> None:
    """E0.3 新增的标量 key：非法值显式拒收（旧 key 仍是历史语义）。"""
    tenant_id = flags_world.tenant_a
    bad = update_settings_with_report(
        migrated_db,
        tenant_id,
        [
            {"key": CANARY_PERCENT_KEY, "value": True},
            {"key": CANARY_PERCENT_KEY, "value": "abc"},
            {"key": CANARY_PERCENT_KEY, "value": 150},
            {"key": CANARY_PERCENT_KEY, "value": -1},
            {"key": KILL_SWITCH_KEY, "value": "maybe"},
            {"key": ALLOW_FULL_ON_KEY, "value": [1, 2]},
        ],
    )
    assert {item.reason for item in bad.rejected} == {"invalid_value"}
    assert {item.key for item in bad.rejected} == {
        CANARY_PERCENT_KEY,
        KILL_SWITCH_KEY,
        ALLOW_FULL_ON_KEY,
    }
    for key in (CANARY_PERCENT_KEY, KILL_SWITCH_KEY, ALLOW_FULL_ON_KEY):
        assert _setting_row(migrated_db, tenant_id, key) is None

    # 明确写法仍接受：布尔字符串、范围边界、0%
    ok = update_settings_with_report(
        migrated_db,
        tenant_id,
        [
            {"key": KILL_SWITCH_KEY, "value": "true"},
            {"key": ALLOW_FULL_ON_KEY, "value": 0},
            {"key": CANARY_PERCENT_KEY, "value": 0},
        ],
    )
    assert ok.rejected == ()
    assert _setting_row(migrated_db, tenant_id, KILL_SWITCH_KEY).value is True
    assert _setting_row(migrated_db, tenant_id, ALLOW_FULL_ON_KEY).value is False
    assert _setting_row(migrated_db, tenant_id, CANARY_PERCENT_KEY).value == 0.0

    # 越界值不影响读端 fail-closed：直写脏值仍按 0 处理
    _put_raw(migrated_db, tenant_id, CANARY_PERCENT_KEY, 150)
    assert get_pipeline_flags(migrated_db, tenant_id).canary_percent == 0.0


def test_write_side_allowlist_normalizes_and_old_kinds_unchanged(
    migrated_db, flags_world: FlagWorld
) -> None:
    tenant_id = flags_world.tenant_a
    result = update_settings_with_report(
        migrated_db,
        tenant_id,
        [
            {
                "key": TENANT_ALLOWLIST_KEY,
                "value": [str(flags_world.tenant_b).upper(), str(flags_world.tenant_a), str(flags_world.tenant_b)],
            }
        ],
    )
    assert result.rejected == ()
    stored = _setting_row(migrated_db, tenant_id, TENANT_ALLOWLIST_KEY).value
    assert stored == sorted({str(flags_world.tenant_a), str(flags_world.tenant_b)})

    # 旧 kind：非法数值静默跳过（不进 rejected），合法时按老语义清洗
    legacy = update_settings_with_report(
        migrated_db,
        tenant_id,
        [
            {"key": "review.amount_tolerance_percent", "value": "not-a-number"},
            {"key": "review.binding_promote_threshold", "value": "4"},
            {"key": "review.allow_same_day_receive_pay", "value": "是"},
        ],
    )
    assert legacy.rejected == ()
    assert _setting_row(migrated_db, tenant_id, "review.amount_tolerance_percent") is None
    assert _setting_row(
        migrated_db, tenant_id, "review.binding_promote_threshold"
    ).value == 4.0
    assert (
        _setting_row(migrated_db, tenant_id, "review.allow_same_day_receive_pay").value
        is True
    )

    # 旧 key 的数值范围不设闸门：越界值照旧原样接受（新 key 才拒收）
    legacy_range = update_settings_with_report(
        migrated_db,
        tenant_id,
        [
            {"key": "review.amount_tolerance_percent", "value": 150},
            {"key": "llm.confidence_threshold", "value": "not-a-number"},
        ],
    )
    assert legacy_range.rejected == ()
    assert (
        _setting_row(migrated_db, tenant_id, "review.amount_tolerance_percent").value
        == 150.0
    )
    assert _setting_row(migrated_db, tenant_id, "llm.confidence_threshold") is None

    # 旧入口签名/返回值不变
    settings_list = update_settings(
        migrated_db, tenant_id, [{"key": PARSER_MODE_KEY, "value": "shadow"}]
    )
    assert isinstance(settings_list, list)
    assert any(item["key"] == PARSER_MODE_KEY for item in settings_list)


# ---------------------------------------------------------------- 21) API 契约


def test_settings_api_exposes_twenty_four_experimental_keys(client, admin_auth) -> None:
    from conftest import authenticate

    headers = authenticate(client, admin_auth)
    payload = client.get("/api/settings", headers=headers).json()
    settings = payload["settings"]
    grouped = [item for item in settings if item["group"] == "实验特性"]
    assert len(grouped) == 24
    assert {item["key"] for item in grouped} == set(PIPELINE_FLAG_KEYS)

    mode_items = [item for item in grouped if item["kind"] == "mode"]
    assert {item["key"] for item in mode_items} == set(MODE_KEYS)
    for item in mode_items:
        assert [option["value"] for option in item["options"]] == list(MODE_VALUES)
        assert all(option["label"] and option["hint"] for option in item["options"])
        assert item["risk"] == "high"
        assert item["retire_condition"]
        assert item["scope_allowlist_key"] == f"{item['key']}.rule_set_allowlist"
        assert item["value"] == "off"

    list_items = [item for item in grouped if item["kind"] == "list"]
    assert {item["item_kind"] for item in list_items} == {"tenant_id", "rule_set_id"}
    assert all(item["value"] == [] for item in list_items)
    assert all(item["empty_means"] for item in list_items)

    by_key = {item["key"]: item for item in settings}
    assert by_key["llm.confidence_threshold"]["min"] == 0
    assert by_key["llm.confidence_threshold"]["max"] == 1
    assert by_key["llm.confidence_threshold"]["step"] == 0.05
    assert by_key["review.amount_tolerance_percent"]["max"] == 100
    assert by_key["review.amount_tolerance_percent"]["unit"] == "%"
    assert by_key["review.binding_promote_threshold"]["min"] == 1
    assert by_key["review.binding_promote_threshold"]["max"] == 100
    # 旧 key 行为不变：kind 仍是原有三类
    assert by_key["ocr.image.system"]["kind"] == "text"
    assert by_key["review.allow_same_day_receive_pay"]["kind"] == "boolean"


def test_settings_api_rejects_invalid_mode_and_keeps_original(
    client, migrated_db, admin_auth
) -> None:
    from conftest import authenticate

    headers = authenticate(client, admin_auth)
    response = client.put(
        "/api/settings",
        json={"items": [{"key": PARSER_MODE_KEY, "value": "banana"}]},
        headers=headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert [item["reason"] for item in body["rejected"]] == ["invalid_value"]
    assert body["rejected"][0]["key"] == PARSER_MODE_KEY
    assert body["rejected"][0]["value_preview"]

    settings = {
        item["key"]: item
        for item in client.get("/api/settings", headers=headers).json()["settings"]
    }
    assert settings[PARSER_MODE_KEY]["value"] == "off"
    assert settings[PARSER_MODE_KEY]["is_default"] is True
    assert settings[PARSER_MODE_KEY]["kind"] == "mode"
    # 未落库：租户仍全 off
    assert _setting_row(migrated_db, admin_auth.tenant_id, PARSER_MODE_KEY) is None
    assert (
        get_pipeline_flags(migrated_db, admin_auth.tenant_id)
        .flag(PARSER_MODE_KEY)
        .effective
        == "off"
    )

    rejected_on = client.put(
        "/api/settings",
        json={"items": [{"key": PARSER_MODE_KEY, "value": "on"}]},
        headers=headers,
    ).json()["rejected"]
    assert [item["reason"] for item in rejected_on] == ["not_allowed"]

    # 合法 shadow 可通过 API 落库
    ok = client.put(
        "/api/settings",
        json={"items": [{"key": PARSER_MODE_KEY, "value": "shadow"}]},
        headers=headers,
    ).json()
    assert ok["rejected"] == []
    updated = {item["key"]: item for item in ok["settings"]}[PARSER_MODE_KEY]
    assert updated["value"] == "shadow" and updated["is_default"] is False


# ---------------------------------------------------------------- 22) E0.1 集成


def test_capture_feature_flags_snapshot_uses_provider_values(
    migrated_db, flags_world: FlagWorld
) -> None:
    metrics.register_feature_flags_provider(None)  # 清掉其他用例可能留下的 provider
    update_settings(
        migrated_db,
        flags_world.tenant_a,
        [{"key": PARSER_MODE_KEY, "value": "shadow"}],
    )

    snapshot = metrics.capture_feature_flags_snapshot(migrated_db, flags_world.tenant_a)
    assert snapshot["source"] == "provider"
    assert snapshot["schema"] == 1
    assert set(snapshot["flags"]) == set(metrics.DEFAULT_PIPELINE_FLAGS)
    # 两个模块的 10 个 key 必须一致，否则 E0.1 快照会静默漏掉新开关
    assert set(metrics.DEFAULT_PIPELINE_FLAGS) == set(MODE_KEYS)
    assert snapshot["flags"][PARSER_MODE_KEY] == "shadow"
    assert snapshot["flags"][LIFECYCLE_MODE_KEY] == "off"
    json.dumps(snapshot)

    # 没有租户上下文时回落 no_db 全 off，绝不抛
    anonymous = metrics.capture_feature_flags_snapshot(None, None)
    assert anonymous["source"] == "provider"
    assert set(anonymous["flags"].values()) == {"off"}


# ---------------------------------------------------------------- 24) 任务启动快照


def _stored_review_task(migrated_db, task_id):
    migrated_db.expire_all()
    return migrated_db.execute(
        select(ReviewTask).where(ReviewTask.id == task_id)
    ).scalar_one()


def _stored_ocr_task(migrated_db, task_id):
    from app.models import OcrTask

    migrated_db.expire_all()
    return migrated_db.execute(
        select(OcrTask).where(OcrTask.id == task_id)
    ).scalar_one()


def test_review_task_captures_flags_snapshot(
    migrated_db, flags_world: FlagWorld, monkeypatch
) -> None:
    """审查任务：线程启动前取一次快照，随任务行一起落库（E0.3 退出标准）。"""
    from app.services import review_service

    _put_raw(migrated_db, flags_world.tenant_a, PARSER_MODE_KEY, "shadow")
    done = threading.Event()

    # 只替换线程体：任务创建（含快照捕获）走真实代码，线程内不碰 DB，避免泄漏连接
    def fake_thread(session_factory, tenant_id, task_id, contract_id, snapshot_id):
        done.set()

    monkeypatch.setattr(review_service, "_run_review_thread", fake_thread)
    task = review_service.start_review(
        migrated_db,
        flags_world.tenant_a,
        uuid4(),
        flags_world.contract_a,
        correlation_id="flags-review-1",
        # 本用例只验证快照捕获，不构造发布版本；显式走历史兼容读径。
        force_legacy=True,
    )
    assert done.wait(5)

    stored = _stored_review_task(migrated_db, task.id)
    snapshot = stored.feature_flags_snapshot
    # 与导入链路同一份 E0.1 契约：{schema, source, captured_at, flags:{key: effective}}
    assert snapshot["source"] == "provider"
    assert snapshot["flags"][PARSER_MODE_KEY] == "shadow"
    assert set(snapshot["flags"]) == set(MODE_KEYS)
    assert stored.pipeline_version
    assert stored.pipeline_version == metrics.resolve_pipeline_version("review")


def test_ocr_task_captures_flags_snapshot(
    migrated_db, flags_world: FlagWorld, monkeypatch
) -> None:
    """OCR 任务：同样在请求会话内、线程启动前取快照（单文档与合同批量两条入口）。"""
    from app.services import ocr_task_service

    _put_raw(migrated_db, flags_world.tenant_a, PARSER_MODE_KEY, "shadow")
    done = threading.Event()

    # 只替换线程体：两个入口各自启动线程，线程内不碰 DB
    def fake_thread(*args, **kwargs):
        done.set()

    monkeypatch.setattr(ocr_task_service, "_run_single_doc", fake_thread)
    monkeypatch.setattr(ocr_task_service, "_run_batch", fake_thread)
    task = ocr_task_service.start_ocr_for_doc(
        migrated_db,
        flags_world.tenant_a,
        flags_world.rule_set_a,
        flags_world.document_a,
        correlation_id="flags-ocr-1",
    )
    assert done.wait(5)

    stored = _stored_ocr_task(migrated_db, task.id)
    snapshot = stored.feature_flags_snapshot
    assert snapshot["source"] == "provider"
    assert snapshot["flags"][PARSER_MODE_KEY] == "shadow"
    assert set(snapshot["flags"]) == set(MODE_KEYS)
    assert stored.pipeline_version
    assert stored.pipeline_version == metrics.resolve_pipeline_version("ocr")

    # 合同批量入口同样在启动时取快照
    batch_done = threading.Event()

    def fake_batch(*args, **kwargs):
        batch_done.set()

    monkeypatch.setattr(ocr_task_service, "_run_batch", fake_batch)
    batch_task = ocr_task_service.start_ocr_for_contract(
        migrated_db,
        flags_world.tenant_a,
        flags_world.rule_set_a,
        flags_world.contract_a,
        correlation_id="flags-ocr-2",
    )
    assert batch_done.wait(5)
    batch_stored = _stored_ocr_task(migrated_db, batch_task.id)
    assert batch_stored.feature_flags_snapshot["flags"][PARSER_MODE_KEY] == "shadow"
    assert batch_stored.pipeline_version == metrics.resolve_pipeline_version("ocr")


def test_graph_build_state_captures_flags_snapshot(
    migrated_db, flags_world: FlagWorld, monkeypatch
) -> None:
    """图谱链路没有 DB 行：快照放进内存状态，且不得出现在 to_dict() 里。"""
    from app.services import graph_build_progress

    _put_raw(migrated_db, flags_world.tenant_a, PARSER_MODE_KEY, "shadow")
    done = threading.Event()
    seen: dict = {}

    # 只替换线程体，并记录线程入口拿到的启动上下文（快照必须作为参数传进来）
    def fake_thread(
        task_id,
        tenant_id,
        rule_set_id,
        operator,
        auto_confirm_all,
        correlation_id=None,
        pipeline_version=None,
        feature_flags_snapshot=None,
    ):
        seen["pipeline_version"] = pipeline_version
        seen["feature_flags_snapshot"] = feature_flags_snapshot
        done.set()

    monkeypatch.setattr(graph_build_progress, "_run_async_build", fake_thread)
    task_id = graph_build_progress.start_async_build(
        tenant_id=flags_world.tenant_a,
        user_id=uuid4(),
        rule_set_id=str(flags_world.rule_set_a),
        correlation_id="flags-graph-1",
        db=migrated_db,
    )
    assert done.wait(5)

    state = graph_build_progress.get_build_task(task_id, flags_world.tenant_a)
    assert state is not None
    assert state.feature_flags_snapshot["source"] == "provider"
    assert state.feature_flags_snapshot["flags"][PARSER_MODE_KEY] == "shadow"
    assert set(state.feature_flags_snapshot["flags"]) == set(MODE_KEYS)
    assert state.pipeline_version == metrics.resolve_pipeline_version("graph")
    # 线程入口确实拿到了启动上下文（不是线程内再读设置）
    assert seen["pipeline_version"] == state.pipeline_version
    assert seen["feature_flags_snapshot"]["flags"][PARSER_MODE_KEY] == "shadow"
    # 兼容约束：新字段不进 to_dict()（对外 API 输出键不能变）
    payload = state.to_dict()
    assert "feature_flags_snapshot" not in payload
    assert "pipeline_version" not in payload
    assert "correlation_id" not in payload


def test_task_creation_survives_snapshot_failure(
    migrated_db, flags_world: FlagWorld, monkeypatch
) -> None:
    """快照捕获失败：任务仍创建成功，回落 {} + legacy-v1，只 warning。"""
    from app.services import graph_build_progress, ocr_task_service, review_service

    # Task E3.3：``capture_feature_flags_snapshot`` 新增了 keyword-only 参数
    # （``rule_set_id`` / ``snapshot``），注入桩必须按同一形状接收，否则测的是
    # TypeError 而不是"快照函数抛错"这条契约。
    def boom(db, tenant_id, **kwargs):
        raise RuntimeError("settings read exploded")

    monkeypatch.setattr(metrics, "capture_feature_flags_snapshot", boom)

    review_done = threading.Event()
    monkeypatch.setattr(
        review_service, "_run_review_thread", lambda *a, **k: review_done.set()
    )
    review_task = review_service.start_review(
        migrated_db,
        flags_world.tenant_a,
        uuid4(),
        flags_world.contract_a,
        force_legacy=True,
    )
    assert review_done.wait(5)
    stored_review = _stored_review_task(migrated_db, review_task.id)
    assert stored_review.feature_flags_snapshot == {}
    assert stored_review.pipeline_version == "legacy-v1"

    ocr_done = threading.Event()
    monkeypatch.setattr(
        ocr_task_service, "_run_single_doc", lambda *a, **k: ocr_done.set()
    )
    ocr_task = ocr_task_service.start_ocr_for_doc(
        migrated_db,
        flags_world.tenant_a,
        flags_world.rule_set_a,
        flags_world.document_a,
    )
    assert ocr_done.wait(5)
    stored_ocr = _stored_ocr_task(migrated_db, ocr_task.id)
    assert stored_ocr.feature_flags_snapshot == {}
    assert stored_ocr.pipeline_version == "legacy-v1"

    graph_done = threading.Event()
    monkeypatch.setattr(
        graph_build_progress, "_run_async_build", lambda *a, **k: graph_done.set()
    )
    task_id = graph_build_progress.start_async_build(
        tenant_id=flags_world.tenant_a,
        user_id=uuid4(),
        rule_set_id=str(flags_world.rule_set_a),
        db=migrated_db,
    )
    assert graph_done.wait(5)
    state = graph_build_progress.get_build_task(task_id, flags_world.tenant_a)
    assert state is not None
    assert state.feature_flags_snapshot == {}
    assert state.pipeline_version == "legacy-v1"


def test_import_task_resolves_pipeline_version_from_provider(
    migrated_db, flags_world: FlagWorld
) -> None:
    """导入链路同样取当前流水线版本；显式传入优先，无 provider 时恒为 legacy-v1。"""
    from app.services import rule_import_task

    task_kwargs = dict(
        rule_set_id=str(flags_world.rule_set_a),
        tenant_id=flags_world.tenant_a,
        user_id=uuid4(),
        file_name="规则清单.xlsx",
    )
    assert (
        rule_import_task.create_task(**task_kwargs).pipeline_version == "legacy-v1"
    )

    metrics.register_pipeline_version_provider(lambda stage: "v2-preview")
    try:
        from_provider = rule_import_task.create_task(**task_kwargs)
        assert from_provider.pipeline_version == "v2-preview"
        explicit = rule_import_task.create_task(
            **task_kwargs, pipeline_version="legacy-v1"
        )
        assert explicit.pipeline_version == "legacy-v1"
    finally:
        metrics.register_pipeline_version_provider(None)

    assert rule_import_task.create_task(**task_kwargs).pipeline_version == "legacy-v1"


# ---------------------------------------------------------------- 23) 守卫


def test_snapshot_raw_value_is_decoupled_from_callers(
    migrated_db, flags_world: FlagWorld
) -> None:
    """脏数据（JSONB list/dict）不得让"不可变"快照被外部改写穿透。"""
    _put_raw(migrated_db, flags_world.tenant_a, PARSER_MODE_KEY, ["shadow"])
    snapshot = get_pipeline_flags(migrated_db, flags_world.tenant_a)
    # 快照内部是冻结形态（tuple），JSON 形态由 to_json() 给出
    assert snapshot.flag(PARSER_MODE_KEY).raw_value == ("shadow",)

    exported = snapshot.to_json()
    exported["flags"][PARSER_MODE_KEY]["raw_value"].append("junk")
    assert exported["flags"][PARSER_MODE_KEY]["raw_value"] == ["shadow", "junk"]
    # 改动导出副本不影响快照本体：再导一次仍是原值
    assert snapshot.to_json()["flags"][PARSER_MODE_KEY]["raw_value"] == ["shadow"]
    assert snapshot.flag(PARSER_MODE_KEY).raw_value == ("shadow",)

    # 反向：冻结值不可就地修改（改了会抛错，而不是静默污染快照）
    with pytest.raises(AttributeError):
        snapshot.flag(PARSER_MODE_KEY).raw_value.append("junk")  # type: ignore[union-attr]
    assert snapshot.to_json()["flags"][PARSER_MODE_KEY]["raw_value"] == ["shadow"]
    assert snapshot.flag(PARSER_MODE_KEY).reason == "FLAGS_INVALID_MODE_VALUE"

    # dict 脏值同样冻结、同样不穿透
    _put_raw(migrated_db, flags_world.tenant_a, LIFECYCLE_MODE_KEY, {"mode": "on"})
    dict_snapshot = get_pipeline_flags(migrated_db, flags_world.tenant_a)
    assert dict(dict_snapshot.flag(LIFECYCLE_MODE_KEY).raw_value) == {"mode": "on"}
    dict_export = dict_snapshot.to_json()
    dict_export["flags"][LIFECYCLE_MODE_KEY]["raw_value"]["mode"] = "tampered"
    assert dict_snapshot.to_json()["flags"][LIFECYCLE_MODE_KEY]["raw_value"] == {
        "mode": "on"
    }


def test_feature_flags_snapshot_source_labels_are_consistent() -> None:
    """provider 返回空 payload 时，嵌套/扁平两种形态必须打同一个 source 标签。"""
    metrics.register_feature_flags_provider(None)
    for empty_payload in ({"flags": {}}, {}):
        metrics.register_feature_flags_provider(lambda db, tenant_id: dict(empty_payload))
        try:
            snapshot = metrics.capture_feature_flags_snapshot(None, None)
        finally:
            metrics.register_feature_flags_provider(None)
        assert snapshot["source"] == "defaults", empty_payload
        assert set(snapshot["flags"].values()) == {"off"}


def _mode_key_literal_reads(source: str, filename: str = "<inline>") -> list[str]:
    """AST 扫描：找出把 MODE_KEYS 字面量直接喂给 ``get_setting(...)`` 的调用。

    比正则可靠：嵌套括号（``get_setting(db, str(tenant_id), KEY)``）不会漏检，
    模块级常量（``PARSER_MODE = "rules.parser_v2_mode"``）也会被识别。
    约定："被调函数名以 get_setting 结尾，且第 3 个实参是 mode key 字面量/常量"。
    """
    tree = ast.parse(source, filename=filename)
    aliases: dict[str, str] = {}
    for node in tree.body:
        target = value = None
        if isinstance(node, ast.Assign):
            value, targets = node.value, node.targets
        elif isinstance(node, ast.AnnAssign):
            value, targets = node.value, [node.target]
        else:
            continue
        if (
            isinstance(value, ast.Constant)
            and isinstance(value.value, str)
            and value.value in MODE_KEYS
        ):
            for item in targets:
                if isinstance(item, ast.Name):
                    aliases[item.id] = value.value

    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or len(node.args) < 3:
            continue
        func = node.func
        name = (
            func.attr
            if isinstance(func, ast.Attribute)
            else func.id
            if isinstance(func, ast.Name)
            else None
        )
        if not name or not name.endswith("get_setting"):
            continue
        third = node.args[2]
        if isinstance(third, ast.Constant) and third.value in MODE_KEYS:
            offenders.append(f"{filename}:{node.lineno} -> {third.value}")
        elif isinstance(third, ast.Name) and third.id in aliases:
            offenders.append(f"{filename}:{node.lineno} -> {aliases[third.id]}")
    return offenders


def test_no_direct_mode_reads_outside_settings_service() -> None:
    """运行中不得绕过快照直读开关，否则会出现"跑一半换配置"的漂移。"""
    app_dir = Path(__file__).resolve().parents[1] / "backend" / "app"
    allowed = {"settings_service.py", "refactor_metrics.py"}
    offenders: list[str] = []
    for path in sorted(app_dir.rglob("*.py")):
        if path.name in allowed:
            continue
        offenders.extend(
            _mode_key_literal_reads(
                path.read_text(encoding="utf-8"), str(path.relative_to(app_dir))
            )
        )
    assert offenders == []


def test_guard_detects_nested_and_aliased_reads() -> None:
    """反向验证：守卫不是恒真（嵌套括号 / 模块级常量 / 属性调用都要被抓到）。"""
    assert _mode_key_literal_reads(
        'def f(db, tenant_id):\n    return get_setting(db, str(tenant_id), "rules.parser_v2_mode")\n'
    )
    assert _mode_key_literal_reads(
        'import app.settings_service as svc\nsvc.get_setting(db, tenant_id, "rules.parser_v2_mode")\n'
    )
    assert _mode_key_literal_reads(
        'PARSER_MODE = "rules.parser_v2_mode"\nget_setting(db, tenant_id, PARSER_MODE)\n'
    )
    # 合法写法不能被误报
    assert _mode_key_literal_reads(
        'get_setting(db, tenant_id, "review.amount_tolerance_percent")\n'
    ) == []
    assert _mode_key_literal_reads("get_all_settings(db, tenant_id)\n") == []
    assert _mode_key_literal_reads("get_setting(db, tenant_id)\n") == []
    # 击败旧正则的写法：第 3 个实参是常量，但第 2 个实参带嵌套括号
    nested = (
        "get_setting(db, str(uuid.UUID(str(tenant_id))), "
        "'rules.parser_v2_mode')\n"
    )
    assert not re.search(r"get_setting\s*\([^)]*[\"']rules\.parser_v2_mode[\"']", nested)
    assert _mode_key_literal_reads(nested)
    assert settings_service.get_pipeline_flags is not None
