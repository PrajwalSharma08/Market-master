"""Paper Trading, Bar-by-Bar Replay Trading, Trade Journal & Cloud Backtest History."""

from __future__ import annotations

import csv
import io
import json
import math
from typing import Optional

from flask import Blueprint, Response, jsonify, request

import data_source
from auth import get_current_user, login_required
from config import Config
from db import (
    BacktestRun,
    Batch,
    BatchMember,
    JournalTrade,
    PaperPosition,
    SessionLocal,
    User,
    as_utc,
    utcnow,
)
from security import check_rate_limit, is_valid_symbol, log_audit, require_csrf, sanitize_text

paper_bp = Blueprint("paper", __name__)

_FEE_BPS = 5.0  # 0.05% realistic brokerage/slippage simulation
_VALID_MOODS = {"disciplined", "confident", "fomo", "fearful", "revenge", "neutral"}


def _csv_safe(val) -> str:
    s = str(val if val is not None else "")
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def _resolve_live_price(source: str, symbol: str, interval: str = "1m") -> Optional[float]:
    """Authoritative server-side price lookup so users cannot spoof execution prices."""
    try:
        src = data_source.get(source)
    except KeyError:
        return None
    try:
        bar = src.quote(symbol, "1m")
        if bar and bar.close and math.isfinite(bar.close) and bar.close > 0:
            return float(bar.close)
    except Exception:
        pass
    try:
        bars = src.history(symbol, interval or "5m", 5)
        if bars and bars[-1].close and math.isfinite(bars[-1].close) and bars[-1].close > 0:
            return float(bars[-1].close)
    except Exception:
        pass
    return None


def _resolve_active_context(db, user: User, account_mode: str):
    """Return (batch_id, member_or_none, cash, capital) for personal or active batch trading."""
    if account_mode == "batch" and user.active_batch_id:
        batch = db.query(Batch).filter(Batch.id == user.active_batch_id, Batch.is_active.is_(True)).first()
        member = (
            db.query(BatchMember)
            .filter(
                BatchMember.batch_id == user.active_batch_id,
                BatchMember.user_id == user.id,
                BatchMember.is_active.is_(True),
            )
            .first()
        )
        if batch and member:
            return batch.id, member, float(member.batch_cash), float(member.batch_capital)
    return None, None, float(user.paper_cash), float(user.paper_capital)


@paper_bp.route("/api/paper/portfolio")
@login_required
def api_portfolio():
    user = get_current_user()
    db = SessionLocal()
    u = db.query(User).filter(User.id == user.id).first()

    mode = (request.args.get("mode") or ("batch" if u.active_batch_id else "personal")).strip().lower()
    is_replay = request.args.get("replay", "0") in ("1", "true")
    batch_id, member, cash, capital = _resolve_active_context(db, u, mode)

    pos_q = db.query(PaperPosition).filter(
        PaperPosition.user_id == u.id,
        PaperPosition.is_replay.is_(is_replay),
    )
    if batch_id and not is_replay:
        pos_q = pos_q.filter(PaperPosition.batch_id == batch_id)
    else:
        pos_q = pos_q.filter(PaperPosition.batch_id.is_(None))
    positions = pos_q.order_by(PaperPosition.opened_at.desc()).all()

    j_q = db.query(JournalTrade).filter(
        JournalTrade.user_id == u.id,
        JournalTrade.is_replay.is_(is_replay),
    )
    if batch_id and not is_replay:
        j_q = j_q.filter(JournalTrade.batch_id == batch_id)
    else:
        j_q = j_q.filter(JournalTrade.batch_id.is_(None))
    all_trades = j_q.order_by(JournalTrade.closed_at.desc()).all()
    trades = all_trades[:100]

    total_net = sum(t.net_pnl for t in all_trades)
    wins = [t for t in all_trades if t.net_pnl > 0]
    losses = [t for t in all_trades if t.net_pnl <= 0]
    gross_win = sum(t.net_pnl for t in wins)
    gross_loss = abs(sum(t.net_pnl for t in losses))
    win_rate = (len(wins) / len(all_trades) * 100.0) if all_trades else 0.0
    pf = (gross_win / gross_loss) if gross_loss > 0 else (99.9 if gross_win > 0 else 0.0)

    return jsonify({
        "mode": "replay" if is_replay else ("batch" if batch_id else "personal"),
        "batch_id": batch_id,
        "capital": round(capital, 2),
        "cash": round(cash, 2),
        "stats": {
            "total_trades": len(all_trades),
            "win_rate_pct": round(win_rate, 2),
            "net_pnl": round(total_net, 2),
            "return_pct": round((total_net / capital * 100.0) if capital > 0 else 0.0, 2),
            "profit_factor": round(pf, 2),
        },
        "positions": [
            {
                "id": p.id,
                "source": p.source,
                "symbol": p.symbol,
                "side": p.side,
                "qty": p.qty,
                "avg_entry_price": p.avg_entry_price,
                "stop_loss": p.stop_loss,
                "take_profit": p.take_profit,
                "fees_paid": round(p.fees_paid, 2),
                "strategy_tag": p.strategy_tag,
                "is_replay": p.is_replay,
                "opened_at": as_utc(p.opened_at).isoformat(),
            }
            for p in positions
        ],
        "journal": [
            {
                "id": t.id,
                "source": t.source,
                "symbol": t.symbol,
                "side": t.side,
                "qty": t.qty,
                "entry_price": t.entry_price,
                "exit_price": t.exit_price,
                "gross_pnl": round(t.gross_pnl, 2),
                "fees": round(t.fees, 2),
                "net_pnl": round(t.net_pnl, 2),
                "pnl_pct": round(t.pnl_pct, 2),
                "strategy_tag": t.strategy_tag,
                "mood": t.mood,
                "notes": t.notes,
                "is_replay": t.is_replay,
                "opened_at": as_utc(t.opened_at).isoformat(),
                "closed_at": as_utc(t.closed_at).isoformat(),
            }
            for t in trades
        ],
    })


