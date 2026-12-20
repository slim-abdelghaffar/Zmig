"""Base locale d'état de la migration (SQLite par défaut, Postgres via ZMIG_DB_URL).

Tout l'état vit sur le SITE CIBLE : rien n'est jamais écrit côté source.
"""
import datetime as dt
import os
from contextlib import contextmanager

from sqlalchemy import (JSON, BigInteger, Boolean, DateTime, Index, Integer,
                        String, Text, create_engine, event)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

ZMIG_HOME = os.path.abspath(
    os.environ.get("ZMIG_HOME", os.path.join(os.path.dirname(__file__), "..", "data")))
os.makedirs(ZMIG_HOME, exist_ok=True)
DB_URL = os.environ.get("ZMIG_DB_URL", f"sqlite:///{os.path.join(ZMIG_HOME, 'zmig.db')}")
_IS_SQLITE = DB_URL.startswith("sqlite")

engine = create_engine(
    DB_URL,
    connect_args={"check_same_thread": False, "timeout": 60} if _IS_SQLITE else {},
    pool_size=20, max_overflow=60, pool_pre_ping=True,
)

if _IS_SQLITE:
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA busy_timeout=60000")
        cur.close()

SessionLocal = sessionmaker(engine, expire_on_commit=False)


def now() -> dt.datetime:
    """Heure locale du serveur cible (naïve), utilisée partout, y compris pour la fenêtre de bascule."""
    return dt.datetime.now().replace(microsecond=0)


class Base(DeclarativeBase):
    pass


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, default=dict)


class _DirObject:
    """Champs communs aux objets d'annuaire découverts sur la source."""
    zimbra_id: Mapped[str] = mapped_column(String(64), index=True)
    attrs: Mapped[dict] = mapped_column(JSON, default=dict)
    removed: Mapped[bool] = mapped_column(Boolean, default=False)   # disparu de la source
    first_seen: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    last_seen: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)


class Domain(_DirObject, Base):
    __tablename__ = "domains"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True)
    cfg_status: Mapped[str] = mapped_column(String(16), default="pending")
    cfg_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class Cos(_DirObject, Base):
    __tablename__ = "cos"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True)
    cfg_status: Mapped[str] = mapped_column(String(16), default="pending")
    cfg_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class Account(_DirObject, Base):
    __tablename__ = "accounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    domain: Mapped[str] = mapped_column(String(255), index=True)
    kind: Mapped[str] = mapped_column(String(16), default="user")  # user|system|galsync|resource
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    quota_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    cos_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str | None] = mapped_column(String(32), nullable=True)  # zimbraAccountStatus
    is_new: Mapped[bool] = mapped_column(Boolean, default=False)      # apparu après la découverte initiale
    is_test: Mapped[bool] = mapped_column(Boolean, default=False)
    excluded: Mapped[bool] = mapped_column(Boolean, default=False)
    pwd_fp: Mapped[str | None] = mapped_column(String(32), nullable=True)  # empreinte du hash (jamais le hash)

    create_status: Mapped[str] = mapped_column(String(16), default="pending")
    create_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    target_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    pwd_injected_fp: Mapped[str | None] = mapped_column(String(32), nullable=True)

    mail_status: Mapped[str] = mapped_column(String(16), default="pending")
    mail_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    mail_last_sync: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    mail_msgs_total: Mapped[int] = mapped_column(BigInteger, default=0)
    mail_bytes_total: Mapped[int] = mapped_column(BigInteger, default=0)

    tgz_status: Mapped[str] = mapped_column(String(16), default="pending")
    tgz_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    tgz_last_sync: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    tgz_last_full: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    tgz_bytes_total: Mapped[int] = mapped_column(BigInteger, default=0)

    initial_done: Mapped[bool] = mapped_column(Boolean, default=False)
    initial_done_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    delta_status: Mapped[str] = mapped_column(String(16), default="idle")
    delta_last_ok: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    delta_last_try: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    delta_failures: Mapped[int] = mapped_column(Integer, default=0)
    delta_last_msgs: Mapped[int] = mapped_column(Integer, default=0)
    delta_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class DList(_DirObject, Base):
    __tablename__ = "dlists"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    dynamic: Mapped[bool] = mapped_column(Boolean, default=False)
    members: Mapped[list] = mapped_column(JSON, default=list)
    create_status: Mapped[str] = mapped_column(String(16), default="pending")
    create_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    target_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class Alias(_DirObject, Base):
    __tablename__ = "aliases"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    target_name: Mapped[str | None] = mapped_column(String(320), index=True, nullable=True)
    target_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    create_status: Mapped[str] = mapped_column(String(16), default="pending")
    create_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    ref_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    ref_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    label: Mapped[str] = mapped_column(String(400), default="")
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued|running|retry|done|error|cancelled
    priority: Mapped[int] = mapped_column(Integer, default=100)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    next_run_at: Mapped[dt.datetime] = mapped_column(DateTime)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime)
    started_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (Index("ix_jobs_claim", "status", "priority", "next_run_at"),
                      Index("ix_jobs_ref", "kind", "ref_type", "ref_id"))


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[dt.datetime] = mapped_column(DateTime, index=True)
    level: Mapped[str] = mapped_column(String(16))  # info|success|warning|critical
    category: Mapped[str] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(String(400))
    message: Mapped[str] = mapped_column(Text, default="")
    read: Mapped[bool] = mapped_column(Boolean, default=False, index=True)


