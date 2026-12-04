"""Crash-boundary worker for the M-08 reconciliation sweep proof.

This is the process that gets killed. A *different* operating-system process
does the readback / repair, so an in-process exception cannot stand in for a
crash. Throwaway database ``v2_crash_before_record`` on ``127.0.0.1`` only.

Cases (see ``plans/TRACK_B_ARITRO_EXECUTION.md`` §3):

* ``a`` — V1 committed, killed before ``dual_write_failures`` commits.
* ``b`` — V1 committed and a failure row committed, killed before the v2 write.
* ``c`` — partial v2 writes across leads, messages, and webhook rows.
* ``d`` — V1 committed; the test replays the sweep twice (no second shadow row).

Never imports ``database`` (that engine targets the application DSN) and never
reads ``LIVE_DATABASE_URL``. ``assert_loopback_isolated_dsn`` runs before any
connection.
"""

from __future__ import annotations

import argparse
import os
import sys
from urllib.parse import urlparse

from sqlalchemy import create_engine, text

from app.migration.app_dual_write import (
    _execute_shadow_aggregate,
    assert_loopback_isolated_dsn,
    ensure_shadow_schema,
    recover_pending_failures,
    reconcile_application_state,
    sqlalchemy_dsn,
)
from app.migration.dry_run import LEAD_COLUMNS
from app.migration.reconciliation_sweep import sweep

DRILL_DB = "v2_crash_before_record"
DRILL_DSN = f"postgresql://realestate:localpass@127.0.0.1:5432/{DRILL_DB}"
CLIENT_ID = 1

_SESSION_COLS = (
    "id",
    "client_id",
    "follow_up_count",
    "status",
    "created_at",
    "last_activity_at",
)
_MESSAGE_COLS = ("id", "session_id", "client_id", "role", "content", "timestamp")


def _engine():
    assert_loopback_isolated_dsn(DRILL_DSN)
    if urlparse(DRILL_DSN).path.lstrip("/") != DRILL_DB:
        raise RuntimeError("refusing a database other than v2_crash_before_record")
    return create_engine(sqlalchemy_dsn(DRILL_DSN))


def _insert_v1_session(conn, session_id: str) -> None:
    conn.execute(
        text(
            "INSERT INTO sessions (id, client_id, follow_up_count, status) "
            "VALUES (:id, :cid, 0, 'active') ON CONFLICT (id) DO NOTHING"
        ),
        {"id": session_id, "cid": CLIENT_ID},
    )


def _insert_v1_lead(conn, session_id: str, name: str) -> int:
    return int(
        conn.execute(
            text(
                "INSERT INTO leads (session_id, client_id, name, funnel_stage) "
                "VALUES (:sid, :cid, :name, 'New') RETURNING id"
            ),
            {"sid": session_id, "cid": CLIENT_ID, "name": name},
        ).scalar_one()
    )


def _insert_v1_message(conn, session_id: str, content: str) -> int:
    return int(
        conn.execute(
            text(
                "INSERT INTO messages (session_id, client_id, role, content) "
                "VALUES (:sid, :cid, 'user', :content) RETURNING id"
            ),
            {"sid": session_id, "cid": CLIENT_ID, "content": content},
        ).scalar_one()
    )


def _lead_row(conn, lead_id: int) -> dict:
    cols = ", ".join(LEAD_COLUMNS)
    return dict(
        conn.execute(
            text(f"SELECT {cols} FROM leads WHERE id = :id"), {"id": lead_id}
        )
        .mappings()
        .one()
    )


def _session_row(conn, session_id: str) -> dict:
    cols = ", ".join(_SESSION_COLS)
    return dict(
        conn.execute(
            text(f"SELECT {cols} FROM sessions WHERE id = :id"), {"id": session_id}
        )
        .mappings()
        .one()
    )


def _message_row(conn, message_id: int) -> dict:
    cols = ", ".join(_MESSAGE_COLS)
    return dict(
        conn.execute(
            text(f"SELECT {cols} FROM messages WHERE id = :id"), {"id": message_id}
        )
        .mappings()
        .one()
    )


def _write_case_a(engine, session_id: str) -> None:
    with engine.begin() as conn:
        _insert_v1_session(conn, session_id)
        _insert_v1_lead(conn, session_id, "crash-a")


def _write_case_b(engine, session_id: str) -> None:
    with engine.begin() as conn:
        _insert_v1_session(conn, session_id)
        lead_id = _insert_v1_lead(conn, session_id, "crash-b")
        session_row = _session_row(conn, session_id)
        lead_row = _lead_row(conn, lead_id)

    # The adapter commits the V1 rows, then commits a failure row, then dies
    # before the v2 upsert. Nothing in v2.* is written.
    _execute_shadow_aggregate(
        engine,
        entity_type="lead_aggregate",
        entity_pk=str(lead_id),
        tenant_id=str(CLIENT_ID),
        phase="after_v1_lead_commit",
        tables_payload={
            "sessions": {session_id: session_row},
            "leads": {lead_id: lead_row},
        },
        ordered_tables=("sessions", "leads"),
        fail_tables=["sessions", "leads"],
        error_label="injected_crash",
    )


