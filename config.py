"""Application configuration and authoritative plan catalog."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from dataclasses import dataclass
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INSTANCE_DIR = os.path.join(BASE_DIR, "instance")
os.makedirs(INSTANCE_DIR, exist_ok=True)

load_dotenv(os.path.join(BASE_DIR, ".env"))


def _env_bool(key: str, default: bool = False) -> bool:
    val = os.environ.get(key)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _load_secret_key(is_prod: bool) -> str:
    env_key = (os.environ.get("FLASK_SECRET_KEY") or os.environ.get("SECRET_KEY") or "").strip()
    insecure_placeholders = {
        "",
        "replace-with-strong-64-char-random-secret",
        "dev",
        "secret",
        "changeme",
    }
    if env_key and env_key not in insecure_placeholders and len(env_key) >= 24:
        return env_key

    # Share a cryptographically random instance secret across Gunicorn workers
    # using atomic creation; warn in production so users pin FLASK_SECRET_KEY.
    secret_file = os.path.join(INSTANCE_DIR, ".prod_secret" if is_prod else ".dev_secret")
    if is_prod:
        import logging
        logging.getLogger(__name__).warning(
            "FLASK_SECRET_KEY env var not set; using persisted CSPRNG key in instance/. "
            "Set FLASK_SECRET_KEY in production environment variables for multi-deploy persistence."
        )
    if os.path.isfile(secret_file):
        with open(secret_file, "r", encoding="utf-8") as f:
            stored = f.read().strip()
            if len(stored) >= 32:
                return stored

    generated = secrets.token_hex(32)
    try:
        fd = os.open(secret_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(generated)
        return generated
    except FileExistsError:
        import time
        for _ in range(10):
            with open(secret_file, "r", encoding="utf-8") as f:
                stored = f.read().strip()
                if len(stored) >= 32:
                    return stored
            time.sleep(0.05)
        return generated


def _normalize_db_url(raw: str) -> str:
    url = (raw or "").strip()
    if not url:
        db_path = os.path.join(INSTANCE_DIR, "market_master.db").replace("\\", "/")
        return f"sqlite:///{db_path}"
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


@dataclass(frozen=True)
class PlanSpec:
    code: str
    tier: str           # free | pro | educator
    name: str
    price_inr: int
    duration_days: int
    max_panes: int
    replay_enabled: bool
    max_batches: int
    max_students_per_batch: int
    description: str


PLANS: dict[str, PlanSpec] = {
    "free": PlanSpec(
        code="free",
        tier="free",
        name="Starter Free",
        price_inr=0,
        duration_days=0,
        max_panes=2,
        replay_enabled=False,
        max_batches=0,
        max_students_per_batch=0,
        description="2 simultaneous charts, starter paper trading (up to 15 journal trades), and join any Educator cohort.",
    ),
    "pro_monthly": PlanSpec(
        code="pro_monthly",
        tier="pro",
        name="Pro Trader (Monthly)",
        price_inr=299,
        duration_days=30,
        max_panes=8,
        replay_enabled=True,
        max_batches=0,
        max_students_per_batch=0,
        description="8 charts, Bar-by-Bar Market Replay, unlimited Paper Trades & Cloud Backtest History.",
    ),
    "pro_yearly": PlanSpec(
        code="pro_yearly",
        tier="pro",
        name="Pro Trader (Yearly)",
        price_inr=2499,
        duration_days=365,
        max_panes=8,
        replay_enabled=True,
        max_batches=0,
        max_students_per_batch=0,
        description="Full Pro access for 12 months — save 30% vs monthly billing.",
    ),
    "educator_monthly": PlanSpec(
        code="educator_monthly",
        tier="educator",
        name="Educator / Institute Lab (Monthly)",
        price_inr=1999,
        duration_days=30,
        max_panes=8,
        replay_enabled=True,
        max_batches=5,
        max_students_per_batch=200,
        description="Create up to 5 white-label student cohorts (200 students/batch), live leaderboards, CSV exports & full Pro access.",
    ),
    "educator_yearly": PlanSpec(
        code="educator_yearly",
        tier="educator",
        name="Educator / Institute Lab (Yearly)",
        price_inr=17999,
        duration_days=365,
        max_panes=8,
        replay_enabled=True,
        max_batches=15,
        max_students_per_batch=500,
        description="Annual institute license for academies & college finance clubs (15 cohorts, 500 students/batch).",
    ),
}


class Config:
    APP_ENV: str = (os.environ.get("APP_ENV") or ("production" if os.environ.get("RENDER") else "development")).strip().lower()
    IS_PRODUCTION: bool = APP_ENV == "production"
    APP_BASE_URL: str = (os.environ.get("APP_BASE_URL") or "http://127.0.0.1:5000").strip().rstrip("/")
    SECRET_KEY: str = _load_secret_key(IS_PRODUCTION)
    OTP_HMAC_KEY: bytes = hmac.new(SECRET_KEY.encode("utf-8"), b"market-master-otp-v1", hashlib.sha256).digest()
    DATABASE_URL: str = _normalize_db_url(os.environ.get("DATABASE_URL", ""))

    # Cookie hardening
    SESSION_COOKIE_HTTPONLY: bool = True
    SESSION_COOKIE_SAMESITE: str = "Lax"
    SESSION_COOKIE_SECURE: bool = IS_PRODUCTION or APP_BASE_URL.startswith("https://")
    SESSION_COOKIE_NAME: str = "mm_session"

    # Google OAuth 2.0
    GOOGLE_CLIENT_ID: str = (os.environ.get("GOOGLE_CLIENT_ID") or "").strip()
    GOOGLE_CLIENT_SECRET: str = (os.environ.get("GOOGLE_CLIENT_SECRET") or "").strip()

    # Email OTP (HTTPS APIs recommended on cloud hosts like Render + SMTP fallback)
    BREVO_API_KEY: str = (os.environ.get("BREVO_API_KEY") or "").strip()
    RESEND_API_KEY: str = (os.environ.get("RESEND_API_KEY") or "").strip()
    EMAIL_WEBHOOK_URL: str = (os.environ.get("EMAIL_WEBHOOK_URL") or "").strip()
    EMAIL_WEBHOOK_SECRET: str = (os.environ.get("EMAIL_WEBHOOK_SECRET") or "").strip()
    SMTP_HOST: str = (os.environ.get("SMTP_HOST") or "").strip()
    SMTP_PORT: int = int(os.environ.get("SMTP_PORT") or "587")
    SMTP_USE_TLS: bool = _env_bool("SMTP_USE_TLS", True)
    SMTP_USER: str = (os.environ.get("SMTP_USER") or "").strip()
    SMTP_PASS: str = (
        (os.environ.get("SMTP_PASS") or "").replace(" ", "").strip()
        if (os.environ.get("SMTP_HOST") or "").strip().lower() == "smtp.gmail.com"
        else (os.environ.get("SMTP_PASS") or "").strip()
    )
    SMTP_FROM_EMAIL: str = (os.environ.get("SMTP_FROM_EMAIL") or SMTP_USER).strip()
    SMTP_FROM_NAME: str = (os.environ.get("SMTP_FROM_NAME") or "Market Master Lab").strip()
    ALLOW_DEV_OTP_LOG: bool = _env_bool("ALLOW_DEV_OTP_LOG", not IS_PRODUCTION) and not IS_PRODUCTION

    # Instamojo
    INSTAMOJO_API_KEY: str = (os.environ.get("INSTAMOJO_API_KEY") or "").strip()
    INSTAMOJO_AUTH_TOKEN: str = (os.environ.get("INSTAMOJO_AUTH_TOKEN") or "").strip()
    INSTAMOJO_SALT: str = (os.environ.get("INSTAMOJO_SALT") or "").strip()
    INSTAMOJO_SANDBOX: bool = _env_bool("INSTAMOJO_SANDBOX", not IS_PRODUCTION)

    # Branding & KYC
    SUPPORT_EMAIL: str = (os.environ.get("SUPPORT_EMAIL") or "support@marketmasterlab.in").strip()
    BUSINESS_NAME: str = (os.environ.get("BUSINESS_NAME") or "Market Master Lab").strip()
    DEFAULT_PAPER_CAPITAL: float = 1_000_000.0
    OTP_TTL_SECONDS: int = 600
    OTP_MAX_ATTEMPTS: int = 5
    OTP_RESEND_COOLDOWN_SECONDS: int = 45
