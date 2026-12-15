"""Validated environment settings; credentials are deliberately omitted from repr."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse


def _integer(env: Mapping[str, str], name: str, default: int, minimum: int = 1, maximum: int | None = None) -> int:
    try:
        value = int(env.get(name, str(default)))
    except (ValueError, TypeError):
        raise ValueError(f"Invalid {name}") from None
    if value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f"Invalid {name}")
    return value


def _ids(raw: str) -> frozenset[int]:
    try:
        values = frozenset(int(part.strip()) for part in raw.split(",") if part.strip())
    except ValueError:
        raise ValueError("Invalid ADMIN_IDS") from None
    if any(value <= 0 for value in values):
        raise ValueError("Invalid ADMIN_IDS")
    return values


def _parse_allowed_hosts(env: Mapping[str, str], default_host: str) -> tuple[str, ...]:
    configured = [v.strip() for v in env.get("ALLOWED_HOSTS", default_host).split(",") if v.strip()]
    if any(host == "*" for host in configured):
        raise ValueError("ALLOWED_HOSTS cannot contain '*'")
    return tuple(dict.fromkeys([*configured, "127.0.0.1", "localhost"]))


def _validate_origin_url(url: str, name: str, *, allow_localhost_http: bool = False) -> str:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if not host:
        raise ValueError(f"{name} requires a valid hostname")
    if parsed.scheme == "https":
        return url
    if allow_localhost_http and parsed.scheme == "http" and host in {"localhost", "127.0.0.1"}:
        return url
    raise ValueError(f"{name} requires HTTPS" + (" or localhost HTTP" if allow_localhost_http else ""))


@dataclass(frozen=True)
class Settings:
    database_url: str = field(default="", repr=False)
    telegram_bot_token: str = field(default="", repr=False)
    owner_id: int = 0
    admin_ids: frozenset[int] = frozenset()
    binance_api_key: str = field(default="", repr=False)
    binance_api_secret: str = field(default="", repr=False)
    binance_receiver_id: str = ""
    binance_base_url: str = "https://api.binance.com"
    bank_name: str = ""
    bank_account_name: str = field(default="", repr=False)
    bank_account_number: str = field(default="", repr=False)
    slipok_api_key: str = field(default="", repr=False)
    slipok_branch_id: str = field(default="", repr=False)
    payment_gateway_url: str = ""
    payment_gateway_api_key: str = field(default="", repr=False)
    payment_gateway_source: str = "TEAM_MAIL"
    payment_gateway_callback_url: str = ""
    payment_gateway_webhook_secret: str = field(default="", repr=False)
    store_api_key: str = field(default="", repr=False)
    supabase_url: str = ""
    supabase_publishable_key: str = field(default="", repr=False)
    web_admin_subjects: frozenset[str] = frozenset()
    session_secret: str = field(default="", repr=False)
    public_base_url: str = "http://localhost:8001"
    allowed_hosts: tuple[str, ...] = ("localhost", "127.0.0.1", "testserver")
    discord_topup_webhook_url: str = field(default="", repr=False)
    discord_order_webhook_url: str = field(default="", repr=False)
    price_units: int = 30_000_000
    topup_precision: int = 4
    topup_ttl_seconds: int = 480
    max_order_quantity: int = 1000
    poll_seconds: int = 30
    payment_lookback_seconds: int = 86400
    outbox_poll_seconds: int = 2
    port: int = 8001

    @property
    def slipok_configured(self) -> bool:
        return bool(self.slipok_api_key and self.slipok_branch_id
                    and self.bank_account_name and self.bank_account_number)

    @property
    def binance_configured(self) -> bool:
        return bool(self.binance_api_key and self.binance_api_secret and self.binance_receiver_id)

    @property
    def payment_gateway_configured(self) -> bool:
        return bool(self.payment_gateway_url and self.payment_gateway_api_key)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        owner_id = _integer(env, "OWNER_ID", 0, minimum=0)
        admins = _ids(env.get("ADMIN_IDS", "")) | ({owner_id} if owner_id else set())
        precision = _integer(env, "TOPUP_PRECISION", 4)
        if precision not in {3, 4}:
            raise ValueError("TOPUP_PRECISION must be 3 or 4")
        try:
            price = Decimal(env.get("PRICE_CREDITS", "0.30"))
            scaled = price * 100_000_000
            if not price.is_finite() or price <= 0 or scaled != scaled.to_integral_value():
                raise ValueError()
            price_units = int(scaled)
        except (InvalidOperation, ValueError, OverflowError):
            raise ValueError("Invalid PRICE_CREDITS") from None
        public_url = env.get("PUBLIC_BASE_URL", "http://localhost:8001").strip().rstrip("/")
        _validate_origin_url(public_url, "PUBLIC_BASE_URL", allow_localhost_http=True)
        parsed = urlparse(public_url)
        binance_url = env.get("BINANCE_BASE_URL", "https://api.binance.com").strip().rstrip("/")
        if binance_url not in {"https://api.binance.com"}:
            raise ValueError("BINANCE_BASE_URL must be the official API origin")
        gateway_url = env.get("PAYMENT_GATEWAY_URL", "").strip().rstrip("/")
        if gateway_url:
            _validate_origin_url(gateway_url, "PAYMENT_GATEWAY_URL", allow_localhost_http=True)
        callback_url = env.get("PAYMENT_GATEWAY_CALLBACK_URL", "").strip()
        if callback_url:
            _validate_origin_url(callback_url, "PAYMENT_GATEWAY_CALLBACK_URL", allow_localhost_http=True)
        return cls(
            database_url=env.get("DATABASE_URL", "").strip(),
            telegram_bot_token=env.get("TELEGRAM_BOT_TOKEN", "").strip(),
            owner_id=owner_id, admin_ids=frozenset(admins),
            binance_api_key=env.get("BINANCE_API_KEY", "").strip(),
            binance_api_secret=env.get("BINANCE_API_SECRET", "").strip(),
            binance_receiver_id=env.get("BINANCE_RECEIVER_ID", "").strip(),
            binance_base_url=binance_url,
            bank_name=env.get("BANK_NAME", "").strip(),
            bank_account_name=env.get("BANK_ACCOUNT_NAME", "").strip(),
            bank_account_number=env.get("BANK_ACCOUNT_NUMBER", "").strip(),
            slipok_api_key=env.get("SLIPOK_API_KEY", "").strip(),
            slipok_branch_id=env.get("SLIPOK_BRANCH_ID", "").strip(),
            payment_gateway_url=gateway_url,
            payment_gateway_api_key=env.get("PAYMENT_GATEWAY_API_KEY", "").strip(),
            payment_gateway_source=env.get("PAYMENT_GATEWAY_SOURCE", "TEAM_MAIL").strip() or "TEAM_MAIL",
            payment_gateway_callback_url=callback_url,
            payment_gateway_webhook_secret=env.get("PAYMENT_GATEWAY_WEBHOOK_SECRET", "").strip(),
            store_api_key=env.get("STORE_API_KEY", "").strip(),
            supabase_url=env.get("SUPABASE_URL", "").strip().rstrip("/"),
            supabase_publishable_key=env.get("SUPABASE_PUBLISHABLE_KEY", "").strip(),
            web_admin_subjects=frozenset(v.strip() for v in env.get("WEB_ADMIN_SUBJECTS", "").split(",") if v.strip()),
            session_secret=env.get("SESSION_SECRET", "").strip(),
            public_base_url=public_url,
            allowed_hosts=_parse_allowed_hosts(env, parsed.hostname or "localhost"),
            discord_topup_webhook_url=env.get("DISCORD_TOPUP_WEBHOOK_URL", "").strip(),
            discord_order_webhook_url=env.get("DISCORD_ORDER_WEBHOOK_URL", "").strip(),
            price_units=price_units, topup_precision=precision,
            topup_ttl_seconds=_integer(env, "TOPUP_TTL_SECONDS", 480),
            max_order_quantity=_integer(env, "MAX_ORDER_QUANTITY", 1000),
            poll_seconds=_integer(env, "POLL_SECONDS", 30),
            payment_lookback_seconds=_integer(env, "PAYMENT_LOOKBACK_SECONDS", 86400),
            outbox_poll_seconds=_integer(env, "OUTBOX_POLL_SECONDS", 2),
            port=_integer(env, "PORT", 8001, minimum=1, maximum=65535),
        )

    def validate(self, command: str) -> None:
        if not self.database_url.strip().startswith(("postgresql://", "postgresql+psycopg://")):
            raise ValueError("DATABASE_URL must use external PostgreSQL")
        if bool(self.payment_gateway_url.strip()) != bool(self.payment_gateway_api_key.strip()):
            raise ValueError("PAYMENT_GATEWAY_URL and PAYMENT_GATEWAY_API_KEY must both be configured")
        required = {
            "bot": (self.telegram_bot_token, self.owner_id),
            "worker": (self.telegram_bot_token, self.discord_order_webhook_url,
                       self.discord_topup_webhook_url,
                       self.binance_configured or self.payment_gateway_configured),
            "web": (self.supabase_url, self.supabase_publishable_key,
                    self.web_admin_subjects, self.session_secret),
        }
        items = required.get(command, (True,))
        if not all((item.strip() if isinstance(item, str) else item) for item in items):
            raise ValueError(f"Missing configuration for {command}; see .env.example")
        if command == "web":
            if len(self.session_secret.strip()) < 32:
                raise ValueError("SESSION_SECRET must contain at least 32 random characters")
            if self.store_api_key.strip() and len(self.store_api_key.strip()) < 16:
                raise ValueError("STORE_API_KEY must contain at least 16 characters")
            if self.payment_gateway_webhook_secret.strip() and len(self.payment_gateway_webhook_secret.strip()) < 16:
                raise ValueError("PAYMENT_GATEWAY_WEBHOOK_SECRET must contain at least 16 characters")
        if self.supabase_url.strip():
            _validate_origin_url(self.supabase_url.strip(), "SUPABASE_URL")
        for name, webhook_url in (
            ("DISCORD_TOPUP_WEBHOOK_URL", self.discord_topup_webhook_url.strip()),
            ("DISCORD_ORDER_WEBHOOK_URL", self.discord_order_webhook_url.strip()),
        ):
            if webhook_url:
                _validate_origin_url(webhook_url, name)
