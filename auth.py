"""Authentication Blueprint: Google OAuth 2.0 + Email OTP + Session Management."""

from __future__ import annotations

import hmac
import logging
import secrets
import smtplib
from email.message import EmailMessage
from datetime import timedelta
from functools import wraps
from typing import Optional
from urllib.parse import urlencode

import requests
from flask import Blueprint, g, jsonify, redirect, request, session, url_for
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token

from config import Config
from db import Batch, BatchMember, EmailOTP, SessionLocal, User, as_utc, utcnow
from security import (
    check_rate_limit,
    generate_otp_code,
    get_client_ip,
    get_csrf_token,
    hash_otp,
    is_safe_next_url,
    is_valid_email,
    is_valid_hex_color,
    log_audit,
    normalize_email,
    require_csrf,
    sanitize_text,
    verify_otp_hash,
)

logger = logging.getLogger(__name__)
auth_bp = Blueprint("auth", __name__)


# ---------------------------------------------------------------------------
# Session Helpers & Decorators
# ---------------------------------------------------------------------------

def get_current_user() -> Optional[User]:
    if hasattr(g, "_cached_user"):
        return g._cached_user
    uid = session.get("user_id")
    if not uid:
        g._cached_user = None
        return None
    db = SessionLocal()
    user = db.query(User).filter(User.id == uid, User.is_active.is_(True)).first()
    if not user:
        session.clear()
        g._cached_user = None
        return None
    g._cached_user = user
    return user


def login_user_session(user: User) -> str:
    """Regenerate session on login (prevents session fixation) and return fresh CSRF token."""
    session.clear()
    session.permanent = True
    session["user_id"] = user.id
    session["login_at"] = utcnow().isoformat()
    csrf = secrets.token_urlsafe(32)
    session["_csrf_token"] = csrf
    g._cached_user = user
    return csrf


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = get_current_user()
        if not user:
            return jsonify({"error": "Authentication required", "code": "auth_required"}), 401
        return fn(*args, **kwargs)
    return wrapper


def serialize_user(user: Optional[User]) -> Optional[dict]:
    if not user:
        return None
    db = SessionLocal()
    batch_info = None
    if user.active_batch_id:
        member = (
            db.query(BatchMember)
            .filter(
                BatchMember.batch_id == user.active_batch_id,
                BatchMember.user_id == user.id,
                BatchMember.is_active.is_(True),
            )
            .first()
        )
        batch = db.query(Batch).filter(Batch.id == user.active_batch_id, Batch.is_active.is_(True)).first()
        if batch and member:
            batch_info = {
                "id": batch.id,
                "name": batch.name,
                "org_name": batch.org_name,
                "brand_color": batch.brand_color if is_valid_hex_color(batch.brand_color) else "#3b82f6",
                "invite_code": batch.invite_code,
                "cash": round(member.batch_cash, 2),
                "capital": round(member.batch_capital, 2),
            }
    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "avatar_url": user.avatar_url,
        "role": user.role,
        "plan": user.effective_tier(),
        "limits": user.plan_limits(),
        "email_verified": bool(user.email_verified),
        "paper_capital": round(user.paper_capital, 2),
        "paper_cash": round(user.paper_cash, 2),
        "active_batch": batch_info,
    }