@paper_bp.route("/api/paper/orders", methods=["POST"])
@login_required
@require_csrf
def api_place_order():
    user = get_current_user()
    db = SessionLocal()
    u = db.query(User).filter(User.id == user.id).first()

    if not check_rate_limit(db, f"paper_order:{u.id}", limit=60, window_seconds=60):
        return jsonify({"error": "Order rate limit exceeded. Slow down slightly."}), 429

    data = request.get_json(silent=True) or {}
    source = str(data.get("source") or "").strip().lower()
    symbol = str(data.get("symbol") or "").strip().upper()
    interval = str(data.get("interval") or "5m").strip()
    side = str(data.get("side") or "").strip().lower()
    is_replay = bool(data.get("is_replay", False))
    mode = str(data.get("mode") or ("batch" if u.active_batch_id else "personal")).strip().lower()
    strategy_tag = sanitize_text(data.get("strategy_tag", "manual"), max_len=60, default="manual")

    if source not in ("hyperliquid", "yfinance", "forex"):
        return jsonify({"error": "Unsupported market source."}), 400
    if not is_valid_symbol(symbol):
        return jsonify({"error": "Invalid symbol format."}), 400
    if side not in ("long", "short"):
        return jsonify({"error": "Side must be 'long' or 'short'."}), 400

    try:
        qty = float(data.get("qty", 0))
    except (TypeError, ValueError):
        qty = 0.0
    if not math.isfinite(qty) or qty <= 0 or qty > 1_000_000:
        return jsonify({"error": "Quantity must be between 0 and 1,000,000."}), 400

    limits = u.plan_limits()
    if is_replay and not limits["replay_enabled"]:
        return jsonify({
            "error": "Bar-by-Bar Replay Trading is a Pro / Cohort feature. Upgrade your plan or join a cohort.",
            "code": "upgrade_required",
        }), 403

    batch_id, member, cash, _capital = _resolve_active_context(db, u, mode if not is_replay else "personal")

    # Free tier personal journal trade + open position quota
    if not is_replay and not batch_id and limits["max_personal_trades"] is not None:
        closed_count = (
            db.query(JournalTrade)
            .filter(JournalTrade.user_id == u.id, JournalTrade.batch_id.is_(None), JournalTrade.is_replay.is_(False))
            .count()
        )
        open_count = (
            db.query(PaperPosition)
            .filter(PaperPosition.user_id == u.id, PaperPosition.batch_id.is_(None), PaperPosition.is_replay.is_(False))
            .count()
        )
        if (closed_count + open_count) >= limits["max_personal_trades"]:
            return jsonify({
                "error": f"Free plan limit of {limits['max_personal_trades']} personal trades reached. Upgrade to Pro for unlimited trades.",
                "code": "upgrade_required",
            }), 403

    # Authoritative price check
    if is_replay:
        try:
            exec_price = float(data.get("replay_price", 0))
        except (TypeError, ValueError):
            exec_price = 0.0
        if not math.isfinite(exec_price) or exec_price <= 0:
            return jsonify({"error": "Invalid replay bar price."}), 400
    else:
        exec_price = _resolve_live_price(source, symbol, interval)
        if exec_price is None:
            return jsonify({"error": f"Could not fetch verified market price for {symbol}. Retry shortly."}), 502

    # Optional SL / TP validation
    stop_loss = None
    take_profit = None
    if data.get("stop_loss") not in (None, ""):
        try:
            stop_loss = float(data["stop_loss"])
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid stop loss value."}), 400
        if not math.isfinite(stop_loss) or stop_loss <= 0:
            return jsonify({"error": "Stop loss must be positive."}), 400
        if side == "long" and stop_loss >= exec_price:
            return jsonify({"error": "For Long trades, Stop Loss must be below entry price."}), 400
        if side == "short" and stop_loss <= exec_price:
            return jsonify({"error": "For Short trades, Stop Loss must be above entry price."}), 400

    if data.get("take_profit") not in (None, ""):
        try:
            take_profit = float(data["take_profit"])
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid take profit value."}), 400
        if not math.isfinite(take_profit) or take_profit <= 0:
            return jsonify({"error": "Take profit must be positive."}), 400
        if side == "long" and take_profit <= exec_price:
            return jsonify({"error": "For Long trades, Take Profit must be above entry price."}), 400
        if side == "short" and take_profit >= exec_price:
            return jsonify({"error": "For Short trades, Take Profit must be below entry price."}), 400

    notional = qty * exec_price
    entry_fee = notional * (_FEE_BPS / 10_000.0)
    total_cost = notional + entry_fee

    if not is_replay:
        if cash < total_cost:
            return jsonify({
                "error": f"Insufficient paper cash. Need ₹{total_cost:,.2f}, available ₹{cash:,.2f}.",
            }), 400
        if member and batch_id:
            member.batch_cash = round(cash - total_cost, 6)
        else:
            u.paper_cash = round(cash - total_cost, 6)

    pos = PaperPosition(
        user_id=u.id,
        batch_id=batch_id if not is_replay else None,
        is_replay=is_replay,
        source=source,
        symbol=symbol,
        side=side,
        qty=qty,
        avg_entry_price=exec_price,
        stop_loss=stop_loss,
        take_profit=take_profit,
        fees_paid=entry_fee,
        strategy_tag=strategy_tag,
        opened_at=utcnow(),
    )
    db.add(pos)
    db.commit()

    return jsonify({
        "ok": True,
        "position": {
            "id": pos.id,
            "source": pos.source,
            "symbol": pos.symbol,
            "side": pos.side,
            "qty": pos.qty,
            "avg_entry_price": pos.avg_entry_price,
            "fees_paid": round(pos.fees_paid, 2),
            "is_replay": pos.is_replay,
        },
        "cash": round(member.batch_cash if (member and not is_replay) else u.paper_cash, 2),
    })


