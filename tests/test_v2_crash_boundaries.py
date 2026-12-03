"""M-08: the reconciliation sweep repairs four real crash boundaries.

Every repair runs in a *different* operating-system process from the one that
crashed. The crashed child calls ``os._exit(1)`` before the next boundary
commits, so an in-process exception cannot stand in for a crash.

Throwaway database ``v2_crash_before_record`` on ``127.0.0.1`` only. Created by
this module, dropped afterwards. Never touches ``realestate_db``,
``LIVE_DATABASE_URL``, or Render.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import psycopg2
import pytest
from psycopg2 import sql
from sqlalchemy import create_engine

from app.migration.app_dual_write import (
    assert_loopback_isolated_dsn,
    ensure_shadow_schema,
    sqlalchemy_dsn,
)
from database import Base
from models import Client

ROOT = Path(__file__).resolve().parents[1]
ADMIN_DSN = "postgresql://realestate:localpass@127.0.0.1:5432/postgres"
DRILL_DB = "v2_crash_before_record"
DRILL_DSN = f"postgresql://realestate:localpass@127.0.0.1:5432/{DRILL_DB}"

WORKER = "app.migration.crash_boundary_worker"


def _reset_db() -> None:
    assert_loopback_isolated_dsn(ADMIN_DSN)
    assert_loopback_isolated_dsn(DRILL_DSN)
    conn = psycopg2.connect(ADMIN_DSN)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (DRILL_DB,),
            )
            cur.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    sql.Identifier(DRILL_DB)
                )
            )
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(DRILL_DB)))
    finally:
        conn.close()


def _drop_db() -> None:
    conn = psycopg2.connect(ADMIN_DSN)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (DRILL_DB,),
            )
            cur.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    sql.Identifier(DRILL_DB)
                )
            )
    finally:
        conn.close()


@pytest.fixture()
def crash_db():
    _reset_db()
    engine = create_engine(sqlalchemy_dsn(DRILL_DSN))
    Base.metadata.create_all(bind=engine)
    ensure_shadow_schema(engine)
    from sqlalchemy.orm import sessionmaker

    with sessionmaker(bind=engine)() as db:
        db.add(
            Client(
                id=1,
                company_name="Crash Boundary Realty",
                email="crash-boundary@local.test",
                hashed_password="not-a-real-password-hash",
                api_key="crash-boundary-api-key",
                is_api_key_hashed=False,
                is_active=True,
                twilio_phone_number="+14155238886",
                twilio_auth_token="crash_boundary_twilio_auth_token_32",
                twilio_account_sid="AC_crash_boundary_123",
            )
        )
        db.commit()
    engine.dispose()
    try:
        yield
    finally:
        _drop_db()


def _run(*args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.pop("LIVE_DATABASE_URL", None)
    return subprocess.run(
        [sys.executable, "-m", WORKER, *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
    )


def _kv(proc: subprocess.CompletedProcess, prefix: str) -> dict[str, str]:
    for line in proc.stdout.splitlines():
        if not line.startswith(prefix):
            continue
        out: dict[str, str] = {}
        for token in line[len(prefix):].split():
            if "=" in token:
                key, _, value = token.partition("=")
                out[key] = value
        return out
    raise AssertionError(f"no {prefix} line in:\n{proc.stdout}\n{proc.stderr}")


def _readback() -> dict[str, str]:
    proc = _run("--readback")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return _kv(proc, "READBACK")


def _sweep() -> dict[str, str]:
    proc = _run("--sweep")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return _kv(proc, "SWEEP")


def test_case_a_killed_before_failure_row_sweep_repairs(crash_db):
    """V1 committed, no failure row, no v2 row. Sweep restores parity."""
    proc = _run("--case", "a")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "READY case=a" in proc.stdout

    before = _readback()
    assert before["v1_leads"] == "1"
    assert before["v1_sessions"] == "1"
    assert before["v2_leads"] == "0"
    assert before["v2_sessions"] == "0"
    assert before["failure_row_present"] == "false"
    assert before["reconcile_ok"] == "false"
    print(
        "CRASH_CASE_A failure_row_present=false staging_claim=false "
        "render_used=false live_database_used=false"
    )

    repaired = _sweep()
    assert repaired["repaired_leads"] == "1"
    assert repaired["repaired_sessions"] == "1"
    assert repaired["duplicate"] == "false"

    after = _readback()
    assert after["v2_leads"] == "1"
    assert after["v2_sessions"] == "1"
    assert after["reconcile_ok"] == "true"


def test_case_b_failure_row_then_recover_pending(crash_db):
    """V1 committed + failure row committed, killed before the v2 write."""
    proc = _run("--case", "b")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "READY case=b" in proc.stdout

    before = _readback()
    assert before["v1_leads"] == "1"
    assert before["v2_leads"] == "0"
    assert before["failure_row_present"] == "true"
    assert before["open_failures"] == "1"
    assert before["reconcile_ok"] == "false"

    recover = _run("--recover")
    assert recover.returncode == 0, recover.stdout + recover.stderr
    recovered = _kv(recover, "RECOVER ")
    assert recovered["rows"] == "1"
    assert "status=resolved" in recover.stdout

    after = _readback()
    assert after["v2_leads"] == "1"
    assert after["v2_sessions"] == "1"
    assert after["open_failures"] == "0"
    assert after["reconcile_ok"] == "true"


def test_case_c_partial_writes_only_missing_are_repaired(crash_db):
    """One of two leads/messages/webhooks reached v2; sweep fills the gap."""
    proc = _run("--case", "c")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "READY case=c" in proc.stdout

    before = _readback()
    assert before["v1_sessions"] == "2"
    assert before["v2_sessions"] == "1"
    assert before["v1_leads"] == "2"
    assert before["v2_leads"] == "1"
    assert before["v1_messages"] == "2"
    assert before["v2_messages"] == "1"
    assert before["v1_webhooks"] == "2"
    assert before["v2_webhooks"] == "1"
    assert before["reconcile_ok"] == "false"

    repaired = _sweep()
    assert repaired["repaired_sessions"] == "1"
    assert repaired["repaired_leads"] == "1"
    assert repaired["repaired_messages"] == "1"
    assert repaired["repaired_webhooks"] == "1"
    assert repaired["duplicate"] == "false"

    after = _readback()
    assert after["v2_sessions"] == after["v1_sessions"]
    assert after["v2_leads"] == after["v1_leads"]
    assert after["v2_messages"] == after["v1_messages"]
    assert after["v2_webhooks"] == after["v1_webhooks"]
    assert after["reconcile_ok"] == "true"


def test_case_d_replay_adds_no_second_shadow_row(crash_db):
    """Replaying the recovery is idempotent: no duplicate, parity holds."""
    proc = _run("--case", "d")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "READY case=d" in proc.stdout

    first = _sweep()
    assert first["repaired_leads"] == "1"
    assert first["duplicate"] == "false"

    second = _sweep()
    assert second["repaired_leads"] == "0"
    assert second["repaired_sessions"] == "0"
    assert second["repaired_messages"] == "0"
    assert second["repaired_webhooks"] == "0"
    assert second["duplicate"] == "false"

    after = _readback()
    assert after["v2_leads"] == "1"
    assert after["duplicate"] == "false"
    assert after["reconcile_ok"] == "true"


def test_sweep_is_a_repair_tool_not_the_live_adapter():
    """The sweep must not consult the flag or touch V1 writes."""
    source = (ROOT / "app" / "migration" / "reconciliation_sweep.py").read_text(
        encoding="utf-8"
    )
    assert "is_dual_write_enabled(" not in source.replace(
        "``is_dual_write_enabled()``", ""
    )
    assert "settings.V2_DUAL_WRITE" not in source
    assert "dual_write_failures" in source
    assert "v2_dual_write_failures" not in source
    assert "staging_claim" in source
    assert "render_used" in source
    assert "live_database_used" in source

    worker = (ROOT / "app" / "migration" / "crash_boundary_worker.py").read_text(
        encoding="utf-8"
    )
    assert "os._exit(1)" in worker
    assert "assert_loopback_isolated_dsn" in worker


def test_sweep_cli_refuses_a_non_loopback_dsn(monkeypatch):
    from app.migration import reconciliation_sweep as sweep_mod

    with pytest.raises(ValueError):
        sweep_mod.main(["--dsn", "postgresql://u:p@db.render.com:5432/x"])
