"""SQLAlchemy database engine, session management, and core business models."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.orm import declarative_base, relationship, scoped_session, sessionmaker

from config import Config, PLANS


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _make_engine(db_url: str):
    kwargs: dict = {"future": True, "pool_pre_ping": True}
    if db_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
    else:
        kwargs["pool_recycle"] = 240
        kwargs["pool_size"] = 5
        kwargs["max_overflow"] = 5
    eng = create_engine(db_url, **kwargs)
    if db_url.startswith("sqlite"):
        @event.listens_for(eng, "connect")
        def _set_sqlite_pragma(dbapi_conn, _conn_record):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.execute("PRAGMA busy_timeout=30000;")
            try:
                cur.execute("PRAGMA journal_mode=WAL;")
            except Exception:
                pass
            cur.close()
    return eng


engine = _make_engine(Config.DATABASE_URL)
SessionLocal = scoped_session(
    sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
)
Base = declarative_base()


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    email = Column(String(255), unique=True, nullable=False, index=True)
    name = Column(String(120), nullable=False, default="Trader")
    avatar_url = Column(String(512), nullable=True)
    google_sub = Column(String(255), unique=True, nullable=True, index=True)
    role = Column(String(32), nullable=False, default="trader")       # trader | educator | admin
    plan = Column(String(32), nullable=False, default="free")         # free | pro | educator
    plan_expires_at = Column(DateTime(timezone=True), nullable=True)
    email_verified = Column(Boolean, nullable=False, default=False)
    active_batch_id = Column(
        Integer,
        ForeignKey("batches.id", ondelete="SET NULL", use_alter=True, name="fk_user_active_batch"),
        nullable=True,
    )
    paper_capital = Column(Float, nullable=False, default=Config.DEFAULT_PAPER_CAPITAL)
    paper_cash = Column(Float, nullable=False, default=Config.DEFAULT_PAPER_CAPITAL)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    last_login_at = Column(DateTime(timezone=True), nullable=True)

    active_batch = relationship("Batch", foreign_keys=[active_batch_id])

    def effective_tier(self) -> str:
        if self.plan not in ("pro", "educator"):
            return "free"
        exp = as_utc(self.plan_expires_at)
        if exp is None or exp < utcnow():
            return "free"
        return self.plan

    def plan_limits(self) -> dict:
        tier = self.effective_tier()
        if tier == "educator":
            spec = PLANS["educator_monthly"]
        elif tier == "pro":
            spec = PLANS["pro_monthly"]
        else:
            spec = PLANS["free"]
        # Active cohort students unlock 4 charts & replay inside cohort practice!
        in_batch = bool(self.active_batch_id and self.active_batch and self.active_batch.is_active)
        return {
            "tier": tier,
            "max_panes": max(spec.max_panes, 4 if in_batch else spec.max_panes),
            "replay_enabled": spec.replay_enabled or in_batch,
            "max_batches": spec.max_batches,
            "max_students_per_batch": spec.max_students_per_batch,
            "max_personal_trades": None if tier != "free" else 20,
            "expires_at": as_utc(self.plan_expires_at).isoformat() if self.plan_expires_at else None,
        }


class EmailOTP(Base):
    __tablename__ = "email_otps"

    id = Column(Integer, primary_key=True)
    email = Column(String(255), nullable=False, index=True)
    otp_hash = Column(String(128), nullable=False)
    salt = Column(String(64), nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=Config.OTP_MAX_ATTEMPTS)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    consumed_at = Column(DateTime(timezone=True), nullable=True)
    request_ip = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)


class RateLimitEvent(Base):
    __tablename__ = "rate_limit_events"

    id = Column(Integer, primary_key=True)
    bucket = Column(String(160), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, index=True)


class SavedLayout(Base):
    __tablename__ = "saved_layouts"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False)
    pane_count = Column(Integer, nullable=False, default=4)
    panes_json = Column(Text, nullable=False, default="[]")
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)


class Batch(Base):
    __tablename__ = "batches"

    id = Column(Integer, primary_key=True)
    owner_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(120), nullable=False)
    org_name = Column(String(120), nullable=False)
    brand_color = Column(String(16), nullable=False, default="#3b82f6")
    invite_code = Column(String(24), unique=True, nullable=False, index=True)
    starting_capital = Column(Float, nullable=False, default=Config.DEFAULT_PAPER_CAPITAL)
    max_students = Column(Integer, nullable=False, default=200)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)

    owner = relationship("User", foreign_keys=[owner_id])


class BatchMember(Base):
    __tablename__ = "batch_members"
    __table_args__ = (UniqueConstraint("batch_id", "user_id", name="uq_batch_member"),)

    id = Column(Integer, primary_key=True)
    batch_id = Column(Integer, ForeignKey("batches.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    batch_capital = Column(Float, nullable=False, default=Config.DEFAULT_PAPER_CAPITAL)
    batch_cash = Column(Float, nullable=False, default=Config.DEFAULT_PAPER_CAPITAL)
    joined_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    is_active = Column(Boolean, nullable=False, default=True)

    batch = relationship("Batch")
    user = relationship("User")


class PaperPosition(Base):
    __tablename__ = "paper_positions"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    batch_id = Column(Integer, ForeignKey("batches.id", ondelete="CASCADE"), nullable=True, index=True)
    is_replay = Column(Boolean, nullable=False, default=False)
    source = Column(String(32), nullable=False)
    symbol = Column(String(64), nullable=False, index=True)
    side = Column(String(8), nullable=False)    # long | short
    qty = Column(Float, nullable=False)
    avg_entry_price = Column(Float, nullable=False)
    stop_loss = Column(Float, nullable=True)
    take_profit = Column(Float, nullable=True)
    fees_paid = Column(Float, nullable=False, default=0.0)
    strategy_tag = Column(String(64), nullable=False, default="manual")
    opened_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)


class JournalTrade(Base):
    __tablename__ = "journal_trades"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    batch_id = Column(Integer, ForeignKey("batches.id", ondelete="CASCADE"), nullable=True, index=True)
    is_replay = Column(Boolean, nullable=False, default=False)
    source = Column(String(32), nullable=False)
    symbol = Column(String(64), nullable=False, index=True)
    side = Column(String(8), nullable=False)
    qty = Column(Float, nullable=False)
    entry_price = Column(Float, nullable=False)
    exit_price = Column(Float, nullable=False)
    gross_pnl = Column(Float, nullable=False)
    fees = Column(Float, nullable=False, default=0.0)
    net_pnl = Column(Float, nullable=False)
    pnl_pct = Column(Float, nullable=False)
    strategy_tag = Column(String(64), nullable=False, default="manual")
    mood = Column(String(32), nullable=False, default="disciplined")
    notes = Column(Text, nullable=False, default="")
    opened_at = Column(DateTime(timezone=True), nullable=False)
    closed_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)


class BacktestRun(Base):
    __tablename__ = "backtest_runs"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    source = Column(String(32), nullable=False)
    symbol = Column(String(64), nullable=False)
    interval = Column(String(16), nullable=False)
    strategy_id = Column(String(64), nullable=False)
    strategy_name = Column(String(120), nullable=False)
    params_json = Column(Text, nullable=False, default="{}")
    capital = Column(Float, nullable=False)
    total_return_pct = Column(Float, nullable=False)
    win_rate_pct = Column(Float, nullable=False)
    max_drawdown_pct = Column(Float, nullable=False)
    profit_factor = Column(Float, nullable=False)
    sharpe = Column(Float, nullable=False)
    total_trades = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)


class PaymentTransaction(Base):
    __tablename__ = "payment_transactions"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    plan_code = Column(String(64), nullable=False)
    amount_inr = Column(Float, nullable=False)
    provider = Column(String(32), nullable=False, default="instamojo")
    payment_request_id = Column(String(128), unique=True, nullable=False, index=True)
    payment_id = Column(String(128), unique=True, nullable=True, index=True)
    longurl = Column(String(512), nullable=True)
    status = Column(String(32), nullable=False, default="pending")    # pending | completed | failed
    mac_verified = Column(Boolean, nullable=False, default=False)
    raw_meta_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    paid_at = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User")


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    event_type = Column(String(64), nullable=False, index=True)
    ip_address = Column(String(64), nullable=True)
    user_agent = Column(String(256), nullable=True)
    detail = Column(Text, nullable=False, default="")
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)


def init_db() -> None:
    Base.metadata.create_all(bind=engine)


def rebind_engine(new_db_url: str) -> None:
    """Rebind engine/SessionLocal cleanly (primarily for isolated automated tests)."""
    global engine
    SessionLocal.remove()
    engine.dispose()
    engine = _make_engine(new_db_url)
    SessionLocal.configure(bind=engine)
    Base.metadata.create_all(bind=engine)