def _send_otp_email(to_email: str, code: str) -> tuple[bool, str]:
    """Send 6-digit OTP via HTTPS Email API (Brevo/Resend/Webhook) or SMTP.

    HTTPS providers take priority because cloud platforms (e.g. Render Free Tier)
    block outbound SMTP ports 25/465/587. Never leaks OTP in API responses.
    """
    subject = f"{code} is your {Config.BUSINESS_NAME} login code"
    text_body = (
        f"Your one-time verification code for {Config.BUSINESS_NAME} is: {code}\n\n"
        f"This code expires in {Config.OTP_TTL_SECONDS // 60} minutes.\n"
        "If you did not request this login, safely ignore this email."
    )
    html_body = f"""
        <div style="font-family:Inter,Arial,sans-serif;background:#090d16;color:#f1f5f9;padding:28px;border-radius:12px;max-width:460px;">
          <h2 style="margin:0 0 8px;color:#3b82f6;">{Config.BUSINESS_NAME}</h2>
          <p style="color:#94a3b8;font-size:14px;">Use this one-time verification code to sign in securely:</p>
          <div style="font-size:32px;font-weight:800;letter-spacing:8px;padding:16px;background:#151d30;border:1px solid #334155;border-radius:8px;text-align:center;color:#00e676;margin:18px 0;">
            {code}
          </div>
          <p style="color:#64748b;font-size:12px;">Valid for {Config.OTP_TTL_SECONDS // 60} minutes. Never share this OTP with anyone.</p>
        </div>
    """
    sender_email = Config.SMTP_FROM_EMAIL or Config.SUPPORT_EMAIL

    if Config.BREVO_API_KEY:
        try:
            resp = requests.post(
                "https://api.brevo.com/v3/smtp/email",
                headers={
                    "api-key": Config.BREVO_API_KEY,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                json={
                    "sender": {"name": Config.SMTP_FROM_NAME, "email": sender_email},
                    "to": [{"email": to_email}],
                    "subject": subject,
                    "htmlContent": html_body,
                    "textContent": text_body,
                },
                timeout=12,
            )
            if resp.ok:
                return True, "brevo"
            logger.error("Brevo email error (%s): %s", resp.status_code, resp.text[:300])
            return False, "email_provider_error"
        except Exception as exc:
            logger.exception("Brevo send exception: %s", exc)
            return False, "email_provider_error"

    if Config.RESEND_API_KEY:
        try:
            resp = requests.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {Config.RESEND_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "from": f"{Config.SMTP_FROM_NAME} <{sender_email}>",
                    "to": [to_email],
                    "subject": subject,
                    "html": html_body,
                    "text": text_body,
                },
                timeout=12,
            )
            if resp.ok:
                return True, "resend"
            logger.error("Resend email error (%s): %s", resp.status_code, resp.text[:300])
            return False, "email_provider_error"
        except Exception as exc:
            logger.exception("Resend send exception: %s", exc)
            return False, "email_provider_error"

    if Config.EMAIL_WEBHOOK_URL:
        try:
            resp = requests.post(
                Config.EMAIL_WEBHOOK_URL,
                json={
                    "secret": Config.EMAIL_WEBHOOK_SECRET,
                    "to": to_email,
                    "subject": subject,
                    "text": text_body,
                    "html": html_body,
                },
                timeout=15,
            )
            data = resp.json() if resp.content else {}
            if resp.ok and data.get("ok"):
                return True, "webhook"
            logger.error("Email webhook error (%s): %s", resp.status_code, resp.text[:300])
            return False, "email_provider_error"
        except Exception as exc:
            logger.exception("Email webhook exception: %s", exc)
            return False, "email_provider_error"

    if not (Config.SMTP_HOST and Config.SMTP_USER and Config.SMTP_PASS):
        if Config.ALLOW_DEV_OTP_LOG:
            logger.warning("[DEV OTP] Email=%s Code=%s (valid %ds)", to_email, code, Config.OTP_TTL_SECONDS)
            return True, "dev_console"
        return False, "smtp_not_configured"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{Config.SMTP_FROM_NAME} <{sender_email}>"
    msg["To"] = to_email
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    try:
        if Config.SMTP_PORT == 465 and not Config.SMTP_USE_TLS:
            with smtplib.SMTP_SSL(Config.SMTP_HOST, Config.SMTP_PORT, timeout=12) as server:
                server.login(Config.SMTP_USER, Config.SMTP_PASS)
                server.send_message(msg)
        else:
            with smtplib.SMTP(Config.SMTP_HOST, Config.SMTP_PORT, timeout=12) as server:
                if Config.SMTP_USE_TLS:
                    server.starttls()
                server.login(Config.SMTP_USER, Config.SMTP_PASS)
                server.send_message(msg)
        return True, "smtp"
    except Exception as exc:
        logger.exception("SMTP send error: %s", exc)
        return False, "smtp_error"


# ---------------------------------------------------------------------------
# Session Info & Profile Endpoints
# ---------------------------------------------------------------------------

