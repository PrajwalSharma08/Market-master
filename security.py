"""Security utilities: CSRF, OTP HMAC, rate limiting, input sanitization, headers, Instamojo MAC."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import timedelta
from functools import wraps
from typing import Callable, Optional
from urllib.parse import urlparse

from flask import jsonify, request, session
from sqlalchemy.orm import Session

from config import Config
from db import AuditLog, RateLimitEvent, utcnow

_EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$")
_SYMBOL_RE = re.compile(r"^[A-Za-z0-9\^.=_\-\/]{1,32}$")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_INVITE_CODE_RE = re.compile(r"^[A-Z0-9\-]{4,24}$")


def get_client_ip() -> str:
    return (request.remote_addr or "unknown")[:64]


def normalize_email(raw: str) -> str:
    return (raw or "").strip().lower()


def is_valid_email(email: str) -> bool:
    if not email or len(email) > 254:
        return False
    return bool(_EMAIL_RE.match(email))


def is_valid_symbol(symbol: str) -> bool:
    return bool(symbol and _SYMBOL_RE.match(symbol))


def is_valid_hex_color(color: str) -> bool:
    return bool(color and _HEX_COLOR_RE.match(color))


def is_valid_invite_code(code: str) -> bool:
    return bool(code and _INVITE_CODE_RE.match(code))


def sanitize_text(val: str, max_len: int = 120, default: str = "") -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(val or "")).strip()
    if not cleaned:
        return default
    return cleaned[:max_len]


def is_safe_next_url(target: Optional[str]) -> str:
    """Allow only safe relative app paths like '/pricing' or '/educator'."""
    if not target:
        return "/"
    candidate = target.strip()
    if not candidate.startswith("/") or candidate.startswith("//") or candidate.startswith("/\\"):
        return "/"
    parsed = urlparse(candidate)
    if parsed.scheme or parsed.netloc:
        return "/"
    return candidate


# ---------------------------------------------------------------------------
# CSRF Protection
# ---------------------------------------------------------------------------

def get_csrf_token() -> str:
    tok = session.get("_csrf_token")
    if not tok or not isinstance(tok, str):
        tok = secrets.token_urlsafe(32)
        session["_csrf_token"] = tok
    return tok


def verify_csrf_request() -> bool:
    expected = session.get("_csrf_token")
    if not expected:
        return False
    provided = request.headers.get("X-CSRF-Token")
    if not provided and request.is_json:
        body = request.get_json(silent=True) or {}
        if isinstance(body, dict):
            provided = body.get("_csrf_token")
    if not provided:
        provided = request.form.get("_csrf_token")
    if not provided or not isinstance(provided, str):
        return False
    return hmac.compare_digest(expected, provided)


def require_csrf(fn: Callable):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            if not verify_csrf_request():
                return jsonify({"error": "Invalid or missing CSRF token. Refresh the page and try again."}), 403
        return fn(*args, **kwargs)
    return wrapper


# ---------------------------------------------------------------------------
# OTP Cryptography
# ---------------------------------------------------------------------------

def generate_otp_code() -> str:
    return f"{secrets.randbelow(900000) + 100000:06d}"


def hash_otp(email: str, otp_code: str, salt: str) -> str:
    msg = f"{normalize_email(email)}|{salt}|{otp_code.strip()}".encode("utf-8")
    return hmac.new(Config.OTP_HMAC_KEY, msg, hashlib.sha256).hexdigest()


def verify_otp_hash(email: str, otp_code: str, salt: str, expected_hex: str) -> bool:
    actual = hash_otp(email, otp_code, salt)
    return hmac.compare_digest(actual, expected_hex)


# ---------------------------------------------------------------------------
# Instamojo Webhook HMAC-SHA1 Verification
# ---------------------------------------------------------------------------

def compute_instamojo_mac(payload: dict, salt: str) -> str:
    """Compute Instamojo MAC over form keys sorted case-insensitively excluding 'mac'."""
    items = [
        (k, "" if v is None else str(v))
        for k, v in payload.items()
        if k.lower() != "mac"
    ]
    items.sort(key=lambda kv: kv[0].lower())
    message = "|".join(v for _, v in items)
    return hmac.new(salt.encode("utf-8"), message.encode("utf-8"), hashlib.sha1).hexdigest()


def verify_instamojo_mac(payload: dict, salt: str) -> bool:
    provided = str(payload.get("mac") or "").strip().lower()
    if not provided or not salt:
        return False
    expected = compute_instamojo_mac(payload, salt).lower()
    return hmac.compare_digest(expected, provided)


# ---------------------------------------------------------------------------
# DB-backed Sliding-Window Rate Limiter & Audit Logging
# ---------------------------------------------------------------------------

def check_rate_limit(db: Session, bucket: str, limit: int, window_seconds: int) -> bool:
    """Return True if within quota (recording this attempt), False if rate limited."""
    now = utcnow()
    cutoff = now - timedelta(seconds=window_seconds)
    # Opportunistic cleanup of expired events in this bucket
    db.query(RateLimitEvent).filter(
        RateLimitEvent.bucket == bucket,
        RateLimitEvent.created_at < cutoff,
    ).delete(synchronize_session=False)

    count = db.query(RateLimitEvent).filter(
        RateLimitEvent.bucket == bucket,
        RateLimitEvent.created_at >= cutoff,
    ).count()

    if count >= limit:
        db.commit()
        return False

    db.add(RateLimitEvent(bucket=bucket, created_at=now))
    db.commit()
    return True


def log_audit(db: Session, event_type: str, user_id: Optional[int] = None, detail: str = "") -> None:
    try:
        ua = (request.headers.get("User-Agent") or "")[:250]
        ip = get_client_ip()
    except RuntimeError:
        ua = "cli"
        ip = "local"
    db.add(
        AuditLog(
            user_id=user_id,
            event_type=event_type[:64],
            ip_address=ip,
            user_agent=ua,
            detail=sanitize_text(detail, 500),
            created_at=utcnow(),
        )
    )
    db.commit()


# ---------------------------------------------------------------------------
# Security Response Headers
# ---------------------------------------------------------------------------

def apply_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")

    csp = (
        "default-src 'self'; "
        "base-uri 'self'; "
        "object-src 'none'; "
        "script-src 'self' 'unsafe-inline' https://unpkg.com https://accounts.google.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        "img-src 'self' data: https://lh3.googleusercontent.com https://*.googleusercontent.com; "
        "connect-src 'self' wss://api.hyperliquid.xyz https://api.hyperliquid.xyz; "
        "frame-ancestors 'self';"
    )
    response.headers.setdefault("Content-Security-Policy", csp)

    if Config.IS_PRODUCTION and (request.is_secure or request.headers.get("X-Forwarded-Proto") == "https"):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")

    path = request.path or ""
    if path.startswith("/api/") or path.startswith("/auth/") or path.startswith("/payments/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response
