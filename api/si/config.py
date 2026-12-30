import os
from dataclasses import dataclass, field

DEMO_KEY = "si-local-development"
MIN_SECRET_LENGTH = 16
# docker-compose.yml's local default for the browser service token.
DEMO_BROWSER_TOKEN = "si-local-browser-token"
ENVIRONMENTS = ("development", "production")
PROVIDERS = ("mock", "openai", "anthropic", "gemini", "ergo", "compatible")


def _env(name: str, default: str = "") -> str:
    # Compose passes unset variables as empty strings; treat those as unset too.
    return os.getenv(name) or default


def _flag(name: str, default: bool) -> bool:
    value = _env(name).strip().lower()
    if not value:
        return default
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false")


def _environment() -> str:
    return _env("SI_ENV", "development").strip().lower()


@dataclass(frozen=True)
class Settings:
    environment: str = field(default_factory=_environment)
    database_url: str = field(default_factory=lambda: os.getenv(
        "DATABASE_URL", "sqlite:///./si.db").replace("postgresql://", "postgresql+psycopg://", 1))
    redis_url: str = field(default_factory=lambda: os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    bootstrap_key: str = field(default_factory=lambda: _env("SI_BOOTSTRAP_KEY", DEMO_KEY))
    # Defaults to the bootstrap key so existing key hashes stay valid.
    key_hash_secret: str = field(default_factory=lambda: _env(
        "SI_KEY_HASH_SECRET", _env("SI_BOOTSTRAP_KEY", DEMO_KEY)))
    key_hash_secret_set: bool = field(default_factory=lambda: bool(_env("SI_KEY_HASH_SECRET")))
    rate_limit: int = field(default_factory=lambda: int(_env("SI_RATE_LIMIT", "120")))
    monthly_tokens: int = field(default_factory=lambda: int(_env("SI_MONTHLY_TOKENS", "1000000")))
    monthly_cost: float = field(default_factory=lambda: float(_env("SI_MONTHLY_COST", "100")))
    cache_ttl: int = field(default_factory=lambda: int(_env("SI_CACHE_TTL", "300")))
    enable_docs: bool = field(default_factory=lambda: _flag(
        "SI_ENABLE_DOCS", _environment() != "production"))
    # Document uploads have their own fixed limit; 0 disables this one.
    max_request_bytes: int = field(default_factory=lambda: int(_env(
        "SI_MAX_REQUEST_BYTES", str(8 * 1024 * 1024))))
    trace_content: bool = field(default_factory=lambda: _flag("SI_TRACE_CONTENT", True))
    # 0 keeps data forever.
    retention_days: int = field(default_factory=lambda: int(_env("SI_RETENTION_DAYS", "0")))
    audit_retention_days: int = field(default_factory=lambda: int(_env(
        "SI_AUDIT_RETENTION_DAYS", "0")))
    db_pool_size: int = field(default_factory=lambda: int(_env("SI_DB_POOL_SIZE", "5")))
    db_max_overflow: int = field(default_factory=lambda: int(_env("SI_DB_MAX_OVERFLOW", "10")))
    python_tool: bool = field(default_factory=lambda: _env(
        "SI_ENABLE_PYTHON_TOOL").lower() == "true")
    # Empty allows every configured provider; the gateway enforces the list.
    allowed_providers: tuple[str, ...] = field(default_factory=lambda: tuple(
        name.strip().lower() for name in _env("SI_ALLOWED_PROVIDERS").split(",") if name.strip()))
    # Push spans to an OpenTelemetry collector (OTLP/HTTP JSON); empty disables pushing.
    otlp_endpoint: str = field(default_factory=lambda: _env("SI_OTLP_ENDPOINT"))
    otlp_headers: str = field(default_factory=lambda: _env("SI_OTLP_HEADERS"))
    # Delivery attempts per webhook event, including the first, before it is marked dead.
    webhook_max_attempts: int = field(default_factory=lambda: int(_env(
        "SI_WEBHOOK_MAX_ATTEMPTS", "6")))
    # Single sign-on with any OpenID Connect provider; empty issuer disables it.
    oidc_issuer: str = field(default_factory=lambda: _env("SI_OIDC_ISSUER").rstrip("/"))
    oidc_client_id: str = field(default_factory=lambda: _env("SI_OIDC_CLIENT_ID"))
    oidc_client_secret: str = field(default_factory=lambda: _env("SI_OIDC_CLIENT_SECRET"))
    oidc_redirect_uri: str = field(default_factory=lambda: _env("SI_OIDC_REDIRECT_URI"))
    oidc_allowed_domains: tuple[str, ...] = field(default_factory=lambda: tuple(
        domain.strip().lower() for domain in _env("SI_OIDC_ALLOWED_DOMAINS").split(",")
        if domain.strip()))
    oidc_admin_emails: tuple[str, ...] = field(default_factory=lambda: tuple(
        email.strip().lower() for email in _env("SI_OIDC_ADMIN_EMAILS").split(",")
        if email.strip()))
    oidc_role: str = field(default_factory=lambda: _env("SI_OIDC_ROLE", "viewer").strip().lower())
    oidc_project: str = field(default_factory=lambda: _env("SI_OIDC_PROJECT", "default"))
    oidc_session_hours: int = field(default_factory=lambda: int(_env(
        "SI_OIDC_SESSION_HOURS", "12")))
    # Computer use: the browser service (si.browser.server) and the token it requires.
    browser_url: str = field(default_factory=lambda: _env("SI_BROWSER_URL").strip())
    browser_token: str = field(default_factory=lambda: _env("SI_BROWSER_TOKEN"))
    console_url: str = field(default_factory=lambda: _env(
        "SI_CONSOLE_URL", "http://localhost:3000").rstrip("/"))

    @property
    def oidc_enabled(self) -> bool:
        return bool(self.oidc_issuer)

    @property
    def production(self) -> bool:
        return self.environment == "production"

    def problems(self) -> list[str]:
        """Return the reasons this configuration must not start."""
        if self.environment not in ENVIRONMENTS:
            return [f"SI_ENV must be one of {', '.join(ENVIRONMENTS)}"]
        found = [
            f"{name} must not be negative"
            for name, value in (("SI_MAX_REQUEST_BYTES", self.max_request_bytes),
                                ("SI_RETENTION_DAYS", self.retention_days),
                                ("SI_DB_POOL_SIZE", self.db_pool_size),
                                ("SI_AUDIT_RETENTION_DAYS", self.audit_retention_days),
                                ("SI_OIDC_SESSION_HOURS", self.oidc_session_hours))
            if value < 0
        ]
        if not 1 <= self.webhook_max_attempts <= 20:
            found.append("SI_WEBHOOK_MAX_ATTEMPTS must be between 1 and 20")
        if unknown := sorted(set(self.allowed_providers) - set(PROVIDERS)):
            found.append(f"SI_ALLOWED_PROVIDERS names unknown providers: {', '.join(unknown)}; "
                         f"use {', '.join(PROVIDERS)}")
        dimension_setting = os.getenv("EMBEDDING_DIMENSIONS", "")
        if dimension_setting and (
                not dimension_setting.isdecimal()
                or not 1 <= int(dimension_setting) <= 16_000):
            found.append("EMBEDDING_DIMENSIONS must be between 1 and 16000")
        if os.getenv("EMBEDDING_MODEL"):
            try:
                from si.models.gateway import embedding_model

                provider = embedding_model().partition(":")[0]
                if provider not in ("openai", "compatible"):
                    found.append(
                        "EMBEDDING_MODEL must use an OpenAI-compatible provider "
                        "(openai or compatible)"
                    )
            except RuntimeError as exc:
                found.append(f"Invalid EMBEDDING_MODEL: {exc}")
        if self.oidc_enabled:
            missing = [name for name, value in (
                ("SI_OIDC_CLIENT_ID", self.oidc_client_id),
                ("SI_OIDC_CLIENT_SECRET", self.oidc_client_secret),
                ("SI_OIDC_REDIRECT_URI", self.oidc_redirect_uri)) if not value]
            if missing:
                found.append(f"SI_OIDC_ISSUER requires {', '.join(missing)}")
            if self.oidc_role not in ("admin", "developer", "viewer"):
                found.append("SI_OIDC_ROLE must be admin, developer or viewer")
            if not self.oidc_issuer.startswith("https://") and self.production:
                found.append("SI_OIDC_ISSUER must use https in production")
            if not (self.oidc_allowed_domains or self.oidc_admin_emails):
                found.append("SI_OIDC_ISSUER requires SI_OIDC_ALLOWED_DOMAINS or "
                             "SI_OIDC_ADMIN_EMAILS so not every account can sign in")
        if not self.production:
            return found
        if self.bootstrap_key == DEMO_KEY or len(self.bootstrap_key) < MIN_SECRET_LENGTH:
            found.append(f"SI_BOOTSTRAP_KEY must be a secret of at least {MIN_SECRET_LENGTH} "
                         "characters, not the demo key")
        if (not self.key_hash_secret_set or self.key_hash_secret == DEMO_KEY
                or len(self.key_hash_secret) < MIN_SECRET_LENGTH):
            found.append(f"SI_KEY_HASH_SECRET must be a secret of at least {MIN_SECRET_LENGTH} "
                         "characters")
        elif self.key_hash_secret == self.bootstrap_key:
            found.append("SI_KEY_HASH_SECRET must differ from SI_BOOTSTRAP_KEY")
        if self.browser_url and (len(self.browser_token) < MIN_SECRET_LENGTH
                                 or self.browser_token == DEMO_BROWSER_TOKEN):
            found.append(f"SI_BROWSER_TOKEN must be a secret of at least {MIN_SECRET_LENGTH} "
                         "characters, not the demo token, when SI_BROWSER_URL is set")
        if self.python_tool:
            found.append("SI_ENABLE_PYTHON_TOOL must be false: the Python tool is not a sandbox")
        return found

    def validate(self) -> None:
        if problems := self.problems():
            raise RuntimeError("Unsafe configuration: " + "; ".join(problems))


settings = Settings()
