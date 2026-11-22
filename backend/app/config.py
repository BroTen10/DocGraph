"""统一配置管理：从 .env 文件加载，所有 API key 通过环境变量注入，不硬编码。"""

from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .origin_utils import normalize_origin


class Settings(BaseSettings):
    """应用配置。所有敏感字段（API key、DB 密码）从环境变量读取。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # 应用
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    app_debug: bool = True
    app_secret_key: str = ""
    api_docs_enabled: bool = False
    session_cookie_secure: bool = True
    session_idle_minutes: int = Field(default=120, ge=5, le=1440)
    session_absolute_hours: int = Field(default=12, ge=1, le=168)
    upload_root: str = "./uploads"
    max_file_size_mb: int = 50
    # CORS 白名单（逗号分隔的前端地址）。生产收紧为明确来源，不再允许 *；
    # 同源部署（前端由后端静态托管）时留空即可，无需跨域。
    cors_origins_raw: str = "http://localhost:5173,http://127.0.0.1:5173,http://localhost:3000,http://localhost:8800"

    # 额外放行的写请求来源（逗号分隔，scheme://host[:port]），与
    # PUBLIC_BASE_URL 同时生效。用于多入口，或暂未启用 TLS、需要通过
    # http://IP:端口 访问的过渡期；正式启用 HTTPS 后应清空。
    csrf_allowed_origins: str = ""

    # 无 TLS 过渡开关：显式允许生产配置使用 HTTP 入口并关闭 Secure Cookie。
    # 默认 false；仅供内网/临时部署，公网正式环境必须保持 false。
    allow_insecure_http: bool = False

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.cors_origins_raw.split(",") if o.strip()]

    @property
    def csrf_origin_allowlist(self) -> list[str]:
        """归一化、去重后的额外写请求来源白名单。"""
        normalized = (
            normalize_origin(item)
            for item in self.csrf_allowed_origins.split(",")
        )
        return list(dict.fromkeys(origin for origin in normalized if origin))

    # 启动时是否重建数据库（DROP SCHEMA + 清空 Neo4j）。
    # 默认 False：仅幂等 create_all，不丢数据。
    # 仅在 schema 破坏性变更或需要干净环境时临时置 True。
    db_reset_on_startup: bool = False

    # Postgres
    database_url: str | None = None
    pg_host: str = "localhost"
    pg_port: int = 5432
    pg_db: str = "doc_review"
    pg_user: str = "postgres"
    pg_password: str = "postgres"

    # Neo4j
    neo4j_uri: str = "bolt://localhost:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: str = "neo4jpassword"
    #: 连接超时（秒）。Neo4j 驱动默认 30s：影子投影 / 读侧回退都不能被"连不上"拖死
    #: （E3.2 / Q9 裁决的缓解项：每次发布多一次连接尝试，必须快速失败）。
    neo4j_connection_timeout: float = 2.0

    # LLM（标普云 hub，OpenAI 兼容；模型由 hub 侧聚合，deepseek 系列走 Anthropic 语义）
    llm_api_key: str = ""
    llm_base_url: str = "https://hub.biaopu.cloud/v1"
    llm_model_name: str = "deepseek-v4.1-flash"
    llm_confidence_threshold: float = 0.9

    # OCR（多模态，OpenAI 兼容端点；与 LLM 同源）
    # OCR_API_KEY 留空时自动复用 LLM_API_KEY。
    ocr_api_key: str = ""
    ocr_base_url: str = "https://hub.biaopu.cloud/v1"
    ocr_model_name: str = "deepseek-v4.1-flash"

    # 审查容差默认值
    allow_same_day_receive_pay: bool = True
    amount_tolerance_percent: float = 5.0
    weight_tolerance_kg: float = 0.5

    # 邮件与对外链接
    email_backend: str = "smtp"
    public_base_url: str = "http://localhost:5173"
    mail_from: str = "no-reply@localhost"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    # 465 等隐式 SSL 端口需要整连接加密（SMTPS），与 587 的 STARTTLS 互斥
    smtp_use_ssl: bool = False
    trust_proxy_headers: bool = False

    @field_validator("upload_root")
    @classmethod
    def _abs_upload_root(cls, v: str) -> str:
        return str(Path(v).resolve())

    @field_validator("csrf_allowed_origins")
    @classmethod
    def _validate_csrf_origins(cls, v: str) -> str:
        for item in v.split(","):
            item = item.strip()
            if item and normalize_origin(item) is None:
                raise ValueError(
                    f"CSRF_ALLOWED_ORIGINS 含非法来源 {item!r}，"
                    "应为 scheme://host[:port]"
                )
        return v

    @model_validator(mode="after")
    def _validate_security(self):
        if not self.app_debug and len(self.app_secret_key) < 32:
            raise ValueError("生产环境 APP_SECRET_KEY 至少 32 个字符")
        if not self.app_debug and self.app_secret_key.lower() in {
            "change-me",
            "changeme",
            "replace-me",
            "your-secret-key",
        }:
            raise ValueError("生产环境 APP_SECRET_KEY 不能使用示例值")
        if not self.app_debug and not self.allow_insecure_http:
            if not self.session_cookie_secure:
                raise ValueError("生产环境必须启用 Secure Cookie")
            if not self.public_base_url.startswith("https://"):
                raise ValueError("生产环境 PUBLIC_BASE_URL 必须使用 HTTPS")
        if not self.app_debug and self.allow_insecure_http:
            if not self.public_base_url.startswith(("http://", "https://")):
                raise ValueError("PUBLIC_BASE_URL 必须是 http(s) 地址")
            if (
                self.public_base_url.startswith("http://")
                and self.session_cookie_secure
            ):
                raise ValueError(
                    "PUBLIC_BASE_URL 为 HTTP 时必须设置 "
                    "SESSION_COOKIE_SECURE=false，否则浏览器不会保存登录会话"
                )
        if not self.app_debug and self.email_backend != "smtp":
            raise ValueError("生产环境 EMAIL_BACKEND 必须为 smtp")
        if (
            not self.app_debug
            and self.email_backend == "smtp"
            and not self.smtp_host.strip()
        ):
            raise ValueError("EMAIL_BACKEND=smtp 时必须配置 SMTP_HOST")
        return self

    @property
    def sqlalchemy_url(self) -> str:
        return self.database_url or self.pg_dsn

    @property
    def pg_dsn(self) -> str:
        return (
            f"postgresql+psycopg2://{self.pg_user}:{self.pg_password}"
            f"@{self.pg_host}:{self.pg_port}/{self.pg_db}"
        )

    @property
    def neo4j_auth(self) -> tuple[str, str]:
        return (self.neo4j_user, self.neo4j_password)

    @property
    def effective_ocr_api_key(self) -> str:
        """OCR Key：优先使用 OCR_API_KEY，未配置时复用 DeepSeek LLM Key。"""
        return self.ocr_api_key or self.llm_api_key

    def ensure_upload_root(self) -> Path:
        p = Path(self.upload_root)
        p.mkdir(parents=True, exist_ok=True)
        return p


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """全局单例配置。"""
    return Settings()


settings = get_settings()