class Change(Base):
    """Modification détectée sur le site source (surveillance)."""
    __tablename__ = "changes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[dt.datetime] = mapped_column(DateTime, index=True)
    kind: Mapped[str] = mapped_column(String(16))  # created|deleted|modified|password|restored
    obj_type: Mapped[str] = mapped_column(String(16))
    obj_name: Mapped[str] = mapped_column(String(320))
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    ack: Mapped[bool] = mapped_column(Boolean, default=False, index=True)


class PhaseState(Base):
    __tablename__ = "phase_state"
    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), default="none")  # none|running|done|error
    message: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class DeltaStat(Base):
    __tablename__ = "delta_stats"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[dt.datetime] = mapped_column(DateTime, index=True)
    account_id: Mapped[int] = mapped_column(Integer)
    msgs: Mapped[int] = mapped_column(Integer, default=0)
    bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    tgz_items: Mapped[int] = mapped_column(Integer, default=0)
    notified: Mapped[bool] = mapped_column(Boolean, default=False, index=True)


class MailboxState(Base):
    """Empreinte de la boîte source (compteurs de dossiers lus en GetFolderRequest) pour savoir
    si un compte a besoin d'un delta : src_* = dernier relevé, synced_* = état couvert par la dernière
    synchro réussie (relevé pris AU DÉBUT de cette synchro)."""
    __tablename__ = "mailbox_state"
    account_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    src_fp: Mapped[str | None] = mapped_column(String(40), nullable=True)
    src_mail: Mapped[int] = mapped_column(BigInteger, default=0)
    src_other: Mapped[int] = mapped_column(BigInteger, default=0)  # contacts, agenda, tâches…
    checked_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    check_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    synced_fp: Mapped[str | None] = mapped_column(String(40), nullable=True)
    synced_mail: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    synced_other: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    synced_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    pending_since: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)


class AccountCheck(Base):
    """Dernière vérification de complétude d'un compte : nombre d'éléments par dossier, source vs cible."""
    __tablename__ = "account_check"
    account_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    checked_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)   # None = non vérifiable (erreur)
    src_total: Mapped[int] = mapped_column(BigInteger, default=0)
    tgt_total: Mapped[int] = mapped_column(BigInteger, default=0)
    gaps: Mapped[list] = mapped_column(JSON, default=list)            # [{path, view, src, tgt}]
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


def init_db():
    Base.metadata.create_all(engine)


@contextmanager
def session():
    s = SessionLocal()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
