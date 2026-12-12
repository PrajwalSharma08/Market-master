"""Flask entrypoint for Market Master Lab.

Multi-asset charting, backtesting, bar-by-bar replay, paper trading,
white-label educator cohorts, Google OAuth, Email OTP, and Instamojo payments.
"""

from __future__ import annotations

import json
import logging
import netrc  # noqa: F401 — pre-import before worker threads start
import os
import socket
import threading
import time
from datetime import timedelta

import urllib3.util.connection as urllib3_conn
from flask import Flask, jsonify, redirect, render_template, request, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix

import data_source
from auth import auth_bp, get_current_user, login_required, serialize_user
from batches import batches_bp
from config import Config
from data_source import SUPPORTED_INTERVALS
from db import SavedLayout, SessionLocal, init_db, utcnow
from paper_trading import paper_bp
from payments import payments_bp
from security import (
    apply_security_headers,
    get_csrf_token,
    is_valid_symbol,
    require_csrf,
    sanitize_text,
)
from symbol_index import INDEX as SYMBOL_INDEX

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def create_app() -> Flask:
    if Config.IS_PRODUCTION:
        # Cloud containers like Render Free Tier lack outbound IPv6 routing; force IPv4 to avoid 60s DNS/connect stalls.
        urllib3_conn.allowed_gai_family = lambda: socket.AF_INET

    flask_app = Flask(__name__, static_folder="static", template_folder="templates")
    flask_app.wsgi_app = ProxyFix(flask_app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    flask_app.config["SECRET_KEY"] = Config.SECRET_KEY
    flask_app.config["SESSION_COOKIE_NAME"] = Config.SESSION_COOKIE_NAME
    flask_app.config["SESSION_COOKIE_HTTPONLY"] = Config.SESSION_COOKIE_HTTPONLY
    flask_app.config["SESSION_COOKIE_SAMESITE"] = Config.SESSION_COOKIE_SAMESITE
    flask_app.config["SESSION_COOKIE_SECURE"] = Config.SESSION_COOKIE_SECURE
    flask_app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=7)
    flask_app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024  # 1 MB request safety cap

    init_db()

    flask_app.register_blueprint(auth_bp)
    flask_app.register_blueprint(payments_bp)
    flask_app.register_blueprint(paper_bp)
    flask_app.register_blueprint(batches_bp)

    @flask_app.before_request
    def _lazy_bootstrap():
        _bootstrap_once()

    @flask_app.teardown_appcontext
    def _shutdown_session(_exc=None):
        SessionLocal.remove()

    @flask_app.after_request
    def _security_headers(response):
        return apply_security_headers(response)

    # -----------------------------------------------------------------------
    # Pages
    # -----------------------------------------------------------------------

    def _template_ctx() -> dict:
        user = get_current_user()
        return {
            "current_user": serialize_user(user),
            "csrf_token": get_csrf_token(),
            "business_name": Config.BUSINESS_NAME,
            "support_email": Config.SUPPORT_EMAIL,
            "google_enabled": bool(Config.GOOGLE_CLIENT_ID and Config.GOOGLE_CLIENT_SECRET),
        }

    @flask_app.route("/")
    def index():
        return render_template("index.html", intervals=SUPPORTED_INTERVALS, **_template_ctx())

    @flask_app.route("/login")
    def login_page():
        if get_current_user():
            return redirect("/")
        return render_template("login.html", **_template_ctx())

    @flask_app.route("/pricing")
    def pricing_page():
        return render_template("pricing.html", **_template_ctx())

    @flask_app.route("/journal")
    def journal_page():
        if not get_current_user():
            return redirect("/login?next=/journal")
        return render_template("journal.html", **_template_ctx())

    @flask_app.route("/educator")
    def educator_page():
        if not get_current_user():
            return redirect("/login?next=/educator")
        return render_template("educator.html", **_template_ctx())

    @flask_app.route("/download")
    def download_page():
        return render_template("download.html", **_template_ctx())

    @flask_app.route("/privacy")
    def privacy_page():
        return render_template("privacy.html", **_template_ctx())

    @flask_app.route("/terms")
    def terms_page():
        return render_template("terms.html", **_template_ctx())

    @flask_app.route("/refund")
    def refund_page():
        return render_template("refund.html", **_template_ctx())

    @flask_app.route("/MarketMaster.apk")
    def download_apk():
        static_dir = os.path.join(flask_app.root_path, "static")
        apk_path = os.path.join(static_dir, "MarketMaster.apk")
        if os.path.isfile(apk_path) and os.path.getsize(apk_path) > 10_000:
            return send_from_directory(
                static_dir,
                "MarketMaster.apk",
                as_attachment=True,
                mimetype="application/vnd.android.package-archive",
            )
        return redirect("/download")

    @flask_app.route("/healthz")
    def healthz():
        from sqlalchemy import text
        db = SessionLocal()
        try:
            db.execute(text("SELECT 1"))
            dialect = db.bind.dialect.name if db.bind else "unknown"
            return jsonify({"status": "ok", "service": "market-master-lab", "db": dialect})
        except Exception as exc:
            logger.error("Healthz DB check failed: %s", exc)
            return jsonify({"status": "error", "service": "market-master-lab"}), 503

    # -----------------------------------------------------------------------
    # Cloud Workspace Layout Persistence
    # -----------------------------------------------------------------------

    @flask_app.route("/api/layout", methods=["GET", "POST"])
    @login_required
    def api_layout():
        user = get_current_user()
        db = SessionLocal()
        limits = user.plan_limits()

        if request.method == "GET":
            row = db.query(SavedLayout).filter(SavedLayout.user_id == user.id).first()
            if not row:
                return jsonify({"pane_count": min(4, limits["max_panes"]), "panes": []})
            try:
                panes = json.loads(row.panes_json or "[]")
            except ValueError:
                panes = []
            return jsonify({
                "pane_count": min(row.pane_count, limits["max_panes"]),
                "panes": panes[:limits["max_panes"]],
            })

        # POST
        from security import verify_csrf_request
        if not verify_csrf_request():
            return jsonify({"error": "Invalid or missing CSRF token."}), 403

        data = request.get_json(silent=True) or {}
        try:
            count = int(data.get("pane_count", 2))
        except (TypeError, ValueError):
            count = 2
        if count not in (1, 2, 4, 6, 8):
            count = 2
        if count > limits["max_panes"]:
            return jsonify({
                "error": f"Your {limits['tier'].title()} plan supports up to {limits['max_panes']} chart panes. Upgrade to unlock 4–8 panes.",
                "code": "upgrade_required",
                "max_panes": limits["max_panes"],
            }), 403

        raw_panes = data.get("panes")
        clean_panes = []
        if isinstance(raw_panes, list):
            for p in raw_panes[:8]:
                if not isinstance(p, dict):
                    continue
                src = sanitize_text(p.get("source", "hyperliquid"), 20, "hyperliquid").lower()
                sym = sanitize_text(p.get("symbol", "BTC"), 32, "BTC").upper()
                iv = sanitize_text(p.get("interval", "5m"), 10, "5m")
                if src in ("hyperliquid", "yfinance", "forex") and is_valid_symbol(sym) and iv in SUPPORTED_INTERVALS:
                    clean_panes.append({
                        "source": src,
                        "symbol": sym,
                        "interval": iv,
                        "indicators": p.get("indicators") if isinstance(p.get("indicators"), list) else [],
                    })

        row = db.query(SavedLayout).filter(SavedLayout.user_id == user.id).first()
        if not row:
            row = SavedLayout(user_id=user.id)
            db.add(row)
        row.pane_count = count
        row.panes_json = json.dumps(clean_panes)[:12000]
        row.updated_at = utcnow()
        db.commit()
        return jsonify({"ok": True, "pane_count": count})

    # -----------------------------------------------------------------------
    # Market Data JSON API
    # -----------------------------------------------------------------------

    @flask_app.route("/api/sources")
    def api_sources():
        return jsonify({
            "sources": data_source.list_sources(),
            "intervals": list(SUPPORTED_INTERVALS),
        })

    @flask_app.route("/api/symbols")
    def api_symbols():
        source = request.args.get("source", "").strip().lower()
        query = sanitize_text(request.args.get("q", ""), max_len=64)
        try:
            limit = int(request.args.get("limit", "50"))
        except ValueError:
            limit = 50
        limit = max(1, min(limit, 200))

        if not source:
            return jsonify({"error": "source is required"}), 400

        matches = SYMBOL_INDEX.search(source, query, limit=limit)
        return jsonify({"matches": matches})

    @flask_app.route("/api/history")
    def api_history():
        source = request.args.get("source", "").strip().lower()
        symbol = request.args.get("symbol", "").strip().upper()
        interval = request.args.get("interval", "").strip()
        try:
            lookback = int(request.args.get("lookback", "500"))
        except ValueError:
            lookback = 500
        lookback = max(10, min(lookback, 2000))

        if not source or not symbol or not interval:
            return jsonify({"error": "source, symbol, interval are required"}), 400
        if not is_valid_symbol(symbol):
            return jsonify({"error": "invalid symbol format"}), 400
        if interval not in SUPPORTED_INTERVALS:
            return jsonify({"error": f"unsupported interval: {interval}"}), 400

        try:
            src = data_source.get(source)
        except KeyError:
            return jsonify({"error": f"unknown source: {source}"}), 404

        try:
            bars = src.history(symbol, interval, lookback)
        except Exception as exc:
            logger.warning("history fetch error source=%s symbol=%s: %s", source, symbol, exc)
            return jsonify({"error": "Upstream market feed temporarily unavailable."}), 502

        return jsonify({
            "source": source,
            "symbol": symbol,
            "interval": interval,
            "bars": [b.to_dict() for b in bars],
        })

    @flask_app.route("/api/quote")
    def api_quote():
        source = request.args.get("source", "").strip().lower()
        symbol = request.args.get("symbol", "").strip().upper()
        interval = request.args.get("interval", "").strip()

        if not source or not symbol or not interval:
            return jsonify({"error": "source, symbol, interval are required"}), 400
        if not is_valid_symbol(symbol):
            return jsonify({"error": "invalid symbol format"}), 400
        if interval not in SUPPORTED_INTERVALS:
            return jsonify({"error": f"unsupported interval: {interval}"}), 400

        try:
            src = data_source.get(source)
        except KeyError:
            return jsonify({"error": f"unknown source: {source}"}), 404

        try:
            bar = src.quote(symbol, interval)
        except Exception as exc:
            logger.warning("quote fetch error source=%s symbol=%s: %s", source, symbol, exc)
            return jsonify({"error": "Upstream market quote temporarily unavailable."}), 502

        return jsonify({
            "source": source,
            "symbol": symbol,
            "interval": interval,
            "bar": bar.to_dict() if bar else None,
        })

    return flask_app


# ---------------------------------------------------------------------------
# Hyperliquid universe bootstrap (background thread, non-blocking)
# ---------------------------------------------------------------------------

_HL_REFRESH_SECS = 6 * 60 * 60
_BOOTSTRAPPED = False
_BOOT_LOCK = threading.Lock()


def _refresh_hyperliquid_universe() -> None:
    try:
        hl = data_source.get("hyperliquid")
    except KeyError:
        return
    rows = hl.fetch_meta() if hasattr(hl, "fetch_meta") else []
    if rows:
        SYMBOL_INDEX.set_dynamic("hyperliquid", rows)


def _hl_loop() -> None:
    while True:
        _refresh_hyperliquid_universe()
        time.sleep(_HL_REFRESH_SECS)


def _bootstrap_once() -> None:
    global _BOOTSTRAPPED
    if _BOOTSTRAPPED or os.environ.get("DISABLE_HL_BOOTSTRAP") == "1":
        return
    with _BOOT_LOCK:
        if _BOOTSTRAPPED:
            return
        _BOOTSTRAPPED = True
        threading.Thread(target=_hl_loop, name="hl-meta-refresh", daemon=True).start()


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