@paper_bp.route("/api/paper/positions/<int:pos_id>/close", methods=["POST"])
@login_required
@require_csrf
def api_close_position(pos_id: int):
    user = get_current_user()
    db = SessionLocal()
    u = db.query(User).filter(User.id == user.id).first()

    pos = (
        db.query(PaperPosition)
        .filter(PaperPosition.id == pos_id, PaperPosition.user_id == u.id)
        .first()
    )
    if not pos:
        return jsonify({"error": "Position not found."}), 404

    data = request.get_json(silent=True) or {}
    notes = sanitize_text(data.get("notes", ""), max_len=1000)
    mood = str(data.get("mood") or "disciplined").strip().lower()
    if mood not in _VALID_MOODS:
        mood = "disciplined"

    if pos.is_replay:
        try:
            exit_price = float(data.get("replay_price", 0))
        except (TypeError, ValueError):
            exit_price = 0.0
        if not math.isfinite(exit_price) or exit_price <= 0:
            return jsonify({"error": "Invalid replay close price."}), 400
    else:
        if pos.batch_id:
            batch = db.query(Batch).filter(Batch.id == pos.batch_id, Batch.is_active.is_(True)).first()
            if not batch:
                return jsonify({"error": "Cohort is currently paused; trades cannot be closed now."}), 403
        exit_price = _resolve_live_price(pos.source, pos.symbol, str(data.get("interval") or "5m"))
        if exit_price is None:
            return jsonify({"error": f"Could not fetch verified exit price for {pos.symbol}."}), 502

    # Atomic single-close claim to prevent double-credit race condition
    deleted = (
        db.query(PaperPosition)
        .filter(PaperPosition.id == pos_id, PaperPosition.user_id == u.id)
        .delete(synchronize_session=False)
    )
    if deleted != 1:
        db.rollback()
        return jsonify({"error": "Position already closed."}), 409

    entry_notional = pos.qty * pos.avg_entry_price
    exit_notional = pos.qty * exit_price
    exit_fee = exit_notional * (_FEE_BPS / 10_000.0)

    if pos.side == "long":
        gross_pnl = (exit_price - pos.avg_entry_price) * pos.qty
    else:
        gross_pnl = (pos.avg_entry_price - exit_price) * pos.qty

    total_fees = pos.fees_paid + exit_fee
    net_pnl = gross_pnl - total_fees
    pnl_pct = (net_pnl / entry_notional * 100.0) if entry_notional > 0 else 0.0

    # Credit back collateral + gross PnL - exit_fee (entry fee was paid on open)
    returned_cash = max(0.0, entry_notional + gross_pnl - exit_fee)
    updated_cash = u.paper_cash
    if not pos.is_replay:
        if pos.batch_id:
            member = (
                db.query(BatchMember)
                .filter(BatchMember.batch_id == pos.batch_id, BatchMember.user_id == u.id)
                .first()
            )
            if member:
                member.batch_cash = round(member.batch_cash + returned_cash, 6)
                updated_cash = member.batch_cash
        else:
            u.paper_cash = round(u.paper_cash + returned_cash, 6)
            updated_cash = u.paper_cash

    trade = JournalTrade(
        user_id=u.id,
        batch_id=pos.batch_id,
        is_replay=pos.is_replay,
        source=pos.source,
        symbol=pos.symbol,
        side=pos.side,
        qty=pos.qty,
        entry_price=pos.avg_entry_price,
        exit_price=exit_price,
        gross_pnl=gross_pnl,
        fees=total_fees,
        net_pnl=net_pnl,
        pnl_pct=pnl_pct,
        strategy_tag=pos.strategy_tag,
        mood=mood,
        notes=notes,
        opened_at=pos.opened_at,
        closed_at=utcnow(),
    )
    db.add(trade)
    db.commit()

    return jsonify({
        "ok": True,
        "trade": {
            "id": trade.id,
            "symbol": trade.symbol,
            "net_pnl": round(trade.net_pnl, 2),
            "pnl_pct": round(trade.pnl_pct, 2),
        },
        "cash": round(updated_cash, 2),
    })