@auth_bp.route("/api/auth/me")
def api_auth_me():
    user = get_current_user()
    has_live_email = bool(
        Config.BREVO_API_KEY
        or Config.RESEND_API_KEY
        or Config.EMAIL_WEBHOOK_URL
        or (Config.SMTP_HOST and Config.SMTP_USER and Config.SMTP_PASS)
    )
    return jsonify({
        "user": serialize_user(user),
        "csrf_token": get_csrf_token(),
        "providers": {
            "google": bool(Config.GOOGLE_CLIENT_ID and Config.GOOGLE_CLIENT_SECRET),
            "email_otp": has_live_email or Config.ALLOW_DEV_OTP_LOG,
            "smtp_live": has_live_email,
            "instamojo": bool(Config.INSTAMOJO_API_KEY and Config.INSTAMOJO_AUTH_TOKEN and Config.INSTAMOJO_SALT),
        },
    })


@auth_bp.route("/api/auth/logout", methods=["POST"])
@require_csrf
def api_auth_logout():
    db = SessionLocal()
    user = get_current_user()
    if user:
        log_audit(db, "logout", user_id=user.id)
    session.clear()
    csrf = get_csrf_token()
    return jsonify({"ok": True, "csrf_token": csrf})


@auth_bp.route("/api/auth/profile", methods=["POST"])
@login_required
@require_csrf
def api_auth_profile():
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    name = sanitize_text(data.get("name", ""), max_len=80)
    if not name or len(name) < 2:
        return jsonify({"error": "Name must be at least 2 characters."}), 400
    db = SessionLocal()
    u = db.query(User).filter(User.id == user.id).first()
    u.name = name
    db.commit()
    g._cached_user = u
    return jsonify({"ok": True, "user": serialize_user(u)})


# ---------------------------------------------------------------------------
# Email OTP Login / Signup
# ---------------------------------------------------------------------------

@auth_bp.route("/api/auth/otp/request", methods=["POST"])
@require_csrf
def api_otp_request():
    data = request.get_json(silent=True) or {}
    email = normalize_email(data.get("email", ""))
    if not is_valid_email(email):
        return jsonify({"error": "Please enter a valid email address."}), 400

    db = SessionLocal()
    ip = get_client_ip()

    # IP-level & Email-level sliding window rate limiting (DB-backed across workers)
    if not check_rate_limit(db, f"otp_req_ip:{ip}", limit=10, window_seconds=900):
        log_audit(db, "otp_rate_limited_ip", detail=email)
        return jsonify({"error": "Too many OTP requests from this network. Try again in 15 minutes."}), 429

    if not check_rate_limit(db, f"otp_req_email:{email}", limit=3, window_seconds=600):
        log_audit(db, "otp_rate_limited_email", detail=email)
        return jsonify({"error": "Maximum OTP requests reached for this email. Wait 10 minutes."}), 429

    # Enforce cooldown since last OTP issued for this email
    now = utcnow()
    latest = (
        db.query(EmailOTP)
        .filter(EmailOTP.email == email)
        .order_by(EmailOTP.created_at.desc())
        .first()
    )
    if latest and latest.consumed_at is None:
        elapsed = (now - as_utc(latest.created_at)).total_seconds()
        if elapsed < Config.OTP_RESEND_COOLDOWN_SECONDS:
            wait_s = int(Config.OTP_RESEND_COOLDOWN_SECONDS - elapsed) + 1
            return jsonify({"error": f"Please wait {wait_s}s before requesting a new OTP."}), 429

    # Invalidate older active OTPs for this email
    db.query(EmailOTP).filter(
        EmailOTP.email == email,
        EmailOTP.consumed_at.is_(None),
    ).update({"consumed_at": now}, synchronize_session=False)

    code = generate_otp_code()
    salt = secrets.token_hex(16)
    otp_row = EmailOTP(
        email=email,
        otp_hash=hash_otp(email, code, salt),
        salt=salt,
        attempts=0,
        max_attempts=Config.OTP_MAX_ATTEMPTS,
        expires_at=now + timedelta(seconds=Config.OTP_TTL_SECONDS),
        request_ip=ip,
        created_at=now,
    )
    db.add(otp_row)
    db.commit()

    sent, channel = _send_otp_email(email, code)
    if not sent:
        # Roll back unused OTP if email provider failed completely
        otp_row.consumed_at = now
        db.commit()
        log_audit(db, "otp_send_failed", detail=f"{email}:{channel}")
        msg = (
            "Email service is not configured by site admin yet."
            if channel == "smtp_not_configured"
            else "Could not deliver OTP email right now. Please try Google Sign-In or retry shortly."
        )
        return jsonify({"error": msg}), 503

    log_audit(db, "otp_sent", detail=f"{email}:{channel}")
    return jsonify({
        "ok": True,
        "message": "6-digit OTP sent to your email." if channel != "dev_console" else "Dev mode: check server console for 6-digit OTP.",
        "dev_mode": channel == "dev_console",
        "cooldown_seconds": Config.OTP_RESEND_COOLDOWN_SECONDS,
    })


