"""Option D Engine: Educator White-Label Cohorts, Student Enrollment & Leaderboards."""

from __future__ import annotations

import csv
import io
import math
import secrets
from flask import Blueprint, Response, jsonify, redirect, request

from auth import get_current_user, login_required
from db import Batch, BatchMember, JournalTrade, PaperPosition, SessionLocal, User, as_utc, utcnow
from security import (
    is_valid_hex_color,
    is_valid_invite_code,
    log_audit,
    require_csrf,
    sanitize_text,
)

batches_bp = Blueprint("batches", __name__)


def _csv_safe(val) -> str:
    s = str(val if val is not None else "")
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def _generate_invite_code(db) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    for _ in range(12):
        suffix = "".join(secrets.choice(alphabet) for _ in range(6))
        code = f"MM-{suffix}"
        if not db.query(Batch).filter(Batch.invite_code == code).first():
            return code
    return f"MM-{secrets.token_hex(4).upper()}"


def _serialize_batch(db, b: Batch, user_id: int) -> dict:
    member_count = (
        db.query(BatchMember)
        .filter(BatchMember.batch_id == b.id, BatchMember.is_active.is_(True))
        .count()
    )
    return {
        "id": b.id,
        "name": b.name,
        "org_name": b.org_name,
        "brand_color": b.brand_color,
        "invite_code": b.invite_code,
        "starting_capital": round(b.starting_capital, 2),
        "max_students": b.max_students,
        "member_count": member_count,
        "is_active": bool(b.is_active),
        "is_owner": b.owner_id == user_id,
        "created_at": as_utc(b.created_at).isoformat(),
    }


def _compute_leaderboard(db, batch: Batch) -> list[dict]:
    members = (
        db.query(BatchMember, User)
        .join(User, User.id == BatchMember.user_id)
        .filter(BatchMember.batch_id == batch.id, BatchMember.is_active.is_(True))
        .all()
    )
    trades = (
        db.query(JournalTrade)
        .filter(JournalTrade.batch_id == batch.id, JournalTrade.is_replay.is_(False))
        .all()
    )
    by_user: dict[int, list[JournalTrade]] = {}
    for t in trades:
        by_user.setdefault(t.user_id, []).append(t)

    rows = []
    for m, u in members:
        utrades = by_user.get(u.id, [])
        net_pnl = sum(t.net_pnl for t in utrades)
        wins = [t for t in utrades if t.net_pnl > 0]
        losses = [t for t in utrades if t.net_pnl <= 0]
        gross_win = sum(t.net_pnl for t in wins)
        gross_loss = abs(sum(t.net_pnl for t in losses))
        win_rate = (len(wins) / len(utrades) * 100.0) if utrades else 0.0
        pf = (gross_win / gross_loss) if gross_loss > 0 else (99.9 if gross_win > 0 else 0.0)
        ret_pct = (net_pnl / m.batch_capital * 100.0) if m.batch_capital > 0 else 0.0
        rows.append({
            "user_id": u.id,
            "name": u.name,
            "capital": round(m.batch_capital, 2),
            "cash": round(m.batch_cash, 2),
            "net_pnl": round(net_pnl, 2),
            "return_pct": round(ret_pct, 2),
            "win_rate_pct": round(win_rate, 2),
            "profit_factor": round(pf, 2),
            "total_trades": len(utrades),
        })

    rows.sort(key=lambda r: (-r["return_pct"], -r["win_rate_pct"], r["name"].lower()))
    for idx, r in enumerate(rows, start=1):
        r["rank"] = idx
    return rows


@batches_bp.route("/join/<code>")
def join_invite_redirect(code: str):
    cleaned = code.strip().upper()
    if not is_valid_invite_code(cleaned):
        return redirect("/?error=invalid_invite_code")
    user = get_current_user()
    if not user:
        return redirect(f"/login?next=/join/{cleaned}")
    return redirect(f"/?join={cleaned}")


@batches_bp.route("/api/batches/mine")
@login_required
def api_batches_mine():
    user = get_current_user()
    db = SessionLocal()
    u = db.query(User).filter(User.id == user.id).first()

    owned = (
        db.query(Batch)
        .filter(Batch.owner_id == u.id)
        .order_by(Batch.created_at.desc())
        .all()
    )
    joined_rows = (
        db.query(Batch, BatchMember)
        .join(BatchMember, BatchMember.batch_id == Batch.id)
        .filter(BatchMember.user_id == u.id, BatchMember.is_active.is_(True), Batch.is_active.is_(True))
        .order_by(BatchMember.joined_at.desc())
        .all()
    )

    return jsonify({
        "active_batch_id": u.active_batch_id,
        "owned": [_serialize_batch(db, b, u.id) for b in owned],
        "joined": [
            {
                **_serialize_batch(db, b, u.id),
                "cash": round(m.batch_cash, 2),
                "capital": round(m.batch_capital, 2),
            }
            for b, m in joined_rows
        ],
    })


