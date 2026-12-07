import re
from contextlib import contextmanager
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker, declarative_base

from config import resolve_active_tenant_guc, settings, use_rls_tenant

# Engine setup using SQLite as the client-grade base.
# 'check_same_thread': False is only necessary for SQLite.
if settings.DATABASE_URL.startswith("sqlite"):
    engine = create_engine(
        settings.DATABASE_URL, 
        connect_args={"check_same_thread": False}
    )
else:
    db_url = settings.DATABASE_URL
    if db_url.startswith("postgresql://"):
        db_url = db_url.replace("postgresql://", "postgresql+psycopg2://", 1)
        
    engine = create_engine(
        db_url, 
        pool_size=20,
        max_overflow=40,
        pool_timeout=30,
        pool_recycle=1800
    )

if not settings.DATABASE_URL:
    raise RuntimeError("DATABASE_URL is not set.")
if "sqlite" in settings.DATABASE_URL and settings.IS_PRODUCTION:
    raise RuntimeError("SQLite is not supported in production.")

# Standard session factory
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Base class for all ORM models
Base = declarative_base()

_TENANTS_TABLE_CACHE: dict[str, bool] = {}


def _resolve_uuid_for_client_conn(connection, client_id: int) -> str | None:
    """Resolve ``client_id`` -> ``tenants.id`` UUID on ``connection``, caching missing V2 schema."""
    cache_key = str(connection.engine.url)
    if _TENANTS_TABLE_CACHE.get(cache_key) is False:
        return None
    sp = None
    try:
        sp = connection.begin_nested()
        try:
            row = connection.execute(
                text("SELECT resolve_tenant_uuid_for_client(:cid)"),
                {"cid": int(client_id)},
            ).scalar()
            sp.commit()
            _TENANTS_TABLE_CACHE[cache_key] = True
            return str(row) if row is not None else None
        except Exception:  # noqa: BLE001
            sp.rollback()
            sp = connection.begin_nested()
            row = connection.execute(
                text("SELECT id FROM tenants WHERE legacy_client_id = :cid LIMIT 1"),
                {"cid": int(client_id)},
            ).scalar()
            sp.commit()
            _TENANTS_TABLE_CACHE[cache_key] = True
            return str(row) if row is not None else None
    except Exception:  # noqa: BLE001
        if sp is not None and sp.is_active:
            try:
                sp.rollback()
            except Exception:  # noqa: BLE001
                pass
        _TENANTS_TABLE_CACHE[cache_key] = False
        return None


def attach_tenant_context_listeners(session_factory, bind_engine=None) -> None:
    """Propagate active ``app.current_tenant_id`` at transaction start and reset on pool checkin."""

    @event.listens_for(session_factory, "after_begin")
    def _apply_tenant_guc_after_begin(session, transaction, connection):
        if connection.dialect.name != "postgresql":
            return
        role = session.info.get("tenant_role")
        if role:
            connection.execute(text(f"SET LOCAL ROLE {role}"))
        tid = session.info.get("tenant_id")
        if tid is None:
            tid = resolve_active_tenant_guc()
        if tid is not None and str(tid).strip() != "":
            connection.execute(
                text("SELECT set_config('app.current_tenant_id', :tid, true)"),
                {"tid": str(tid).strip()},
            )

    if bind_engine is not None:
        @event.listens_for(bind_engine, "checkin")
        def _reset_pg_pool_connection(dbapi_connection, connection_record):
            if bind_engine.dialect.name != "postgresql":
                return
            try:
                cur = dbapi_connection.cursor()
                try:
                    cur.execute("RESET ALL")
                finally:
                    cur.close()
                if not getattr(dbapi_connection, "autocommit", False):
                    dbapi_connection.commit()
            except Exception:  # noqa: BLE001
                try:
                    if not getattr(dbapi_connection, "autocommit", False):
                        dbapi_connection.rollback()
                except Exception:  # noqa: BLE001
                    pass


attach_tenant_context_listeners(SessionLocal, engine)


def apply_tenant_guc_to_session(db: Session, tenant_id: str | None) -> None:
    """Apply or clear ``app.current_tenant_id`` for the current transaction on ``db``."""
    cleaned = str(tenant_id).strip() if tenant_id is not None else ""
    db.info["tenant_id"] = cleaned or None
    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        db.execute(
            text("SELECT set_config('app.current_tenant_id', :tid, true)"),
            {"tid": cleaned},
        )


def set_tenant_context_for_client(db: Session, client_id: int | None) -> str | None:
    """Resolve legacy integer ``client_id`` -> ``tenants.id`` UUID and bind ``app.current_tenant_id``.

    No-ops safely on V1-only databases where the ``tenants`` table does not exist.
    """
    if client_id is None:
        return None
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return None
    tid = _resolve_uuid_for_client_conn(db.connection(), int(client_id))
    if tid is not None:
        apply_tenant_guc_to_session(db, tid)
        return tid
    return None


@contextmanager
def tenant_session(
    tenant_id: str | None,
    *,
    session_factory=None,
    role: str | None = None,
):
    """Explicit tenant-scoped session context propagating ``app.current_tenant_id``."""
    factory = session_factory or SessionLocal
    with use_rls_tenant(tenant_id):
        db = factory()
        cleaned = str(tenant_id).strip() if tenant_id is not None else ""
        if role is not None and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", role):
            raise ValueError(f"Invalid SQL role name: {role!r}")
        db.info["tenant_id"] = cleaned or None
        if role:
            db.info["tenant_role"] = role
        try:
            if role and db.get_bind() is not None and db.get_bind().dialect.name == "postgresql":
                db.execute(text(f"SET LOCAL ROLE {role}"))
            if cleaned and db.get_bind() is not None and db.get_bind().dialect.name == "postgresql":
                db.execute(
                    text("SELECT set_config('app.current_tenant_id', :tid, true)"),
                    {"tid": cleaned},
                )
            yield db
        finally:
            db.close()


def get_db():
    """
    Dependency to generate and yield a database session per HTTP request.
    Automatically closes the session after request lifecycle.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
