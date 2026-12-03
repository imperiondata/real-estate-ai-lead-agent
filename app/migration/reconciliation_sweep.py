"""Repair V1 rows that committed without a shadow row.

A process can die after the V1 commit and before the adapter records anything:
no ``v2.*`` row, no ``dual_write_failures`` row. ``recover_pending_failures``
cannot see that gap because there is nothing to read. This sweep compares V1
and V2 for one client and re-applies the shadow upsert for rows that are
missing *and* have no open failure row.

It is a repair tool, not the live adapter:

* It never calls ``is_dual_write_enabled()`` and never toggles the flag. The
  parent process must still observe ``V2_DUAL_WRITE=False`` afterwards.
* It never writes V1. V1 is authoritative.
* A missing row with an open failure row is left to ``recover_pending_failures``
  (the adapter already recorded it).
* Upserts are ``ON CONFLICT``, so running the sweep twice cannot duplicate a
  shadow row.

Throwaway loopback databases only. ``assert_loopback_isolated_dsn`` runs before
any connection in the CLI and in the test.
"""

from __future__ import annotations

import argparse
import logging
import sys
from typing import Optional
from urllib.parse import urlparse

from sqlalchemy import create_engine, text

from app.migration.app_dual_write import (
    assert_loopback_isolated_dsn,
    ensure_shadow_schema,
    sqlalchemy_dsn,
    upsert_shadow_row,
)
from app.migration.dry_run import LEAD_COLUMNS

logger = logging.getLogger("reconciliation_sweep")

LEAD_PHASE = "after_v1_lead_commit"
MESSAGE_PHASE = "after_v1_message_commit"
WEBHOOK_PHASE = "after_v1_webhook_commit"

_SESSION_COLS = (
    "id",
    "client_id",
    "follow_up_count",
    "status",
    "created_at",
    "last_activity_at",
)
_MESSAGE_COLS = ("id", "session_id", "client_id", "role", "content", "timestamp")
_WEBHOOK_COLS = ("message_sid", "processed_at")


def _rows(conn, sql_str: str, params: Optional[dict] = None) -> list[dict]:
    return [
        dict(row)
        for row in conn.execute(text(sql_str), params or {}).mappings().all()
    ]


def _open_failure_keys(conn) -> set[tuple[str, str, str]]:
    rows = _rows(
        conn,
        "SELECT entity_type, entity_pk, phase FROM dual_write_failures "
        "WHERE status = 'open'",
    )
    return {(r["entity_type"], str(r["entity_pk"]), r["phase"]) for r in rows}


def _count(conn, sql_str: str, params: Optional[dict] = None) -> int:
    return int(conn.execute(text(sql_str), params or {}).scalar() or 0)


