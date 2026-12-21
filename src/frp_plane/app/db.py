"""Engine / session factory. SQLite in WAL mode; writes are serialised through a
process-level lock because the service is single-process by design."""
from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .models import SCHEMA_VERSION, Base, utcnow

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None
write_lock = threading.RLock()


def get_engine() -> Engine:
    if _engine is None:
        raise RuntimeError("database not initialised; call init_engine() first")
    return _engine


def init_engine(db_path: Path) -> Engine:
    global _engine, _session_factory
    db_path.parent.mkdir(parents=True, exist_ok=True)
    _engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(_engine, "connect")
    def _pragmas(dbapi_conn, _rec):  # type: ignore[no-untyped-def]
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    _session_factory = sessionmaker(bind=_engine, expire_on_commit=False)
    try:
        os.chmod(db_path, 0o600)
    except (PermissionError, FileNotFoundError):
        pass
    return _engine


def session_factory() -> sessionmaker[Session]:
    if _session_factory is None:
        raise RuntimeError("database not initialised; call init_engine() first")
    return _session_factory


def init_db() -> None:
    """Create tables, stamp the schema version, and run stepwise migrations."""
    eng = get_engine()
    Base.metadata.create_all(eng)
    with eng.begin() as conn:
        current = conn.execute(text("PRAGMA user_version")).scalar() or 0
        if current == 0:
            conn.execute(text(f"PRAGMA user_version = {SCHEMA_VERSION}"))
        elif current > SCHEMA_VERSION:
            raise RuntimeError(
                f"database schema version {current} is newer than this program supports ({SCHEMA_VERSION})"
            )
        elif current < SCHEMA_VERSION:
            _migrate(conn, current)
            conn.execute(text(f"PRAGMA user_version = {SCHEMA_VERSION}"))


def _migrate(conn, from_version: int) -> None:
    """Stepwise migrations for existing databases."""
    if from_version < 2:
        # v2: single admin account, no audit trail, frps.version column.
        cols = [r[1] for r in conn.execute(text("PRAGMA table_info(frps)"))]
        if cols and "version" not in cols:
            conn.execute(text("ALTER TABLE frps ADD COLUMN version TEXT NOT NULL DEFAULT ''"))
        conn.execute(text("DROP TABLE IF EXISTS audit"))
        conn.execute(text("DELETE FROM \"user\" WHERE username <> 'admin'"))
        conn.execute(text("UPDATE \"user\" SET role='admin', disabled=0 WHERE username='admin'"))
        # Never reset an existing password. An account still on the old factory default
        # admin/admin is kept but flagged: the next login must change it.
        row = conn.execute(text("SELECT password_hash FROM \"user\" WHERE username='admin'")).scalar()
        if row is None:
            conn.execute(text(
                "INSERT INTO \"user\"(username, password_hash, role, must_change_pwd, disabled, created_at) "
                "VALUES ('admin', :h, 'admin', 1, 0, :now)"
            ), {"h": _random_hash(), "now": utcnow().strftime("%Y-%m-%d %H:%M:%S")})
        else:
            from .auth import verify_password

            if verify_password("admin", row):
                conn.execute(text("UPDATE \"user\" SET must_change_pwd=1 WHERE username='admin'"))
    if from_version < 3:
        # v3: API keys for the JSON API. The table itself is created by create_all();
        # the stamp only matters so a downgrade is detected.
        pass
    if from_version < 4:
        # v4: frps.public_addr + vhost ports — used to print copyable tunnel endpoints.
        cols = [r[1] for r in conn.execute(text("PRAGMA table_info(frps)"))]
        for name, ddl in (
            ("public_addr", "TEXT NOT NULL DEFAULT ''"),
            ("vhost_http_port", "INTEGER NOT NULL DEFAULT 0"),
            ("vhost_https_port", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if cols and name not in cols:
                conn.execute(text(f"ALTER TABLE frps ADD COLUMN {name} {ddl}"))
    if from_version < 5:
        # v5: status split into independent dimensions — config sync (cfg_state) and runtime
        # (run_state). Existing rows keep their legacy `state`; it is re-derived on the next
        # agent report, so the columns only need to exist.
        cols = [r[1] for r in conn.execute(text("PRAGMA table_info(client)"))]
        for name, ddl in (
            ("cfg_state", "TEXT NOT NULL DEFAULT 'pending'"),
            ("run_state", "TEXT NOT NULL DEFAULT 'unknown'"),
        ):
            if cols and name not in cols:
                conn.execute(text(f"ALTER TABLE client ADD COLUMN {name} {ddl}"))
    if from_version < 6:
        # v6: API keys are gone — management calls go through the browser session or the local
        # CLI. Drop the table, and with it the stored key hashes.
        conn.execute(text("DROP TABLE IF EXISTS apikey"))


def _random_hash() -> str:
    """Hash of an unguessable password nobody knows: the operator resets it with `frp-plane passwd`."""
    from .auth import gen_password, hash_password

    return hash_password(gen_password(32))


@contextmanager
def session_scope():
    """Transactional write scope: commit on success, rollback on any exception."""
    with session_factory()() as s, s.begin():
        yield s


def db_session() -> Session:
    """Plain session for read paths (FastAPI dependency)."""
    return session_factory()()
