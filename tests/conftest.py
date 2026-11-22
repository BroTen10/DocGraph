import os
import sys
from collections.abc import Generator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from uuid import UUID, uuid4

import pytest


_TEST_DSN = os.environ.get("TEST_DATABASE_URL", "")
_DATABASE_NAME = urlparse(_TEST_DSN).path.lstrip("/")
if not _DATABASE_NAME.endswith("_test"):
    pytest.exit(
        "TEST_DATABASE_URL 必须指向以 _test 结尾的独立数据库",
        returncode=2,
    )

os.environ["DATABASE_URL"] = _TEST_DSN
os.environ["APP_DEBUG"] = "true"
os.environ["APP_SECRET_KEY"] = "test-only-secret-key-" + "x" * 48
os.environ["SESSION_COOKIE_SECURE"] = "false"
os.environ["EMAIL_BACKEND"] = "outbox"
_BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(_BACKEND_DIR))
os.chdir(_BACKEND_DIR)

from db_safety import require_test_database  # noqa: E402  (tests/ 在 pytest 的 sys.path 上)
from neo4j_fakes import forbid_real_neo4j  # noqa: E402  (同上)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---- live 用例门禁（E0.2）：显式 --live + 能力门，未就绪一律 SKIP ----
def pytest_addoption(parser) -> None:
    parser.addoption(
        "--live",
        action="store_true",
        default=False,
        help="运行需要真实 LLM/VLM 的 live 用例（默认关闭；能力未就绪时仍会 SKIP）",
    )
    parser.addoption(
        "--neo4j",
        action="store_true",
        default=False,
        help=(
            "运行需要真实 Neo4j 的 L3 用例（@pytest.mark.neo4j；默认关闭）。"
            "开启后仍必须过 require_neo4j_test_namespace() 命名空间闸门"
        ),
    )


def pytest_collection_modifyitems(config, items) -> None:
    if not config.getoption("--neo4j", False):
        skip_neo4j = pytest.mark.skip(
            reason="L3（真 Neo4j）用例默认跳过：需显式 --neo4j 才执行"
        )
        for item in items:
            if "neo4j" in item.keywords or "graph_real" in item.keywords:
                item.add_marker(skip_neo4j)
    if config.getoption("--live", False):
        return
    skip_live = pytest.mark.skip(reason="live 用例默认跳过：需显式 --live 才执行真实模型调用")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)


@pytest.fixture(autouse=True)
def _forbid_real_neo4j(request, monkeypatch):
    """R5 止血（第一道）：把 ``app.*`` 里所有 ``get_neo4j_client`` 绑定换成抛错桩。

    背景：E3.1 的端点用例用真 ``TestClient(app)`` 打真发布路由，post-commit 投影
    连上**开发 Neo4j**，两次跑测留下 39 个 ``rule_set_version:…`` 孤儿图
    （734 个 ``:RuleEntity``）。这与"独立脚本误连开发库执行 DROP SCHEMA"同类。

    需要真库的用例必须显式 ``@pytest.mark.neo4j``（默认仍 skip，``--neo4j`` 才跑），
    并在写库前调 ``neo4j_fakes.require_neo4j_test_namespace(graph_id)``。
    """

    if request.node.get_closest_marker("neo4j") or request.node.get_closest_marker(
        "graph_real"
    ):
        return
    forbid_real_neo4j(monkeypatch)


def pytest_collection_finish(session) -> None:
    """R5 止血（第二道，覆盖 module 级夹具与 app 启动）：封死驱动工厂本身。

    第一道闸门是**每用例**的（monkeypatch），而 module 级夹具（如 TestClient 的
    ``api_client``）会在**第一个用例的 autouse 夹具之前**建立——``app.main`` 的 lifespan
    会调 ``backfill_graph_tenant_ownership`` 取真客户端。所以这里在收集完成（所有
    ``app.*`` 模块已导入、任何夹具尚未执行）时把 ``neo4j.GraphDatabase.driver``
    也换成抛错桩：无论走哪条 import 路径都建不出真连接。
    """

    if session.config.getoption("--neo4j", False):
        return
    import neo4j

    def _forbidden_driver(*args, **kwargs):
        from neo4j_fakes import RealNeo4jForbidden

        raise RealNeo4jForbidden("GraphDatabase.driver")

    neo4j.GraphDatabase.driver = _forbidden_driver
    neo4j.GraphDatabase.bolt_driver = _forbidden_driver


@pytest.fixture
def initialized_database() -> None:
    from app import models  # noqa: F401
    from sqlalchemy import text

    from app.database import engine, init_db

    # 重建 schema 是 DDL：必须先丢弃连接池中的旧连接。
    # 否则池中仍持有 DROP 之前元数据快照的连接会被 create_all 的"表已存在"检查复用，
    # 建表被整体跳过，表现为后续迁移报 relation "..." does not exist。
    # 安全闸门（与独立脚本入口共用，见 tests/db_safety.py）：库名不以 _test 结尾一律拒绝重建。
    require_test_database(engine)
    engine.dispose()
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()
    init_db()


@pytest.fixture
def migrated_db(initialized_database) -> Generator:
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        yield db
    finally:
        db.rollback()
        db.close()


@pytest.fixture(autouse=True)
def reset_rate_limits():
    from app.auth.rate_limit import reset_limiters

    reset_limiters()
    yield
    reset_limiters()


@pytest.fixture
def db(initialized_database) -> Generator:
    from app.database import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


