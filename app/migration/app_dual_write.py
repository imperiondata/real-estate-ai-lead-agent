"""Real application V2 dual-write adapter, durable failure tracker & reconciler.

When ``settings.V2_DUAL_WRITE`` is ``False`` (the production default), every
entrypoint in this module returns ``{"status": "skipped", "reason": "dual_write_off"}``
immediately without touching any ``v2.*`` table or issuing extra queries.

When ``settings.V2_DUAL_WRITE`` is ``True`` (e.g. in an isolated PostgreSQL test
or approved cutover window), V1 commits remain authoritative and the adapter:

1. Applies ``app.migration.dry_run.apply_dual_write`` rules.
2. Executes schema-qualified shadow upserts (``v2.sessions``, ``v2.leads``,
   ``v2.messages``, ``v2.webhook_logs``) in an independent transaction so a
   shadow failure never blocks or rolls back V1.
3. Persists any partial/failed write into ``dual_write_failures`` so an OS
   process restart can read open rows and run idempotent recovery
   (``recover_pending_failures``) via ``app.migration.dry_run.retry_missing``.
4. Supports full per-tenant / global parity reconciliation via
   ``app.migration.dry_run.reconcile_table``.
"""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any, Iterable, Optional
from urllib.parse import urlparse

from sqlalchemy import create_engine, text

from app.migration.dry_run import (
    LEAD_COLUMNS,
    RETRY_CAP,
    TABLES,
    DryRunStore,
    apply_dual_write,
    assert_isolated_dsn,
    reconcile_table,
    retry_missing,
)
from config import settings

logger = logging.getLogger("app_dual_write")

_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_FAIL_TABLES_CTX: contextvars.ContextVar[Optional[tuple[str, ...]]] = contextvars.ContextVar(
    "v2_dw_inject_fail_tables", default=None
)
_FAIL_ERROR_CTX: contextvars.ContextVar[str] = contextvars.ContextVar(
    "v2_dw_inject_fail_error", default="injected_partial_failure"
)


def sqlalchemy_dsn(dsn: str) -> str:
    """Force explicit psycopg2 driver on postgresql:// URLs."""
    if dsn.startswith("postgresql://"):
        return dsn.replace("postgresql://", "postgresql+psycopg2://", 1)
    return dsn


def assert_loopback_isolated_dsn(dsn: str) -> None:
    """Refuse Render, LIVE_DATABASE_URL, and non-loopback hosts for CLI/drills."""
    assert_isolated_dsn(dsn, live_database_url=os.environ.get("LIVE_DATABASE_URL") or None)
    host = (urlparse(dsn).hostname or "").lower()
    if host not in _LOCAL_HOSTS:
        raise ValueError(f"refusing non-local host {host or 'unknown'}")


def is_dual_write_enabled() -> bool:
    """Return True iff settings.V2_DUAL_WRITE is enabled."""
    return bool(getattr(settings, "V2_DUAL_WRITE", False))


@contextlib.contextmanager
def use_dual_write_failure_injection(
    fail_tables: Optional[Iterable[str]],
    *,
    error: str = "injected_partial_failure",
):
    """Test helper: inject partial/failed shadow table writes on the active context."""
    tok_tables = _FAIL_TABLES_CTX.set(tuple(fail_tables) if fail_tables else None)
    tok_err = _FAIL_ERROR_CTX.set(error)
    try:
        yield
    finally:
        _FAIL_TABLES_CTX.reset(tok_tables)
        _FAIL_ERROR_CTX.reset(tok_err)