@auth_bp.route("/api/auth/otp/verify", methods=["POST"])
@require_csrf
def api_otp_verify():
    data = request.get_json(silent=True) or {}
    email = normalize_email(data.get("email", ""))
    code = str(data.get("otp", "")).strip()
    display_name = sanitize_text(data.get("name", ""), max_len=80)

    if not is_valid_email(email):
        return jsonify({"error": "Invalid email address."}), 400
    if not (len(code) == 6 and code.isdigit()):
        return jsonify({"error": "OTP must be a 6-digit number."}), 400

    db = SessionLocal()
    ip = get_client_ip()
    if not check_rate_limit(db, f"otp_verify_ip:{ip}", limit=20, window_seconds=900):
        return jsonify({"error": "Too many verification attempts. Try again later."}), 429

    now = utcnow()
    otp_row = (
        db.query(EmailOTP)
        .filter(EmailOTP.email == email, EmailOTP.consumed_at.is_(None))
        .order_by(EmailOTP.created_at.desc())
        .first()
    )
    if not otp_row:
        return jsonify({"error": "No active OTP found. Request a new code."}), 400

    if as_utc(otp_row.expires_at) < now:
        otp_row.consumed_at = now
        db.commit()
        return jsonify({"error": "OTP expired. Please request a new code."}), 400

    if otp_row.attempts >= otp_row.max_attempts:
        otp_row.consumed_at = now
        db.commit()
        return jsonify({"error": "Maximum incorrect attempts exceeded. Request a new OTP."}), 429

    if not verify_otp_hash(email, code, otp_row.salt, otp_row.otp_hash):
        otp_row.attempts += 1
        if otp_row.attempts >= otp_row.max_attempts:
            otp_row.consumed_at = now
        db.commit()
        left = max(0, otp_row.max_attempts - otp_row.attempts)
        log_audit(db, "otp_failed", detail=f"{email}:attempts={otp_row.attempts}")
        return jsonify({"error": f"Invalid OTP code. {left} attempts remaining."}), 401

    # Valid OTP -> atomically claim single-use consumption across concurrent requests
    claimed = (
        db.query(EmailOTP)
        .filter(EmailOTP.id == otp_row.id, EmailOTP.consumed_at.is_(None))
        .update({"consumed_at": now}, synchronize_session=False)
    )
    if claimed != 1:
        db.rollback()
        return jsonify({"error": "OTP already consumed. Request a new code."}), 400

    user = db.query(User).filter(User.email == email).first()
    if not user:
        fallback_name = display_name or email.split("@")[0][:30].replace(".", " ").title()
        user = User(
            email=email,
            name=fallback_name,
            email_verified=True,
            role="trader",
            plan="free",
            paper_capital=Config.DEFAULT_PAPER_CAPITAL,
            paper_cash=Config.DEFAULT_PAPER_CAPITAL,
            created_at=now,
            last_login_at=now,
        )
        db.add(user)
    else:
        if not user.is_active:
            db.commit()
            return jsonify({"error": "Account disabled."}), 403
        user.email_verified = True
        user.last_login_at = now
        if display_name and (not user.name or user.name == "Trader"):
            user.name = display_name

    db.commit()
    csrf = login_user_session(user)
    log_audit(db, "login_otp", user_id=user.id, detail=email)
    return jsonify({
        "ok": True,
        "user": serialize_user(user),
        "csrf_token": csrf,
    })