@batches_bp.route("/api/batches", methods=["POST"])
@login_required
@require_csrf
def api_create_batch():
    user = get_current_user()
    db = SessionLocal()
    u = db.query(User).filter(User.id == user.id).first()
    limits = u.plan_limits()

    if limits["max_batches"] <= 0:
        return jsonify({
            "error": "Creating white-label cohorts requires the Educator / Institute plan.",
            "code": "upgrade_required",
        }), 403

    active_owned = db.query(Batch).filter(Batch.owner_id == u.id, Batch.is_active.is_(True)).count()
    if active_owned >= limits["max_batches"]:
        return jsonify({
            "error": f"Active cohort limit ({limits['max_batches']}) reached on your current plan.",
        }), 403

    data = request.get_json(silent=True) or {}
    name = sanitize_text(data.get("name", ""), max_len=100)
    org_name = sanitize_text(data.get("org_name", ""), max_len=100, default=name or "Trading Academy")
    brand_color = str(data.get("brand_color") or "#3b82f6").strip()

    if not name or len(name) < 3:
        return jsonify({"error": "Cohort name must be at least 3 characters."}), 400
    if not is_valid_hex_color(brand_color):
        brand_color = "#3b82f6"

    try:
        starting_capital = float(data.get("starting_capital", 1_000_000))
    except (TypeError, ValueError):
        starting_capital = 1_000_000.0
    if not math.isfinite(starting_capital) or starting_capital < 10_000 or starting_capital > 100_000_000:
        return jsonify({"error": "Starting virtual capital must be between ₹10,000 and ₹10,00,00,000."}), 400

    code = _generate_invite_code(db)
    batch = Batch(
        owner_id=u.id,
        name=name,
        org_name=org_name,
        brand_color=brand_color,
        invite_code=code,
        starting_capital=starting_capital,
        max_students=limits["max_students_per_batch"],
        is_active=True,
        created_at=utcnow(),
    )
    db.add(batch)
    db.flush()

    # Enroll owner cleanly so they can also demo/trade inside the cohort
    db.add(BatchMember(
        batch_id=batch.id,
        user_id=u.id,
        batch_capital=starting_capital,
        batch_cash=starting_capital,
        joined_at=utcnow(),
        is_active=True,
    ))
    u.active_batch_id = batch.id
    db.commit()
    log_audit(db, "batch_created", user_id=u.id, detail=f"batch={batch.id},code={code}")

    return jsonify({"ok": True, "batch": _serialize_batch(db, batch, u.id)})


@batches_bp.route("/api/batches/join", methods=["POST"])
@login_required
@require_csrf
def api_join_batch():
    user = get_current_user()
    db = SessionLocal()
    u = db.query(User).filter(User.id == user.id).first()

    data = request.get_json(silent=True) or {}
    code = str(data.get("invite_code") or "").strip().upper()
    if not is_valid_invite_code(code):
        return jsonify({"error": "Invalid invite code format."}), 400

    batch = db.query(Batch).filter(Batch.invite_code == code).first()
    if not batch or not batch.is_active:
        return jsonify({"error": "Cohort not found or currently paused."}), 404

    existing = (
        db.query(BatchMember)
        .filter(BatchMember.batch_id == batch.id, BatchMember.user_id == u.id)
        .first()
    )
    if existing:
        existing.is_active = True
        u.active_batch_id = batch.id
        db.commit()
        return jsonify({"ok": True, "batch": _serialize_batch(db, batch, u.id)})

    current_count = (
        db.query(BatchMember)
        .filter(BatchMember.batch_id == batch.id, BatchMember.is_active.is_(True))
        .count()
    )
    if current_count >= batch.max_students:
        return jsonify({"error": "This cohort has reached its maximum student capacity."}), 403

    db.add(BatchMember(
        batch_id=batch.id,
        user_id=u.id,
        batch_capital=batch.starting_capital,
        batch_cash=batch.starting_capital,
        joined_at=utcnow(),
        is_active=True,
    ))
    u.active_batch_id = batch.id
    db.commit()
    log_audit(db, "batch_joined", user_id=u.id, detail=f"batch={batch.id},code={code}")
    return jsonify({"ok": True, "batch": _serialize_batch(db, batch, u.id)})


