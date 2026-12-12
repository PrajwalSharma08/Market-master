"""Instamojo Payment Gateway & Subscription Plan Management."""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

import requests
from flask import Blueprint, jsonify, redirect, request, url_for

from auth import get_current_user, login_required
from config import Config, PLANS
from db import PaymentTransaction, SessionLocal, User, as_utc, utcnow
from security import check_rate_limit, log_audit, require_csrf, verify_instamojo_mac

logger = logging.getLogger(__name__)
payments_bp = Blueprint("payments", __name__)

_TIER_RANK = {"free": 0, "pro": 1, "educator": 2}


def _instamojo_base() -> str:
    return "https://test.instamojo.com/api/1.1" if Config.INSTAMOJO_SANDBOX else "https://www.instamojo.com/api/1.1"


def _instamojo_headers() -> dict[str, str]:
    return {
        "X-Api-Key": Config.INSTAMOJO_API_KEY,
        "X-Auth-Token": Config.INSTAMOJO_AUTH_TOKEN,
    }


def _is_public_webhook_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return bool(host and host not in {"127.0.0.1", "localhost", "0.0.0.0"})


def _to_decimal(val) -> Decimal:
    try:
        return Decimal(str(val).strip())
    except (InvalidOperation, ValueError, AttributeError):
        return Decimal("-1")


def _activate_plan_for_tx(db, tx: PaymentTransaction, payment_id: str, meta: dict, *, mac_verified: bool = False) -> bool:
    """Idempotently and atomically mark payment completed and upgrade the user's plan."""
    if tx.status == "completed":
        if mac_verified and not tx.mac_verified:
            tx.mac_verified = True
            db.commit()
        return False

    if payment_id:
        dup = db.query(PaymentTransaction).filter(
            PaymentTransaction.payment_id == payment_id,
            PaymentTransaction.id != tx.id,
        ).first()
        if dup:
            log_audit(db, "payment_duplicate_id_blocked", user_id=tx.user_id, detail=f"tx={tx.id},pid={payment_id}")
            return False

    spec = PLANS.get(tx.plan_code)
    if not spec or spec.duration_days <= 0:
        return False

    now = utcnow()
    claimed = (
        db.query(PaymentTransaction)
        .filter(PaymentTransaction.id == tx.id, PaymentTransaction.status != "completed")
        .update({"status": "completed", "paid_at": now}, synchronize_session=False)
    )
    if claimed != 1:
        db.rollback()
        return False

    user = db.query(User).filter(User.id == tx.user_id).first()
    if not user:
        db.rollback()
        return False

    current_tier = user.effective_tier()
    current_exp = as_utc(user.plan_expires_at)

    if current_tier == spec.tier and current_exp and current_exp > now:
        new_expiry = current_exp + timedelta(days=spec.duration_days)
    else:
        new_expiry = now + timedelta(days=spec.duration_days)

    if _TIER_RANK.get(spec.tier, 0) >= _TIER_RANK.get(current_tier, 0):
        user.plan = spec.tier
        user.plan_expires_at = new_expiry
    elif current_exp and new_expiry > current_exp:
        user.plan_expires_at = new_expiry

    if spec.tier == "educator" and user.role == "trader":
        user.role = "educator"

    tx.status = "completed"
    tx.payment_id = payment_id[:128] if payment_id else tx.payment_id
    tx.paid_at = now
    if mac_verified:
        tx.mac_verified = True
    tx.raw_meta_json = json.dumps(meta, default=str)[:4000]
    db.commit()

    log_audit(db, "plan_activated", user_id=user.id, detail=f"plan={spec.code},tx={tx.id},payment={payment_id}")
    return True


@payments_bp.route("/api/plans")
def api_plans():
    user = get_current_user()
    catalog = [
        {
            "code": p.code,
            "tier": p.tier,
            "name": p.name,
            "price_inr": p.price_inr,
            "duration_days": p.duration_days,
            "max_panes": p.max_panes,
            "replay_enabled": p.replay_enabled,
            "max_batches": p.max_batches,
            "max_students_per_batch": p.max_students_per_batch,
            "description": p.description,
        }
        for p in PLANS.values()
    ]
    return jsonify({
        "plans": catalog,
        "instamojo_configured": bool(Config.INSTAMOJO_API_KEY and Config.INSTAMOJO_AUTH_TOKEN and Config.INSTAMOJO_SALT),
        "sandbox": Config.INSTAMOJO_SANDBOX,
        "current_tier": user.effective_tier() if user else "free",
        "limits": user.plan_limits() if user else None,
    })