# ---------------------------------------------------------------------------
# Google OAuth 2.0 Sign-In / Sign-Up
# ---------------------------------------------------------------------------

def _google_redirect_uri() -> str:
    return url_for("auth.google_callback", _external=True)


@auth_bp.route("/auth/google/start")
def google_start():
    next_url = is_safe_next_url(request.args.get("next", "/"))
    if not (Config.GOOGLE_CLIENT_ID and Config.GOOGLE_CLIENT_SECRET):
        return redirect("/login?" + urlencode({"error": "google_not_configured", "next": next_url}))

    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    session["oauth_state"] = state
    session["oauth_nonce"] = nonce
    session["oauth_next"] = next_url

    params = {
        "client_id": Config.GOOGLE_CLIENT_ID,
        "redirect_uri": _google_redirect_uri(),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "prompt": "select_account",
    }
    return redirect("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params))


@auth_bp.route("/auth/google/callback")
def google_callback():
    next_url = is_safe_next_url(session.pop("oauth_next", "/"))
    expected_state = session.pop("oauth_state", None)
    expected_nonce = session.pop("oauth_nonce", None)

    if request.args.get("error"):
        return redirect(f"/login?error=google_cancelled&next={next_url}")

    provided_state = request.args.get("state", "")
    code = request.args.get("code", "")
    if not expected_state or not provided_state or not hmac.compare_digest(expected_state, provided_state):
        return redirect("/login?error=oauth_state_mismatch")
    if not code:
        return redirect("/login?error=oauth_missing_code")

    if not (Config.GOOGLE_CLIENT_ID and Config.GOOGLE_CLIENT_SECRET):
        return redirect("/login?error=google_not_configured")

    try:
        token_resp = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": Config.GOOGLE_CLIENT_ID,
                "client_secret": Config.GOOGLE_CLIENT_SECRET,
                "redirect_uri": _google_redirect_uri(),
                "grant_type": "authorization_code",
            },
            timeout=10,
        )
        token_resp.raise_for_status()
        tokens = token_resp.json()
        raw_id_token = tokens.get("id_token")
        if not raw_id_token:
            raise ValueError("missing id_token")

        idinfo = google_id_token.verify_oauth2_token(
            raw_id_token,
            google_requests.Request(),
            Config.GOOGLE_CLIENT_ID,
        )
    except Exception as exc:
        logger.warning("Google OAuth token verification failed: %s", exc)
        return redirect("/login?error=google_verify_failed")

    token_nonce = idinfo.get("nonce", "")
    if not expected_nonce or not token_nonce or not hmac.compare_digest(expected_nonce, token_nonce):
        return redirect("/login?error=oauth_nonce_mismatch")

    if not idinfo.get("email_verified"):
        return redirect("/login?error=google_email_unverified")

    email = normalize_email(idinfo.get("email", ""))
    sub = str(idinfo.get("sub") or "").strip()
    if not is_valid_email(email) or not sub:
        return redirect("/login?error=google_invalid_profile")

    name = sanitize_text(idinfo.get("name") or email.split("@")[0], max_len=80, default="Trader")
    avatar = sanitize_text(idinfo.get("picture") or "", max_len=500, default="")

    db = SessionLocal()
    now = utcnow()
    user = db.query(User).filter(User.google_sub == sub).first()
    if not user:
        user = db.query(User).filter(User.email == email).first()
    if not user:
        user = User(
            email=email,
            name=name,
            avatar_url=avatar or None,
            google_sub=sub,
            email_verified=True,
            role="trader",
            plan="free",
            paper_capital=Config.DEFAULT_PAPER_CAPITAL,
            paper_cash=Config.DEFAULT_PAPER_CAPITAL,
            created_at=now,
            last_login_at=now,
        )
        db.add(user)
    else:
        if not user.is_active:
            return redirect("/login?error=account_disabled")
        user.google_sub = sub
        user.email_verified = True
        user.last_login_at = now
        if name and (not user.name or user.name == "Trader"):
            user.name = name
        if avatar:
            user.avatar_url = avatar

    db.commit()
    login_user_session(user)
    log_audit(db, "login_google", user_id=user.id, detail=email)
    return redirect(next_url)