_SHADOW_DDL_STATEMENTS = (
    "CREATE SCHEMA IF NOT EXISTS v2",
    """
    CREATE TABLE IF NOT EXISTS v2.sessions (
        id text PRIMARY KEY,
        client_id integer NOT NULL,
        follow_up_count integer,
        status text,
        created_at timestamptz,
        last_activity_at timestamptz
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS v2.leads (
        v1_lead_id integer PRIMARY KEY,
        session_id text NOT NULL,
        client_id integer NOT NULL,
        name text,
        phone text,
        budget text,
        location text,
        property_type text,
        intent text,
        score text,
        visit_date text,
        source text,
        whatsapp_opt_in boolean,
        updated_at timestamptz,
        conversion_probability integer,
        expected_closure_days integer,
        lead_temperature text,
        engagement_score integer,
        budget_alignment_status text,
        inactivity_penalty integer,
        response_speed_score integer,
        urgency_level text,
        assigned_agent text,
        conversion_status text,
        followup_stage text,
        best_performing_script text,
        funnel_stage text,
        external_crm_id text,
        crm_sync_status text,
        crm_resync_pending boolean,
        confidence_score integer,
        requires_manual_review boolean,
        is_negotiating boolean
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS v2.messages (
        v1_message_id integer PRIMARY KEY,
        session_id text NOT NULL,
        client_id integer NOT NULL,
        role text NOT NULL,
        content text NOT NULL,
        timestamp timestamptz
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS v2.webhook_logs (
        message_sid text PRIMARY KEY,
        processed_at timestamptz
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dual_write_failures (
        id serial PRIMARY KEY,
        entity_type text NOT NULL,
        entity_pk text NOT NULL,
        tenant_id text NOT NULL,
        phase text NOT NULL,
        written text NOT NULL,
        missing text NOT NULL,
        payload_json text NOT NULL,
        error text NOT NULL,
        kind text NOT NULL DEFAULT 'transient',
        retry_count integer NOT NULL DEFAULT 0,
        status text NOT NULL DEFAULT 'open',
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (entity_type, entity_pk, phase)
    )
    """,
)


def ensure_shadow_schema(bind) -> None:
    """Idempotently create the v2 shadow tables and dual_write_failures."""
    with bind.begin() as conn:
        for stmt in _SHADOW_DDL_STATEMENTS:
            conn.execute(text(stmt))


def _engine_for_db(db):
    if db is None:
        return None
    get_bind = getattr(db, "get_bind", None)
    if not callable(get_bind):
        return None
    try:
        bind = get_bind()
    except Exception:
        return None
    if bind is None:
        return None
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect_name != "postgresql":
        return None
    return getattr(bind, "engine", bind)


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _session_dict(session_obj) -> dict:
    return {
        "id": session_obj.id,
        "client_id": session_obj.client_id,
        "follow_up_count": getattr(session_obj, "follow_up_count", 0),
        "status": getattr(session_obj, "status", "active"),
        "created_at": getattr(session_obj, "created_at", None),
        "last_activity_at": getattr(session_obj, "last_activity_at", None),
    }


def _lead_dict(lead_obj) -> dict:
    return {col: getattr(lead_obj, col, None) for col in LEAD_COLUMNS}


def _message_dict(msg_obj) -> dict:
    return {
        "id": msg_obj.id,
        "session_id": msg_obj.session_id,
        "client_id": msg_obj.client_id,
        "role": msg_obj.role,
        "content": msg_obj.content,
        "timestamp": getattr(msg_obj, "timestamp", None),
    }


def _upsert_session(conn, row: dict) -> None:
    conn.execute(
        text(
            """
            INSERT INTO v2.sessions (id, client_id, follow_up_count, status, created_at, last_activity_at)
            VALUES (:id, :client_id, :follow_up_count, :status, :created_at, :last_activity_at)
            ON CONFLICT (id) DO UPDATE SET
                client_id = EXCLUDED.client_id,
                follow_up_count = EXCLUDED.follow_up_count,
                status = EXCLUDED.status,
                last_activity_at = EXCLUDED.last_activity_at
            """
        ),
        row,
    )


def _upsert_lead(conn, row: dict) -> None:
    params = dict(row)
    params["v1_lead_id"] = params.pop("id")
    cols = ("v1_lead_id",) + tuple(c for c in LEAD_COLUMNS if c != "id")
    col_list = ", ".join(cols)
    val_list = ", ".join(f":{c}" for c in cols)
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c != "v1_lead_id")
    conn.execute(
        text(
            f"INSERT INTO v2.leads ({col_list}) VALUES ({val_list}) "
            f"ON CONFLICT (v1_lead_id) DO UPDATE SET {updates}"
        ),
        params,
    )


def _upsert_message(conn, row: dict) -> None:
    params = dict(row)
    params["v1_message_id"] = params.pop("id")
    conn.execute(
        text(
            """
            INSERT INTO v2.messages (v1_message_id, session_id, client_id, role, content, timestamp)
            VALUES (:v1_message_id, :session_id, :client_id, :role, :content, :timestamp)
            ON CONFLICT (v1_message_id) DO UPDATE SET
                session_id = EXCLUDED.session_id,
                client_id = EXCLUDED.client_id,
                role = EXCLUDED.role,
                content = EXCLUDED.content
            """
        ),
        params,
    )