@payments_bp.route("/api/payments/history")
@login_required
def api_payment_history():
    user = get_current_user()
    db = SessionLocal()
    rows = (
        db.query(PaymentTransaction)
        .filter(PaymentTransaction.user_id == user.id)
        .order_by(PaymentTransaction.created_at.desc())
        .limit(30)
        .all()
    )
    return jsonify({
        "transactions": [
            {
                "id": r.id,
                "plan_code": r.plan_code,
                "amount_inr": r.amount_inr,
                "status": r.status,
                "payment_request_id": r.payment_request_id,
                "payment_id": r.payment_id,
                "created_at": as_utc(r.created_at).isoformat(),
                "paid_at": as_utc(r.paid_at).isoformat() if r.paid_at else None,
            }
            for r in rows
        ]
    })


@payments_bp.route("/api/payments/instamojo/create", methods=["POST"])
@login_required
@require_csrf
def api_instamojo_create():
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    plan_code = str(data.get("plan_code") or "").strip()

    spec = PLANS.get(plan_code)
    if not spec or spec.price_inr <= 0:
        return jsonify({"error": "Invalid subscription plan selected."}), 400

    current_tier = user.effective_tier()
    if _TIER_RANK.get(spec.tier, 0) < _TIER_RANK.get(current_tier, 0):
        return jsonify({
            "error": f"You already have an active {current_tier.title()} plan, which includes all {spec.tier.title()} features.",
        }), 400

    if not (Config.INSTAMOJO_API_KEY and Config.INSTAMOJO_AUTH_TOKEN and Config.INSTAMOJO_SALT):
        return jsonify({
            "error": "Instamojo keys are not configured yet. Set INSTAMOJO_API_KEY, INSTAMOJO_AUTH_TOKEN, and INSTAMOJO_SALT.",
            "code": "instamojo_not_configured",
        }), 503

    db = SessionLocal()
    if not check_rate_limit(db, f"pay_create:{user.id}", limit=10, window_seconds=3600):
        return jsonify({"error": "Too many checkout attempts. Please wait before retrying."}), 429

    redirect_url = url_for("payments.instamojo_callback", _external=True)
    webhook_url = url_for("payments.instamojo_webhook", _external=True)

    payload = {
        "purpose": f"{Config.BUSINESS_NAME} - {spec.name}",
        "amount": str(spec.price_inr),
        "buyer_name": user.name[:80],
        "email": user.email,
        "redirect_url": redirect_url,
        "allow_repeated_payments": "False",
        "send_email": "False",
        "send_sms": "False",
    }
    if _is_public_webhook_url(webhook_url):
        payload["webhook"] = webhook_url

    try:
        resp = requests.post(
            f"{_instamojo_base()}/payment-requests/",
            headers=_instamojo_headers(),
            data=payload,
            timeout=15,
        )
        body = resp.json() if resp.content else {}
    except Exception as exc:
        logger.exception("Instamojo API error: %s", exc)
        return jsonify({"error": "Payment gateway unreachable. Try again shortly."}), 502

    if not resp.ok or not body.get("success"):
        err_msg = body.get("message") or "Instamojo rejected the payment request."
        log_audit(db, "payment_create_failed", user_id=user.id, detail=str(err_msg)[:300])
        return jsonify({"error": str(err_msg)}), 502

    pr = body.get("payment_request") or {}
    pr_id = str(pr.get("id") or "").strip()
    longurl = str(pr.get("longurl") or "").strip()
    if not pr_id or not longurl:
        return jsonify({"error": "Malformed response from Instamojo."}), 502

    tx = PaymentTransaction(
        user_id=user.id,
        plan_code=spec.code,
        amount_inr=float(spec.price_inr),
        provider="instamojo",
        payment_request_id=pr_id,
        longurl=longurl,
        status="pending",
        created_at=utcnow(),
    )
    db.add(tx)
    db.commit()
    log_audit(db, "payment_initiated", user_id=user.id, detail=f"plan={spec.code},pr={pr_id}")

    return jsonify({
        "ok": True,
        "payment_url": longurl,
        "payment_request_id": pr_id,
    })