def sweep(bind, *, client_id: int) -> dict:
    """Repair missing shadow rows for ``client_id`` and return a report."""
    ensure_shadow_schema(bind)

    lead_cols = ", ".join(LEAD_COLUMNS)
    v2_lead_ids_sql = (
        "SELECT v1_lead_id AS id FROM v2.leads WHERE client_id = :cid"
    )

    with bind.connect() as conn:
        v1_leads = _rows(
            conn,
            f"SELECT {lead_cols} FROM leads WHERE client_id = :cid ORDER BY id",
            {"cid": client_id},
        )
        v2_lead_ids = {r["id"] for r in _rows(conn, v2_lead_ids_sql, {"cid": client_id})}
        v1_sessions = _rows(
            conn,
            f"SELECT {', '.join(_SESSION_COLS)} FROM sessions "
            "WHERE client_id = :cid ORDER BY id",
            {"cid": client_id},
        )
        v2_session_ids = {
            r["id"]
            for r in _rows(
                conn,
                "SELECT id FROM v2.sessions WHERE client_id = :cid",
                {"cid": client_id},
            )
        }
        v1_messages = _rows(
            conn,
            f"SELECT {', '.join(_MESSAGE_COLS)} FROM messages "
            "WHERE client_id = :cid ORDER BY id",
            {"cid": client_id},
        )
        v2_message_ids = {
            r["id"]
            for r in _rows(
                conn,
                "SELECT v1_message_id AS id FROM v2.messages WHERE client_id = :cid",
                {"cid": client_id},
            )
        }
        v1_webhooks = _rows(
            conn,
            f"SELECT {', '.join(_WEBHOOK_COLS)} FROM webhook_logs ORDER BY message_sid",
        )
        v2_webhook_sids = {
            r["message_sid"]
            for r in _rows(conn, "SELECT message_sid FROM v2.webhook_logs")
        }
        open_keys = _open_failure_keys(conn)

    sessions_by_id = {row["id"]: row for row in v1_sessions}
    repaired = {"sessions": 0, "leads": 0, "messages": 0, "webhook_logs": 0}
    pending = 0
    skipped_no_lead = 0

    for lead in v1_leads:
        session_row = sessions_by_id.get(lead["session_id"])
        if session_row is None:
            # A lead without its session cannot be projected; the adapter would
            # have skipped it as an incomplete aggregate.
            skipped_no_lead += 1
            continue
        session_missing = session_row["id"] not in v2_session_ids
        lead_missing = lead["id"] not in v2_lead_ids
        if not session_missing and not lead_missing:
            continue

        key = ("lead_aggregate", str(lead["id"]), LEAD_PHASE)
        if key in open_keys:
            pending += 1
            continue

        if session_missing:
            upsert_shadow_row(bind, "sessions", session_row)
            v2_session_ids.add(session_row["id"])
            repaired["sessions"] += 1
        if lead_missing:
            upsert_shadow_row(bind, "leads", lead)
            v2_lead_ids.add(lead["id"])
            repaired["leads"] += 1

    for message in v1_messages:
        if message["id"] in v2_message_ids:
            continue
        key = ("message", str(message["id"]), MESSAGE_PHASE)
        if key in open_keys:
            pending += 1
            continue
        upsert_shadow_row(bind, "messages", message)
        v2_message_ids.add(message["id"])
        repaired["messages"] += 1

    for webhook in v1_webhooks:
        sid = webhook["message_sid"]
        if sid in v2_webhook_sids:
            continue
        key = ("webhook_log", str(sid), WEBHOOK_PHASE)
        if key in open_keys:
            pending += 1
            continue
        upsert_shadow_row(bind, "webhook_logs", webhook)
        v2_webhook_sids.add(sid)
        repaired["webhook_logs"] += 1

    with bind.connect() as conn:
        duplicates = _count(
            conn,
            "SELECT count(*) FROM ("
            "  SELECT v1_lead_id FROM v2.leads WHERE client_id = :cid "
            "  GROUP BY v1_lead_id HAVING count(*) > 1"
            ") AS d",
            {"cid": client_id},
        )
        still_missing = _count(
            conn,
            "SELECT count(*) FROM leads l "
            "LEFT JOIN v2.leads v ON v.v1_lead_id = l.id "
            "WHERE l.client_id = :cid AND v.v1_lead_id IS NULL",
            {"cid": client_id},
        )

    return {
        "ok": duplicates == 0,
        "client_id": client_id,
        "scanned": {
            "sessions": len(v1_sessions),
            "leads": len(v1_leads),
            "messages": len(v1_messages),
            "webhook_logs": len(v1_webhooks),
        },
        "repaired": repaired,
        "pending_failures": pending,
        "skipped_no_lead": skipped_no_lead,
        "missing_after": still_missing,
        "duplicate": duplicates > 0,
        "staging_claim": False,
        "render_used": False,
        "live_database_used": False,
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--client-id", type=int, default=1)
    args = parser.parse_args(argv)

    assert_loopback_isolated_dsn(args.dsn)
    database = urlparse(args.dsn).path.lstrip("/")
    print("RECONCILIATION_SWEEP_START", flush=True)
    print(f"engine=postgres host=127.0.0.1 database={database}", flush=True)
    print("staging_claim=false", flush=True)
    print("render_used=false", flush=True)
    print("live_database_used=false", flush=True)

    engine = create_engine(sqlalchemy_dsn(args.dsn))
    try:
        report = sweep(engine, client_id=args.client_id)
    except Exception as exc:  # noqa: BLE001
        print(f"RECONCILIATION_SWEEP_FAIL {type(exc).__name__}: {exc}", flush=True)
        return 1
    finally:
        engine.dispose()

    print(
        "SCANNED sessions={sessions} leads={leads} messages={messages} "
        "webhook_logs={webhook_logs}".format(**report["scanned"]),
        flush=True,
    )
    print(
        "REPAIRED sessions={sessions} leads={leads} messages={messages} "
        "webhook_logs={webhook_logs}".format(**report["repaired"]),
        flush=True,
    )
    print(f"PENDING_FAILURES n={report['pending_failures']}", flush=True)
    print(f"MISSING_AFTER n={report['missing_after']}", flush=True)
    print(f"DUPLICATE duplicate={str(report['duplicate']).lower()}", flush=True)
    if not report["ok"]:
        print("RECONCILIATION_SWEEP_FAIL", flush=True)
        return 1
    print("RECONCILIATION_SWEEP_PASS", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
