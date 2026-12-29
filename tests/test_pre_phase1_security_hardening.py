"""Focused unit tests for Pre-Phase-1 Security Hardening items (H3, H4, M3, H5, M4, B-01)."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


def test_h3_secure_pii_log_filter_redacts_percent_s_args():
    from main import SecurePIILogFilter

    flt = SecurePIILogFilter()
    record = logging.LogRecord(
        name="executor.whatsapp",
        level=logging.INFO,
        pathname=__file__,
        lineno=71,
        msg="Sent to %s for lead %s: %s",
        args=("+919999900001", "lead@example.test", "Call me on +919999900002"),
        exc_info=None,
    )

    assert flt.filter(record) is True
    assert flt.filter(record) is True  # idempotent when multiple handlers share filter
    rendered = record.getMessage()

    assert "9999900001" not in rendered
    assert "9999900002" not in rendered
    assert "lead@example.test" not in rendered
    assert "***-***-0001" in rendered
    assert "***-***-0002" in rendered
    assert "l***@example.test" in rendered
    assert record.args is None
    assert rendered.count("[Req:") == 1


def test_h4_csv_formula_neutralizer_and_v1_leads_export(monkeypatch):
    from app.utils.redaction import sanitize_csv_cell
    import auth as auth_mod
    from database import get_db
    import main as main_mod

    assert sanitize_csv_cell("=2+2") == "'=2+2"
    assert sanitize_csv_cell("+1+1") == "'+1+1"
    assert sanitize_csv_cell("-1+1") == "'-1+1"
    assert sanitize_csv_cell("@SUM(1,1)") == "'@SUM(1,1)"
    assert sanitize_csv_cell("\t=2+2") == "'\t=2+2"
    assert sanitize_csv_cell("\r=2+2") == "'\r=2+2"
    assert sanitize_csv_cell(" =1+1") == "' =1+1"
    assert sanitize_csv_cell("Normal Name") == "Normal Name"

    fake_lead = SimpleNamespace(
        session_id="1_+919999900201",
        name="=cmd|' /C calc'!A0",
        phone="+919999900201",
        budget="-1+1",
        location="@SUM(1,1)",
        intent="\t=2+2",
        score="Warm",
        visit_date="2026-12-30",
        updated_at=datetime(2026, 12, 29, tzinfo=timezone.utc),
    )

    class _FakeQuery:
        def filter(self, *_args, **_kwargs):
            return self

        def all(self):
            return [fake_lead]

    class _FakeDB:
        def query(self, _model):
            return _FakeQuery()

    main_mod.app.dependency_overrides[auth_mod.get_current_client] = lambda: SimpleNamespace(id=1)
    main_mod.app.dependency_overrides[get_db] = lambda: _FakeDB()
    try:
        client = TestClient(main_mod.app)
        resp = client.get("/api/v1/leads/export")
        assert resp.status_code == 200
        rows = list(csv.reader(io.StringIO(resp.text)))
        assert len(rows) == 2
        data_row = rows[1]
        assert data_row[1] == "'=cmd|' /C calc'!A0"
        assert data_row[2] == "'+919999900201"
        assert data_row[3] == "'-1+1"
        assert data_row[4] == "'@SUM(1,1)"
        assert data_row[5] == "'\t=2+2"
    finally:
        main_mod.app.dependency_overrides.clear()


def test_m3_portal_export_download_enforces_live_role_match():
    from app.api.portal_v2 import EXPORT_MARKER, download_portal_export
    from fastapi import HTTPException
    from starlette.requests import Request

    tenant_id = uuid.uuid4()
    user_id = uuid.uuid4()
    job_id = uuid.uuid4()

    class _SeqQuery:
        def __init__(self, items):
            self._items = items

        def filter(self, *_args, **_kwargs):
            return self

        def one_or_none(self):
            return self._items.pop(0)

    class _FakePortalDB:
        def __init__(self, job_obj, membership_obj):
            self._queue = [job_obj, membership_obj]

        def query(self, _model):
            return _SeqQuery(self._queue)

    req = Request({"type": "http", "headers": [], "method": "GET", "path": f"/api/v2/portal/exports/{job_id}/download"})
    user = SimpleNamespace(id=user_id)
    job = SimpleNamespace(id=job_id, tenant_id=tenant_id, actor_user_id=user_id, actor_role="client_admin")

    # Matching live role succeeds
    ok_resp = download_portal_export(
        str(job_id),
        req,
        tenant_id=None,
        user=user,
        db=_FakePortalDB(job, SimpleNamespace(role="client_admin", status="active")),
    )
    assert ok_resp.status_code == 200
    assert EXPORT_MARKER in ok_resp.body.decode("utf-8")

    # Mismatched live role (downgraded from client_admin to client_user) fails closed with 403
    with pytest.raises(HTTPException) as exc:
        download_portal_export(
            str(job_id),
            req,
            tenant_id=None,
            user=user,
            db=_FakePortalDB(job, SimpleNamespace(role="client_user", status="active")),
        )
    assert exc.value.status_code == 403


def test_h5_lifecycle_claim_check_and_generic_error_detail(monkeypatch):
    from fastapi import FastAPI
    from database import get_db
    import app.api.lifecycle as lifecycle_mod

    captured_xadd = []

    class _FakeRedis:
        async def xadd(self, stream, fields):
            captured_xadd.append((stream, json.loads(fields["data"])))

        async def aclose(self):
            return None

    class _FakeQuery:
        def filter(self, *_args, **_kwargs):
            return self

        def first(self):
            return SimpleNamespace(id=77, client_id=3)

    class _FakeDB:
        def query(self, _model):
            return _FakeQuery()

    test_app = FastAPI()
    test_app.include_router(lifecycle_mod.router)
    test_app.dependency_overrides[get_db] = lambda: _FakeDB()

    monkeypatch.setattr(lifecycle_mod.aioredis, "from_url", lambda *_a, **_kw: _FakeRedis())
    client = TestClient(test_app)
    resp = client.post(
        "/api/v1/lifecycle/events",
        json={
            "event_type": "booking.confirmed",
            "lead_id": 77,
            "payload": {
                "lead_id": 77,
                "phone": "+919999900001",
                "email": "secret@example.test",
                "custom_pii": "do-not-leak",
            },
        },
        headers={"X-Admin-Token": os.environ["ADMIN_API_KEY"]},
    )
    assert resp.status_code == 200
    assert len(captured_xadd) == 1
    envelope = captured_xadd[0][1]
    assert envelope["payload"] == {"lead_id": 77, "tenant_id": "Client_3"}
    assert "secret@example.test" not in json.dumps(envelope)
    assert "do-not-leak" not in json.dumps(envelope)

    class _BoomRedis:
        async def xadd(self, *_a, **_kw):
            raise RuntimeError("redis://internal-host:6379 auth-err")

        async def aclose(self):
            return None

    monkeypatch.setattr(lifecycle_mod.aioredis, "from_url", lambda *_a, **_kw: _BoomRedis())
    err_resp = client.post(
        "/api/v1/lifecycle/events",
        json={"event_type": "booking.confirmed", "lead_id": 77, "payload": {}},
        headers={"X-Admin-Token": os.environ["ADMIN_API_KEY"]},
    )
    assert err_resp.status_code == 500
    assert err_resp.json()["detail"] == "Failed to publish lifecycle event"
    assert "internal-host" not in err_resp.text


def test_m4_side_xadd_paths_apply_claim_check(monkeypatch):
    import publish_stub_event
    from app.workflows import competitor_monitor

    stub_events = []

    class _FakeStubRedis:
        async def xadd(self, _stream, fields):
            stub_events.append(json.loads(fields["data"]))

        async def aclose(self):
            return None

    import redis.asyncio as aioredis
    monkeypatch.setattr(aioredis, "from_url", lambda *_a, **_kw: _FakeStubRedis())
    args = SimpleNamespace(
        event_type="lead.created",
        tenant_id="Client_9",
        entity_id="88",
        payload=json.dumps({"lead_id": 88, "name": "Test PII Name", "phone": "+919999900001"}),
    )
    asyncio.run(publish_stub_event.main(args))
    assert len(stub_events) == 1
    assert stub_events[0]["payload"] == {"lead_id": 88, "tenant_id": "Client_9"}

    # Competitor monitor claim check
    class _FakeCompQuery:
        def __init__(self, rows):
            self._rows = rows

        def filter(self, *_args, **_kwargs):
            return self

        def order_by(self, *_args, **_kwargs):
            return self

        def limit(self, *_args, **_kwargs):
            return self

        def all(self):
            return self._rows

    class _FakeCompDB:
        def __init__(self):
            self.calls = 0

        def query(self, _model):
            self.calls += 1
            if self.calls == 1:
                return _FakeCompQuery([SimpleNamespace(id=55, session_id="4_x", intent="Acme", location="L", property_type="2BHK")])
            return _FakeCompQuery([SimpleNamespace(content="comparing Acme quote")])

    monkeypatch.setattr(competitor_monitor.settings, "COMPETITOR_KEYWORDS", "Acme")
    monkeypatch.setattr(competitor_monitor, "competitor_signals", lambda _t: {"alert": True, "matches": ["Acme"], "monitored": ["Acme"]})
    envelopes = competitor_monitor._scan_client(_FakeCompDB(), SimpleNamespace(id=4))
    assert len(envelopes) == 1

    comp_events = []

    class _FakeCompRedis:
        async def xadd(self, _stream, fields):
            comp_events.append(json.loads(fields["data"]))

        async def aclose(self):
            return None

    monkeypatch.setattr(competitor_monitor.aioredis, "from_url", lambda *_a, **_kw: _FakeCompRedis())
    asyncio.run(competitor_monitor._publish(envelopes))
    assert len(comp_events) == 1
    assert comp_events[0]["payload"] == {"lead_id": 55, "tenant_id": "Client_4"}


def test_b01_verify_restore_integrity_requires_db_url():
    proc = subprocess.run(
        [sys.executable, "scripts/verify_restore_integrity.py"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        env={"PATH": os.environ.get("PATH", ""), "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")},
    )
    assert proc.returncode == 2
    assert "required" in proc.stderr.lower()
    src = (ROOT / "scripts" / "verify_restore_integrity.py").read_text(encoding="utf-8")
    assert "localhost:5432" not in src