@payments_bp.route("/payments/instamojo/callback")
def instamojo_callback():
    """Browser redirect target after Instamojo checkout — verifies server-to-server!"""
    pr_id = (request.args.get("payment_request_id") or "").strip()
    payment_id = (request.args.get("payment_id") or "").strip()

    if not pr_id or not payment_id:
        return redirect("/pricing?status=failed&reason=missing_params")

    if not (Config.INSTAMOJO_API_KEY and Config.INSTAMOJO_AUTH_TOKEN):
        return redirect("/pricing?status=failed&reason=gateway_unconfigured")

    db = SessionLocal()
    tx = db.query(PaymentTransaction).filter(PaymentTransaction.payment_request_id == pr_id).first()
    if not tx:
        return redirect("/pricing?status=failed&reason=unknown_order")

    # Never trust browser query parameters; query Instamojo REST API directly
    try:
        resp = requests.get(
            f"{_instamojo_base()}/payment-requests/{pr_id}/{payment_id}/",
            headers=_instamojo_headers(),
            timeout=15,
        )
        body = resp.json() if resp.content else {}
    except Exception as exc:
        logger.warning("Instamojo callback verify failed: %s", exc)
        return redirect("/pricing?status=pending&reason=verify_retry")

    if not resp.ok or not body.get("success"):
        return redirect("/pricing?status=failed&reason=gateway_rejected")

    pr_data = body.get("payment_request") or {}
    pay_data = pr_data.get("payment") or {}
    pay_status = str(pay_data.get("status") or "").strip()
    paid_amount = _to_decimal(pay_data.get("amount") or pr_data.get("amount"))
    expected_amount = _to_decimal(tx.amount_inr)

    if pay_status != "Credit" or paid_amount < expected_amount:
        tx.status = "failed"
        tx.payment_id = payment_id[:128]
        db.commit()
        log_audit(db, "payment_verify_mismatch", user_id=tx.user_id, detail=f"pr={pr_id},status={pay_status},amt={paid_amount}")
        return redirect("/pricing?status=failed&reason=unpaid_or_amount_mismatch")

    _activate_plan_for_tx(db, tx, payment_id, pr_data, mac_verified=False)
    return redirect(f"/pricing?status=success&plan={tx.plan_code}")


@payments_bp.route("/payments/instamojo/webhook", methods=["POST"])
def instamojo_webhook():
    """Server-to-server webhook from Instamojo secured via HMAC-SHA1 MAC verification."""
    db = SessionLocal()
    if not Config.INSTAMOJO_SALT:
        return jsonify({"error": "Webhook salt unconfigured"}), 503

    form_data = request.form.to_dict(flat=True)
    if not verify_instamojo_mac(form_data, Config.INSTAMOJO_SALT):
        log_audit(db, "payment_invalid_mac", detail=str(form_data.get("payment_request_id") or ""))
        return jsonify({"error": "Invalid MAC signature"}), 403

    pr_id = str(form_data.get("payment_request_id") or "").strip()
    payment_id = str(form_data.get("payment_id") or "").strip()
    status = str(form_data.get("status") or "").strip()
    amount = _to_decimal(form_data.get("amount"))

    tx = db.query(PaymentTransaction).filter(PaymentTransaction.payment_request_id == pr_id).first()
    if not tx:
        return jsonify({"error": "Unknown payment request"}), 404

    if status != "Credit":
        if tx.status == "pending":
            tx.status = "failed"
            tx.payment_id = payment_id[:128] if payment_id else None
            tx.mac_verified = True
            db.commit()
        return jsonify({"ok": True, "ignored": status})

    if amount < _to_decimal(tx.amount_inr):
        log_audit(db, "payment_amount_mismatch", user_id=tx.user_id, detail=f"expected={tx.amount_inr},got={amount}")
        return jsonify({"error": "Amount mismatch"}), 400

    _activate_plan_for_tx(db, tx, payment_id, form_data, mac_verified=True)
    return jsonify({"ok": True})