@paper_bp.route("/api/paper/reset", methods=["POST"])
@login_required
@require_csrf
def api_paper_reset():
    user = get_current_user()
    db = SessionLocal()
    u = db.query(User).filter(User.id == user.id).first()

    # Clear personal open positions & reset cash cleanly
    db.query(PaperPosition).filter(
        PaperPosition.user_id == u.id,
        PaperPosition.batch_id.is_(None),
    ).delete(synchronize_session=False)
    u.paper_cash = u.paper_capital
    db.commit()
    log_audit(db, "paper_wallet_reset", user_id=u.id)
    return jsonify({"ok": True, "cash": round(u.paper_cash, 2)})


@paper_bp.route("/api/journal/<int:trade_id>", methods=["PATCH"])
@login_required
@require_csrf
def api_journal_update(trade_id: int):
    user = get_current_user()
    db = SessionLocal()
    trade = (
        db.query(JournalTrade)
        .filter(JournalTrade.id == trade_id, JournalTrade.user_id == user.id)
        .first()
    )
    if not trade:
        return jsonify({"error": "Journal entry not found."}), 404

    data = request.get_json(silent=True) or {}
    if "notes" in data:
        trade.notes = sanitize_text(data["notes"], max_len=1500)
    if "strategy_tag" in data:
        trade.strategy_tag = sanitize_text(data["strategy_tag"], max_len=60, default="manual")
    if "mood" in data:
        mood = str(data["mood"] or "").strip().lower()
        if mood in _VALID_MOODS:
            trade.mood = mood
    db.commit()
    return jsonify({"ok": True})