def _upsert_webhook_log(conn, row: dict) -> None:
    conn.execute(
        text(
            """
            INSERT INTO v2.webhook_logs (message_sid, processed_at)
            VALUES (:message_sid, :processed_at)
            ON CONFLICT (message_sid) DO NOTHING
            """
        ),
        row,
    )


_UPSERT_FNS = {
    "sessions": _upsert_session,
    "leads": _upsert_lead,
    "messages": _upsert_message,
    "webhook_logs": _upsert_webhook_log,
}


def upsert_shadow_row(bind, table: str, row: dict) -> None:
    """Public seam for the reconciliation sweep. No flag check, no V1 write."""
    with bind.begin() as conn:
        _UPSERT_FNS[table](conn, row)


def _record_failure(
    bind,
    *,
    entity_type: str,
    entity_pk: str,
    tenant_id: str,
    phase: str,
    written: list[str],
    missing: list[str],
    payload: dict,
    error: str,
    kind: str = "transient",
) -> None:
    status = "rejected" if kind == "schema_invalid" else "open"
    with bind.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO dual_write_failures (
                    entity_type, entity_pk, tenant_id, phase, written, missing,
                    payload_json, error, kind, retry_count, status
                ) VALUES (
                    :entity_type, :entity_pk, :tenant_id, :phase, :written, :missing,
                    :payload_json, :error, :kind, 0, :status
                )
                ON CONFLICT (entity_type, entity_pk, phase) DO UPDATE SET
                    written = EXCLUDED.written,
                    missing = EXCLUDED.missing,
                    payload_json = EXCLUDED.payload_json,
                    error = EXCLUDED.error,
                    kind = EXCLUDED.kind,
                    status = EXCLUDED.status,
                    updated_at = now()
                """
            ),
            {
                "entity_type": entity_type,
                "entity_pk": str(entity_pk),
                "tenant_id": str(tenant_id),
                "phase": phase,
                "written": ",".join(written),
                "missing": ",".join(missing),
                "payload_json": json.dumps(payload, default=_json_default),
                "error": error[:500],
                "kind": kind,
                "status": status,
            },
        )


def _execute_shadow_aggregate(
    bind,
    *,
    entity_type: str,
    entity_pk: str,
    tenant_id: str,
    phase: str,
    tables_payload: dict[str, dict[Any, dict]],
    ordered_tables: tuple[str, ...],
    fail_tables: Optional[Iterable[str]] = None,
    error_label: Optional[str] = None,
) -> dict:
    """Run dry_run.apply_dual_write decision then persist shadow rows independently."""
    store = DryRunStore({t: [] for t in ordered_tables})
    store.dual_write = True
    injected = tuple(fail_tables) if fail_tables is not None else _FAIL_TABLES_CTX.get()
    err = error_label if error_label is not None else _FAIL_ERROR_CTX.get()
    aggregate = {"tenant": str(tenant_id), "tables": tables_payload}
    decision = apply_dual_write(store, aggregate, fail_tables=injected, error=err)

    written_set = set(decision.get("written") or [])
    written_actual: list[str] = []
    missing_actual: list[str] = list(decision.get("missing") or [])
    flat_payload = {t: next(iter(rows.values())) for t, rows in tables_payload.items()}

    for table in ordered_tables:
        if table not in written_set:
            if table not in missing_actual:
                missing_actual.append(table)
            continue
        row = next(iter(tables_payload[table].values()))
        try:
            with bind.begin() as conn:
                _UPSERT_FNS[table](conn, row)
            written_actual.append(table)
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"
            missing_actual.append(table)
            logger.warning("shadow upsert failed table=%s pk=%s: %s", table, entity_pk, err)

    if missing_actual:
        kind = decision.get("kind", "transient")
        _record_failure(
            bind,
            entity_type=entity_type,
            entity_pk=entity_pk,
            tenant_id=str(tenant_id),
            phase=phase,
            written=written_actual,
            missing=missing_actual,
            payload=flat_payload,
            error=err,
            kind=kind,
        )
        return {
            "status": "partial" if written_actual else "failed",
            "written": written_actual,
            "missing": missing_actual,
            "kind": kind,
        }

    return {"status": "complete", "written": written_actual}


def dual_write_lead_aggregate(
    db,
    session_obj,
    lead_obj,
    *,
    inject_fail_tables: Optional[Iterable[str]] = None,
) -> dict:
    """Shadow-upsert Session and Lead after V1 commits. Never rolls back V1."""
    if not is_dual_write_enabled():
        return {"status": "skipped", "reason": "dual_write_off"}
    if session_obj is None or lead_obj is None or getattr(lead_obj, "id", None) is None:
        return {"status": "skipped", "reason": "incomplete_v1_objects"}
    bind = _engine_for_db(db)
    if bind is None:
        return {"status": "skipped", "reason": "non_postgresql_bind"}

    ensure_shadow_schema(bind)
    s_row = _session_dict(session_obj)
    l_row = _lead_dict(lead_obj)
    return _execute_shadow_aggregate(
        bind,
        entity_type="lead_aggregate",
        entity_pk=str(lead_obj.id),
        tenant_id=str(lead_obj.client_id),
        phase="after_v1_lead_commit",
        tables_payload={"sessions": {s_row["id"]: s_row}, "leads": {l_row["id"]: l_row}},
        ordered_tables=("sessions", "leads"),
        fail_tables=inject_fail_tables,
    )


def dual_write_message(
    db,
    message_obj,
    *,
    inject_fail_tables: Optional[Iterable[str]] = None,
) -> dict:
    """Shadow-upsert a committed Message row. Never rolls back V1."""
    if not is_dual_write_enabled():
        return {"status": "skipped", "reason": "dual_write_off"}
    if message_obj is None or getattr(message_obj, "id", None) is None:
        return {"status": "skipped", "reason": "missing_message_id"}
    bind = _engine_for_db(db)
    if bind is None:
        return {"status": "skipped", "reason": "non_postgresql_bind"}

    ensure_shadow_schema(bind)
    m_row = _message_dict(message_obj)
    return _execute_shadow_aggregate(
        bind,
        entity_type="message",
        entity_pk=str(message_obj.id),
        tenant_id=str(message_obj.client_id),
        phase="after_v1_message_commit",
        tables_payload={"messages": {m_row["id"]: m_row}},
        ordered_tables=("messages",),
        fail_tables=inject_fail_tables,
    )


def dual_write_messages(db, *message_objs) -> list[dict]:
    """Dual-write one or more committed Message rows; instant no-op when off."""
    if not is_dual_write_enabled():
        return []
    return [dual_write_message(db, m) for m in message_objs if m is not None]


def dual_write_webhook_log(
    db,
    webhook_or_sid,
    *,
    processed_at: Optional[datetime] = None,
    inject_fail_tables: Optional[Iterable[str]] = None,
) -> dict:
    """Shadow-upsert WebhookLog after V1 commit. Never rolls back V1."""
    if not is_dual_write_enabled():
        return {"status": "skipped", "reason": "dual_write_off"}
    if isinstance(webhook_or_sid, str):
        sid = webhook_or_sid
        ts = processed_at or datetime.now(timezone.utc)
    else:
        sid = getattr(webhook_or_sid, "message_sid", None)
        ts = getattr(webhook_or_sid, "processed_at", None) or processed_at or datetime.now(timezone.utc)
    if not sid:
        return {"status": "skipped", "reason": "missing_message_sid"}
    bind = _engine_for_db(db)
    if bind is None:
        return {"status": "skipped", "reason": "non_postgresql_bind"}

    ensure_shadow_schema(bind)
    w_row = {"message_sid": sid, "processed_at": ts}
    return _execute_shadow_aggregate(
        bind,
        entity_type="webhook_log",
        entity_pk=sid,
        tenant_id="global",
        phase="after_v1_webhook_commit",
        tables_payload={"webhook_logs": {sid: w_row}},
        ordered_tables=("webhook_logs",),
        fail_tables=inject_fail_tables,
    )


def recover_pending_failures(bind) -> list[dict]:
    """Read open dual_write_failures rows and idempotently replay missing tables."""
    ensure_shadow_schema(bind)
    results: list[dict] = []
    with bind.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, entity_type, entity_pk, tenant_id, phase, written, missing, "
                "payload_json, error, kind, retry_count, status "
                "FROM dual_write_failures WHERE status = 'open' ORDER BY id"
            )
        ).mappings().all()

    for row in rows:
        missing = [t for t in (row["missing"] or "").split(",") if t]
        written = [t for t in (row["written"] or "").split(",") if t]
        payload = json.loads(row["payload_json"])
        tables_agg = {}
        for table in set(written) | set(missing):
            if table in payload:
                pk_name = TABLES[table]["pk"]
                row_data = payload[table]
                tables_agg[table] = {row_data[pk_name]: row_data}

        store = DryRunStore({t: [] for t in tables_agg})
        store.dual_write = True
        failure = {
            "tenant": row["tenant_id"],
            "status": row["status"],
            "written": written,
            "missing": list(missing),
            "error": row["error"],
            "kind": row["kind"],
            "retry_count": row["retry_count"],
        }
        decision = retry_missing(store, {"tenant": row["tenant_id"], "tables": tables_agg}, failure)
        if decision["status"] == "retried":
            for table in missing:
                if table in payload:
                    with bind.begin() as conn:
                        _UPSERT_FNS[table](conn, payload[table])
            new_status = "resolved"
        elif decision["status"] == "exhausted":
            new_status = "exhausted"
        else:
            new_status = "rejected"

        with bind.begin() as conn:
            conn.execute(
                text(
                    "UPDATE dual_write_failures "
                    "SET status = :status, retry_count = :rc, missing = '', updated_at = now() "
                    "WHERE id = :id"
                ),
                {"status": new_status, "rc": failure["retry_count"], "id": row["id"]},
            )
        results.append(
            {
                "failure_id": row["id"],
                "entity_type": row["entity_type"],
                "entity_pk": row["entity_pk"],
                "decision": decision["status"],
                "status": new_status,
                "retry_count": failure["retry_count"],
            }
        )
    return results


def _fetch_rows(conn, sql_str: str, params: dict) -> list[dict]:
    return [dict(r) for r in conn.execute(text(sql_str), params).mappings().all()]


def reconcile_application_state(bind, *, client_id: int) -> dict:
    """Reconcile V1 operational rows vs V2 shadow tables for client_id + webhook_logs."""
    ensure_shadow_schema(bind)
    lead_cols = ", ".join(LEAD_COLUMNS.keys())
    v2_lead_cols = "v1_lead_id AS id, " + ", ".join(c for c in LEAD_COLUMNS if c != "id")

    with bind.connect() as conn:
        v1_sessions = _fetch_rows(
            conn,
            "SELECT id, client_id, follow_up_count, status, created_at, last_activity_at "
            "FROM sessions WHERE client_id = :cid ORDER BY id",
            {"cid": client_id},
        )
        v2_sessions = _fetch_rows(
            conn,
            "SELECT id, client_id, follow_up_count, status, created_at, last_activity_at "
            "FROM v2.sessions WHERE client_id = :cid ORDER BY id",
            {"cid": client_id},
        )
        v1_leads = _fetch_rows(
            conn,
            f"SELECT {lead_cols} FROM leads WHERE client_id = :cid ORDER BY id",
            {"cid": client_id},
        )
        v2_leads = _fetch_rows(
            conn,
            f"SELECT {v2_lead_cols} FROM v2.leads WHERE client_id = :cid ORDER BY v1_lead_id",
            {"cid": client_id},
        )
        v1_messages = _fetch_rows(
            conn,
            "SELECT id, session_id, client_id, role, content, timestamp "
            "FROM messages WHERE client_id = :cid ORDER BY id",
            {"cid": client_id},
        )
        v2_messages = _fetch_rows(
            conn,
            "SELECT v1_message_id AS id, session_id, client_id, role, content, timestamp "
            "FROM v2.messages WHERE client_id = :cid ORDER BY v1_message_id",
            {"cid": client_id},
        )
        v1_webhooks = _fetch_rows(
            conn,
            "SELECT message_sid, processed_at FROM webhook_logs ORDER BY message_sid",
            {},
        )
        v2_webhooks = _fetch_rows(
            conn,
            "SELECT message_sid, processed_at FROM v2.webhook_logs ORDER BY message_sid",
            {},
        )

    tables = {
        "sessions": reconcile_table(v1_sessions, v2_sessions, TABLES["sessions"]),
        "leads": reconcile_table(v1_leads, v2_leads, TABLES["leads"]),
        "messages": reconcile_table(v1_messages, v2_messages, TABLES["messages"]),
        "webhook_logs": reconcile_table(v1_webhooks, v2_webhooks, TABLES["webhook_logs"]),
    }
    return {
        "ok": all(res["ok"] for res in tables.values()),
        "client_id": client_id,
        "tables": tables,
    }


def _cli_write_and_wait(args) -> int:
    """Run real process_unified_lead with partial shadow failure injected, then wait for kill."""
    import asyncio
    from sqlalchemy.orm import sessionmaker
    import agent as agent_mod
    import main as main_mod
    from models import Client

    assert_loopback_isolated_dsn(args.dsn)
    engine = create_engine(sqlalchemy_dsn(args.dsn))
    ensure_shadow_schema(engine)
    SessionFactory = sessionmaker(bind=engine)

    # Mock LLM reply so the process stays deterministic and offline in test mode.
    prev_dw = settings.V2_DUAL_WRITE
    prev_tm = settings.TEST_MODE
    settings.V2_DUAL_WRITE = True
    settings.TEST_MODE = True
    main_mod.settings.V2_DUAL_WRITE = True

    with SessionFactory() as db:
        client = db.query(Client).filter(Client.id == args.client_id).first()
        if client is None:
            raise RuntimeError(f"missing test client id={args.client_id}")

        async def _fake_chat(session_id, user_message, db_sess, client_id=1, is_background=False):
            # Persist a real Message row on V1 and dual-write it cleanly.
            from models import Lead, Message, Session as SessionModel

            sess = db_sess.query(SessionModel).filter(SessionModel.id == session_id).first()
            lead = db_sess.query(Lead).filter(Lead.session_id == session_id).first()
            m = Message(session_id=session_id, client_id=client_id, role="user", content=user_message)
            db_sess.add(m)
            db_sess.commit()
            dual_write_message(db_sess, m)
            if sess and lead:
                dual_write_lead_aggregate(db_sess, sess, lead)
            return "Hello! How can I help?"

        main_mod._select_chat_fn = lambda: _fake_chat
        with use_dual_write_failure_injection(["leads"], error="injected_worker_crash"):
            payload = main_mod.LeadIngestionPayload(
                session_id=args.session_id,
                source="whatsapp",
                message=args.message,
                name="Crash Recovery Lead",
                phone="+919800011223",
                location="Baner",
                budget="90L",
                property_type="2BHK",
                intent="buy",
                whatsapp_opt_in=True,
            )
            asyncio.run(main_mod.process_unified_lead(payload, db, client_id=args.client_id))

    settings.V2_DUAL_WRITE = prev_dw
    settings.TEST_MODE = prev_tm
    print(f"READY pid={os.getpid()} session={args.client_id}_{args.session_id}", flush=True)
    time.sleep(30)
    return 0


def _cli_recover(args) -> int:
    assert_loopback_isolated_dsn(args.dsn)
    engine = create_engine(sqlalchemy_dsn(args.dsn))
    try:
        recovered = recover_pending_failures(engine)
        reconciled = reconcile_application_state(engine, client_id=args.client_id)
    finally:
        engine.dispose()
    print(
        f"RECOVERED pid={os.getpid()} count={len(recovered)} ok={str(reconciled['ok']).lower()}",
        flush=True,
    )
    return 0 if reconciled["ok"] else 1


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--client-id", type=int, default=1)
    parser.add_argument("--session-id", default="app_dw_restart_sess")
    parser.add_argument("--message", default="Need 2BHK in Baner")
    parser.add_argument("--write-and-wait", action="store_true")
    parser.add_argument("--recover", action="store_true")
    args = parser.parse_args(argv)
    if args.write_and_wait:
        return _cli_write_and_wait(args)
    if args.recover:
        return _cli_recover(args)
    parser.error("specify --write-and-wait or --recover")
    return 2


if __name__ == "__main__":
    # Import through the canonical module name so ContextVars/globals match app imports.
    from app.migration.app_dual_write import main as _canonical_main

    sys.exit(_canonical_main())