@pytest.fixture
def default_tenant_id(initialized_database):
    from sqlalchemy import select

    from app.database import SessionLocal
    from app.models import Tenant

    with SessionLocal() as session:
        return session.execute(
            select(Tenant.id).where(Tenant.code == "default")
        ).scalar_one()


@pytest.fixture
def tenant_session(default_tenant_id) -> Generator:
    from app.database import SessionLocal, bind_tenant

    session = SessionLocal()
    bind_tenant(session, default_tenant_id)
    try:
        yield session
    finally:
        session.rollback()
        session.close()


@pytest.fixture
def client(initialized_database) -> Generator:
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


@dataclass(frozen=True)
class AuthFixture:
    session_token: str
    csrf_token: str
    user_id: UUID
    tenant_id: UUID | None
    membership_id: UUID | None
    email: str


def authenticate(client, auth: AuthFixture) -> dict[str, str]:
    client.cookies.clear()
    client.cookies.set("docgraph_session", auth.session_token)
    return {"X-CSRF-Token": auth.csrf_token}


@pytest.fixture
def make_auth_fixture(migrated_db):
    from app.auth.security import hash_password, new_token
    from app.auth.session_tokens import session_token_hash
    from app.models import AuthSession, TenantMembership, UserAccount

    def factory(tenant_id, role, email, membership=None):
        phone_suffix = uuid4().int % 100_000_000
        user = UserAccount(
            name=f"{role}测试用户",
            email_normalized=email,
            phone_e164=f"+86138{phone_suffix:08d}",
            password_hash=hash_password("DocGraph2026"),
            email_verified_at=_utcnow(),
        )
        migrated_db.add(user)
        migrated_db.flush()
        if membership is None:
            membership = TenantMembership(
                tenant_id=tenant_id,
                user_id=user.id,
                role=role,
                status="active",
            )
            migrated_db.add(membership)
            migrated_db.flush()
        raw_session, _ = new_token()
        raw_csrf, csrf_hash = new_token()
        migrated_db.add(
            AuthSession(
                user_id=user.id,
                tenant_id=tenant_id,
                token_hash=session_token_hash(raw_session),
                csrf_hash=csrf_hash,
                expires_at=_utcnow() + timedelta(hours=12),
                idle_expires_at=_utcnow() + timedelta(hours=2),
            )
        )
        migrated_db.commit()
        return AuthFixture(
            session_token=raw_session,
            csrf_token=raw_csrf,
            user_id=user.id,
            tenant_id=tenant_id,
            membership_id=membership.id,
            email=email,
        )

    return factory


@pytest.fixture
def two_tenants(migrated_db):
    from app.models import Tenant

    tenant_a = Tenant(name="租户 A", status="active")
    tenant_b = Tenant(name="租户 B", status="active")
    migrated_db.add_all([tenant_a, tenant_b])
    migrated_db.commit()
    return tenant_a, tenant_b


@pytest.fixture
def admin_auth(two_tenants, make_auth_fixture):
    return make_auth_fixture(two_tenants[0].id, "tenant_admin", "admin-a@example.com")


@pytest.fixture
def admin_b(two_tenants, make_auth_fixture):
    return make_auth_fixture(two_tenants[1].id, "tenant_admin", "admin-b@example.com")


@pytest.fixture
def reviewer_auth(two_tenants, make_auth_fixture):
    return make_auth_fixture(two_tenants[0].id, "reviewer", "reviewer-a@example.com")


@pytest.fixture
def viewer_auth(two_tenants, make_auth_fixture):
    return make_auth_fixture(two_tenants[0].id, "viewer", "viewer-a@example.com")


@pytest.fixture
def active_tenant_user(migrated_db):
    from app.auth.security import hash_password
    from app.models import Tenant, TenantMembership, UserAccount

    tenant = Tenant(name="登录测试租户", status="active")
    user = UserAccount(
        name="登录管理员",
        email_normalized="admin@example.com",
        phone_e164="+8613600136000",
        password_hash=hash_password("DocGraph2026"),
        email_verified_at=_utcnow(),
    )
    migrated_db.add_all([tenant, user])
    migrated_db.flush()
    migrated_db.add(
        TenantMembership(
            tenant_id=tenant.id,
            user_id=user.id,
            role="tenant_admin",
            status="active",
        )
    )
    migrated_db.commit()
    return user


@pytest.fixture
def platform_auth(migrated_db):
    from app.auth.security import hash_password, new_token
    from app.auth.session_tokens import session_token_hash
    from app.models import AuthSession, UserAccount

    user = UserAccount(
        name="平台管理员",
        email_normalized="platform@example.com",
        phone_e164="+8613700137000",
        password_hash=hash_password("DocGraph2026"),
        email_verified_at=_utcnow(),
        is_platform_admin=True,
    )
    migrated_db.add(user)
    migrated_db.flush()
    raw_session, _ = new_token()
    raw_csrf, csrf_hash = new_token()
    migrated_db.add(
        AuthSession(
            user_id=user.id,
            tenant_id=None,
            token_hash=session_token_hash(raw_session),
            csrf_hash=csrf_hash,
            expires_at=_utcnow() + timedelta(hours=12),
            idle_expires_at=_utcnow() + timedelta(hours=2),
        )
    )
    migrated_db.commit()
    return AuthFixture(
        session_token=raw_session,
        csrf_token=raw_csrf,
        user_id=user.id,
        tenant_id=None,
        membership_id=None,
        email="platform@example.com",
    )