@paper_bp.route("/api/journal/export.csv")
@login_required
def api_journal_export():
    user = get_current_user()
    db = SessionLocal()
    trades = (
        db.query(JournalTrade)
        .filter(JournalTrade.user_id == user.id)
        .order_by(JournalTrade.closed_at.desc())
        .limit(1000)
        .all()
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Closed At (UTC)", "Mode", "Source", "Symbol", "Side", "Qty",
        "Entry Price", "Exit Price", "Gross PnL", "Fees", "Net PnL", "Return %",
        "Strategy Tag", "Mood", "Notes",
    ])
    for t in trades:
        mode = "Replay" if t.is_replay else ("Cohort" if t.batch_id else "Personal")
        writer.writerow([
            _csv_safe(as_utc(t.closed_at).isoformat()),
            _csv_safe(mode),
            _csv_safe(t.source),
            _csv_safe(t.symbol),
            _csv_safe(t.side),
            t.qty,
            t.entry_price,
            t.exit_price,
            round(t.gross_pnl, 2),
            round(t.fees, 2),
            round(t.net_pnl, 2),
            round(t.pnl_pct, 2),
            _csv_safe(t.strategy_tag),
            _csv_safe(t.mood),
            _csv_safe(t.notes),
        ])
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=market-master-journal.csv"},
    )


# ---------------------------------------------------------------------------
# Cloud Backtest History
# ---------------------------------------------------------------------------

@paper_bp.route("/api/backtests", methods=["GET", "POST"])
@login_required
def api_backtests():
    user = get_current_user()
    db = SessionLocal()

    if request.method == "GET":
        rows = (
            db.query(BacktestRun)
            .filter(BacktestRun.user_id == user.id)
            .order_by(BacktestRun.created_at.desc())
            .limit(50)
            .all()
        )
        return jsonify({
            "backtests": [
                {
                    "id": r.id,
                    "source": r.source,
                    "symbol": r.symbol,
                    "interval": r.interval,
                    "strategy_id": r.strategy_id,
                    "strategy_name": r.strategy_name,
                    "params": json.loads(r.params_json or "{}"),
                    "capital": r.capital,
                    "total_return_pct": round(r.total_return_pct, 2),
                    "win_rate_pct": round(r.win_rate_pct, 2),
                    "max_drawdown_pct": round(r.max_drawdown_pct, 2),
                    "profit_factor": round(r.profit_factor, 2),
                    "sharpe": round(r.sharpe, 2),
                    "total_trades": r.total_trades,
                    "created_at": as_utc(r.created_at).isoformat(),
                }
                for r in rows
            ]
        })

    # POST requires CSRF check
    from security import verify_csrf_request
    if not verify_csrf_request():
        return jsonify({"error": "Invalid or missing CSRF token."}), 403

    limits = user.plan_limits()
    if limits["tier"] == "free" and not user.active_batch_id:
        cnt = db.query(BacktestRun).filter(BacktestRun.user_id == user.id).count()
        if cnt >= 5:
            return jsonify({
                "error": "Free plan allows saving up to 5 backtests. Upgrade to Pro for unlimited strategy saves.",
                "code": "upgrade_required",
            }), 403

    data = request.get_json(silent=True) or {}
    source = sanitize_text(data.get("source", ""), max_len=32).lower()
    symbol = sanitize_text(data.get("symbol", ""), max_len=32).upper()
    interval = sanitize_text(data.get("interval", ""), max_len=16)
    strategy_id = sanitize_text(data.get("strategy_id", ""), max_len=64)
    strategy_name = sanitize_text(data.get("strategy_name", strategy_id), max_len=120)
    if not source or not is_valid_symbol(symbol) or not strategy_id:
        return jsonify({"error": "Invalid backtest metadata."}), 400

    def _num(k: str, default: float = 0.0) -> float:
        try:
            v = float(data.get(k, default))
            return v if math.isfinite(v) else default
        except (TypeError, ValueError):
            return default

    run = BacktestRun(
        user_id=user.id,
        source=source,
        symbol=symbol,
        interval=interval,
        strategy_id=strategy_id,
        strategy_name=strategy_name,
        params_json=json.dumps(data.get("params") or {})[:1000],
        capital=max(1.0, _num("capital", 100000.0)),
        total_return_pct=_num("total_return_pct"),
        win_rate_pct=_num("win_rate_pct"),
        max_drawdown_pct=_num("max_drawdown_pct"),
        profit_factor=_num("profit_factor"),
        sharpe=_num("sharpe"),
        total_trades=max(0, int(_num("total_trades", 0))),
        created_at=utcnow(),
    )
    db.add(run)
    db.commit()
    return jsonify({"ok": True, "id": run.id})