def _write_case_c(engine) -> None:
    from app.migration.app_dual_write import upsert_shadow_row

    sessions = ("crash_c1", "crash_c2")
    with engine.begin() as conn:
        payload = {}
        for sid in sessions:
            _insert_v1_session(conn, sid)
            lead_id = _insert_v1_lead(conn, sid, f"{sid}-lead")
            message_id = _insert_v1_message(conn, sid, f"{sid}-message")
            payload[sid] = {
                "session": _session_row(conn, sid),
                "lead": _lead_row(conn, lead_id),
                "message": _message_row(conn, message_id),
            }
        conn.execute(
            text(
                "INSERT INTO webhook_logs (message_sid) VALUES ('SM_CRASH_C_1'), "
                "('SM_CRASH_C_2') ON CONFLICT DO NOTHING"
            )
        )

    # Partial: only the first session/lead/message and the first webhook row
    # reach v2. The second of each stays missing and must be repaired.
    first = sessions[0]
    upsert_shadow_row(engine, "sessions", payload[first]["session"])
    upsert_shadow_row(engine, "leads", payload[first]["lead"])
    upsert_shadow_row(engine, "messages", payload[first]["message"])
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO v2.webhook_logs (message_sid) VALUES ('SM_CRASH_C_1') "
                "ON CONFLICT DO NOTHING"
            )
        )


def _run_case(case: str) -> int:
    engine = _engine()
    try:
        ensure_shadow_schema(engine)
        if case == "a":
            _write_case_a(engine, "crash_a")
        elif case == "b":
            _write_case_b(engine, "crash_b")
        elif case == "c":
            _write_case_c(engine)
        elif case == "d":
            _write_case_a(engine, "crash_d")
        else:
            raise SystemExit(f"unknown case {case}")
    finally:
        engine.dispose()

    print(f"READY case={case} pid={os.getpid()}", flush=True)
    # No atexit hook and no open transaction. The missing work is never done on
    # the way out; a new OS process must repair it.
    os._exit(1)


def _run_sweep() -> int:
    engine = _engine()
    try:
        report = sweep(engine, client_id=CLIENT_ID)
    finally:
        engine.dispose()
    print(
        "SWEEP pid={pid} repaired_sessions={rs} repaired_leads={rl} "
        "repaired_messages={rm} repaired_webhooks={rw} pending_failures={p} "
        "missing_after={m} duplicate={d} staging_claim=false render_used=false "
        "live_database_used=false".format(
            pid=os.getpid(),
            rs=report["repaired"]["sessions"],
            rl=report["repaired"]["leads"],
            rm=report["repaired"]["messages"],
            rw=report["repaired"]["webhook_logs"],
            p=report["pending_failures"],
            m=report["missing_after"],
            d=str(report["duplicate"]).lower(),
        ),
        flush=True,
    )
    return 0 if report["ok"] else 1


def _run_recover() -> int:
    engine = _engine()
    try:
        results = recover_pending_failures(engine)
    finally:
        engine.dispose()
    print(f"RECOVER pid={os.getpid()} rows={len(results)}", flush=True)
    for result in results:
        print(
            f"RECOVER_ROW failure_id={result['failure_id']} "
            f"decision={result['decision']} status={result['status']}",
            flush=True,
        )
    return 0


def _run_readback() -> int:
    engine = _engine()
    try:
        with engine.connect() as conn:
            v1_leads = conn.execute(text("SELECT count(*) FROM leads")).scalar()
            v1_sessions = conn.execute(text("SELECT count(*) FROM sessions")).scalar()
            v1_messages = conn.execute(text("SELECT count(*) FROM messages")).scalar()
            v1_webhooks = conn.execute(
                text("SELECT count(*) FROM webhook_logs")
            ).scalar()
            v2_leads = conn.execute(text("SELECT count(*) FROM v2.leads")).scalar()
            v2_sessions = conn.execute(text("SELECT count(*) FROM v2.sessions")).scalar()
            v2_messages = conn.execute(text("SELECT count(*) FROM v2.messages")).scalar()
            v2_webhooks = conn.execute(
                text("SELECT count(*) FROM v2.webhook_logs")
            ).scalar()
            failures = conn.execute(
                text("SELECT count(*) FROM dual_write_failures")
            ).scalar()
            open_failures = conn.execute(
                text(
                    "SELECT count(*) FROM dual_write_failures WHERE status = 'open'"
                )
            ).scalar()
            duplicate = conn.execute(
                text(
                    "SELECT count(*) FROM ("
                    "  SELECT v1_lead_id FROM v2.leads "
                    "  GROUP BY v1_lead_id HAVING count(*) > 1"
                    ") AS d"
                )
            ).scalar()
        reconcile = reconcile_application_state(engine, client_id=CLIENT_ID)
    finally:
        engine.dispose()

    print(
        "READBACK pid={pid} v1_sessions={vs} v1_leads={vl} v1_messages={vm} "
        "v1_webhooks={vw} v2_sessions={xs} v2_leads={xl} v2_messages={xm} "
        "v2_webhooks={xw} failures={f} open_failures={o} "
        "failure_row_present={frp} duplicate={dup} reconcile_ok={ok} "
        "staging_claim=false render_used=false live_database_used=false".format(
            pid=os.getpid(),
            vs=v1_sessions,
            vl=v1_leads,
            vm=v1_messages,
            vw=v1_webhooks,
            xs=v2_sessions,
            xl=v2_leads,
            xm=v2_messages,
            xw=v2_webhooks,
            f=failures,
            o=open_failures,
            frp=str(int(failures) > 0).lower(),
            dup=str(int(duplicate) > 0).lower(),
            ok=str(reconcile["ok"]).lower(),
        ),
        flush=True,
    )
    # Readback reports state; it never fails the probe on an inconsistent row.
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=("a", "b", "c", "d"))
    parser.add_argument("--sweep", action="store_true")
    parser.add_argument("--recover", action="store_true")
    parser.add_argument("--readback", action="store_true")
    args = parser.parse_args(argv)

    if args.sweep:
        return _run_sweep()
    if args.recover:
        return _run_recover()
    if args.readback:
        return _run_readback()
    if not args.case:
        parser.error("one of --case/--sweep/--recover/--readback is required")
    return _run_case(args.case)


if __name__ == "__main__":
    sys.exit(main())