@batches_bp.route("/api/batches/<int:batch_id>/activate", methods=["POST"])
@login_required
@require_csrf
def api_activate_batch(batch_id: int):
    user = get_current_user()
    db = SessionLocal()
    u = db.query(User).filter(User.id == user.id).first()

    if batch_id == 0:
        u.active_batch_id = None
        db.commit()
        return jsonify({"ok": True, "active_batch_id": None})

    batch = db.query(Batch).filter(Batch.id == batch_id, Batch.is_active.is_(True)).first()
    member = (
        db.query(BatchMember)
        .filter(
            BatchMember.batch_id == batch_id,
            BatchMember.user_id == u.id,
            BatchMember.is_active.is_(True),
        )
        .first()
    )
    if not batch or not member:
        return jsonify({"error": "You are not an active member of this cohort."}), 403

    u.active_batch_id = batch.id
    db.commit()
    return jsonify({"ok": True, "active_batch_id": batch.id})


@batches_bp.route("/api/batches/<int:batch_id>/leaderboard")
@login_required
def api_batch_leaderboard(batch_id: int):
    user = get_current_user()
    db = SessionLocal()
    batch = db.query(Batch).filter(Batch.id == batch_id).first()
    if not batch:
        return jsonify({"error": "Cohort not found."}), 404

    is_member = (
        db.query(BatchMember)
        .filter(
            BatchMember.batch_id == batch.id,
            BatchMember.user_id == user.id,
            BatchMember.is_active.is_(True),
        )
        .first()
    )
    if batch.owner_id != user.id and not is_member:
        return jsonify({"error": "Access denied to this cohort leaderboard."}), 403

    rows = _compute_leaderboard(db, batch)
    return jsonify({
        "batch": _serialize_batch(db, batch, user.id),
        "leaderboard": rows,
    })


@batches_bp.route("/api/batches/<int:batch_id>/reset", methods=["POST"])
@login_required
@require_csrf
def api_reset_batch(batch_id: int):
    user = get_current_user()
    db = SessionLocal()
    batch = db.query(Batch).filter(Batch.id == batch_id, Batch.owner_id == user.id).first()
    if not batch:
        return jsonify({"error": "Only the cohort educator can reset this competition."}), 403

    db.query(PaperPosition).filter(PaperPosition.batch_id == batch.id).delete(synchronize_session=False)
    db.query(JournalTrade).filter(JournalTrade.batch_id == batch.id).delete(synchronize_session=False)
    db.query(BatchMember).filter(BatchMember.batch_id == batch.id).update(
        {"batch_capital": batch.starting_capital, "batch_cash": batch.starting_capital},
        synchronize_session=False,
    )
    db.commit()
    log_audit(db, "batch_reset", user_id=user.id, detail=f"batch={batch.id}")
    return jsonify({"ok": True})


@batches_bp.route("/api/batches/<int:batch_id>/toggle", methods=["POST"])
@login_required
@require_csrf
def api_toggle_batch(batch_id: int):
    user = get_current_user()
    db = SessionLocal()
    batch = db.query(Batch).filter(Batch.id == batch_id, Batch.owner_id == user.id).first()
    if not batch:
        return jsonify({"error": "Only the cohort educator can update this cohort."}), 403

    batch.is_active = not batch.is_active
    if not batch.is_active:
        db.query(User).filter(User.active_batch_id == batch.id).update(
            {"active_batch_id": None}, synchronize_session=False
        )
    db.commit()
    return jsonify({"ok": True, "is_active": bool(batch.is_active)})


@batches_bp.route("/api/batches/<int:batch_id>/leaderboard.csv")
@login_required
def api_batch_leaderboard_csv(batch_id: int):
    user = get_current_user()
    db = SessionLocal()
    batch = db.query(Batch).filter(Batch.id == batch_id, Batch.owner_id == user.id).first()
    if not batch:
        return jsonify({"error": "Only the cohort educator can export leaderboard CSV."}), 403

    rows = _compute_leaderboard(db, batch)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Rank", "Trader Name", "Starting Capital", "Cash", "Net PnL", "Return %", "Win Rate %", "Profit Factor", "Trades"])
    for r in rows:
        writer.writerow([
            r["rank"],
            _csv_safe(r["name"]),
            r["capital"],
            r["cash"],
            r["net_pnl"],
            r["return_pct"],
            r["win_rate_pct"],
            r["profit_factor"],
            r["total_trades"],
        ])
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=cohort-{batch.invite_code}.csv"},
    )
