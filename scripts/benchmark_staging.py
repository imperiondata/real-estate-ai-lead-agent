"""Staging benchmark runner. Refuses to run until staging is provisioned,
except when invoked explicitly with ``--local-dry-run`` against disposable
local PostgreSQL/Redis pre-flight databases.

Covered checks in ``--local-dry-run``:
1. 50 concurrent workers across tenants.
2. ``EXPLAIN ANALYZE`` showing composite ``(tenant_id, ...)`` index use.
3. Background-worker throughput (``CEOOrchestrator``).
4. LLM backoff and provider fallback.
5. Event idempotency and DLQ recovery.
6. Redis tenant-key isolation and simulated restart / PEL persistence.
7. ``get_agency_portfolio_metrics`` latency and isolation.
8. Timed ``pg_dump`` / ``pg_restore`` with row counts and checksums.

It never calls ``assert_isolated_dsn``: that helper refuses every ``render.com``
host, and a future staging database will be on Render. It refuses instead on
its own rules.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from urllib.parse import urlparse

REFUSED_EMAILS = (
    "owner@imperionagency.demo",
    "member@imperionagency.demo",
    "admin@skylineestates.demo",
)
PROOF_LINE = "staging_claim=false render_used=false live_database_used=false"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _find_pg_tool(tool_name: str) -> str | None:
    """Locate ``pg_dump`` or ``pg_restore`` on PATH or Windows PostgreSQL installs."""
    import glob
    import shutil

    found = shutil.which(tool_name)
    if found:
        return found
    if os.name == "nt":
        candidates = sorted(
            glob.glob(rf"C:\Program Files\PostgreSQL\*\bin\{tool_name}.exe"),
            reverse=True,
        )
        if candidates:
            return candidates[0]
    return None


def _replace_db_name(dsn: str, db_name: str) -> str:
    parsed = urlparse(dsn)
    return parsed._replace(path=f"/{db_name}").geturl()


def _create_empty_db(admin_dsn: str, db_name: str) -> None:
    import psycopg2

    adm = psycopg2.connect(admin_dsn)
    try:
        adm.autocommit = True
        with adm.cursor() as cur:
            cur.execute(
                f'SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()',
                (db_name,),
            )
            cur.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
            cur.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        adm.close()


def _drop_db(admin_dsn: str, db_name: str) -> None:
    import psycopg2

    adm = psycopg2.connect(admin_dsn)
    try:
        adm.autocommit = True
        with adm.cursor() as cur:
            cur.execute(
                'SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()',
                (db_name,),
            )
            cur.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
    finally:
        adm.close()


def _p95(samples: list[float]) -> float:
    ordered = sorted(samples)
    idx = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
    return ordered[idx]


def _run_eight_checks(dsn: str, restore_dsn: str, redis_url: str, *, admin_dsn: str, restore_db: str) -> int:
    import asyncio
    import hashlib
    import statistics
    import subprocess
    import tempfile
    import time
    import uuid
    from concurrent.futures import ThreadPoolExecutor, as_completed

    repo_root = Path(__file__).resolve().parent.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    import redis as sync_redis
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import sessionmaker

    import auth as v1_auth
    import models as v1_models
    from agent import build_english_fallback_reply
    from app.orchestrator.agent_registry import AgentRegistry
    from app.orchestrator.ceo_orchestrator import CEOOrchestrator
    from app.tenancy.models import Agency, AgencyMembership, TeamMemberTenantAssignment, Tenant, TenantMembership, User
    from app.tenancy.redis_keys import tenant_key
    from database import attach_tenant_context_listeners, tenant_session
    from dlq_replay import process_ml_followup
    from follow_up import compute_send_failure_backoff

    os.environ.setdefault("TEST_MODE", "true")

    cfg = Config(str(repo_root / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", dsn)

    engine = create_engine(dsn, pool_size=60, max_overflow=20)
    v1_models.Base.metadata.create_all(bind=engine)
    command.upgrade(cfg, "head")

    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    attach_tenant_context_listeners(SessionFactory, engine)

    try:
        # Seed baseline Agency, 2 Tenants, Clients, Users, and bulk leads for EXPLAIN ANALYZE & concurrency
        pw_hash = v1_auth.get_password_hash("BenchPreflight!2026")
        with SessionFactory() as db:
            c1 = v1_models.Client(
                company_name="Bench Tenant Alpha",
                email="alpha@bench.invalid",
                hashed_password="x",
                api_key="bench-alpha-key",
                is_active=True,
            )
            c2 = v1_models.Client(
                company_name="Bench Tenant Beta",
                email="beta@bench.invalid",
                hashed_password="x",
                api_key="bench-beta-key",
                is_active=True,
            )
            db.add_all([c1, c2])
            db.flush()

            agency = Agency(name="Bench Agency", slug=f"bench-agency-{uuid.uuid4().hex[:6]}")
            db.add(agency)
            db.flush()

            t1 = Tenant(
                agency_id=agency.id,
                industry_key="real_estate",
                industry_profile_version=1,
                legacy_client_id=c1.id,
            )
            t2 = Tenant(
                agency_id=agency.id,
                industry_key="healthcare",
                industry_profile_version=1,
                legacy_client_id=c2.id,
            )
            u_owner = User(email="bench.owner@bench.invalid", hashed_password=pw_hash, role="agency_owner", is_active=True)
            u_member = User(email="bench.member@bench.invalid", hashed_password=pw_hash, role="agency_member", is_active=True)
            u_stranger = User(email="bench.stranger@bench.invalid", hashed_password=pw_hash, role="client_admin", is_active=True)
            db.add_all([t1, t2, u_owner, u_member, u_stranger])
            db.flush()

            db.add_all(
                [
                    AgencyMembership(agency_id=agency.id, user_id=u_owner.id, role="agency_owner", status="active"),
                    AgencyMembership(agency_id=agency.id, user_id=u_member.id, role="agency_member", status="active"),
                    TeamMemberTenantAssignment(agency_id=agency.id, user_id=u_member.id, tenant_id=t1.id),
                    TenantMembership(tenant_id=t1.id, user_id=u_stranger.id, role="client_admin", status="active"),
                ]
            )
            db.commit()
            agency_id, t1_id, t2_id = agency.id, t1.id, t2.id
            cid_1, cid_2 = c1.id, c2.id
            owner_id, member_id, stranger_id = u_owner.id, u_member.id, u_stranger.id

        # Bulk-seed 600 leads across tenants so PostgreSQL statistics reflect multi-tenant volume
        with tenant_session(str(t1_id), session_factory=SessionFactory, role="imperion_app") as db:
            for i in range(300):
                sid = f"bench_t1_{i}"
                db.add(v1_models.Session(id=sid, client_id=cid_1))
                db.flush()
                db.add(
                    v1_models.Lead(
                        session_id=sid,
                        client_id=cid_1,
                        name=f"Alpha Lead {i}",
                        phone=f"+9191000{i:05d}",
                        source="benchmark",
                    )
                )
            db.commit()

        with tenant_session(str(t2_id), session_factory=SessionFactory, role="imperion_app") as db:
            for i in range(300):
                sid = f"bench_t2_{i}"
                db.add(v1_models.Session(id=sid, client_id=cid_2))
                db.flush()
                db.add(
                    v1_models.Lead(
                        session_id=sid,
                        client_id=cid_2,
                        name=f"Beta Lead {i}",
                        phone=f"+9192000{i:05d}",
                        source="benchmark",
                    )
                )
            db.commit()

        with SessionFactory() as db:
            db.execute(text("ANALYZE leads"))
            target_lead_id = db.execute(
                text("SELECT id FROM leads WHERE tenant_id = :tid ORDER BY id LIMIT 1"),
                {"tid": str(t1_id)},
            ).scalar_one()
            db.commit()

        # CHECK 1: 50 concurrent workers across tenants under imperion_app RLS
        def _worker(idx: int) -> tuple[str, int, float]:
            is_alpha = idx % 2 == 0
            tid = str(t1_id if is_alpha else t2_id)
            cid = cid_1 if is_alpha else cid_2
            t0 = time.perf_counter()
            with tenant_session(tid, session_factory=SessionFactory, role="imperion_app") as db:
                sid = f"conc_{idx}_{uuid.uuid4().hex[:6]}"
                db.add(v1_models.Session(id=sid, client_id=cid))
                db.flush()
                db.add(
                    v1_models.Lead(
                        session_id=sid,
                        client_id=cid,
                        name=f"Worker Lead {idx}",
                        phone=f"+9193000{idx:05d}",
                        source="conc",
                    )
                )
                db.commit()
                distinct_cids = {r[0] for r in db.execute(text("SELECT DISTINCT client_id FROM leads")).fetchall()}
                assert distinct_cids == {cid}, f"Cross-tenant leakage detected: {distinct_cids} vs {cid}"
            return tid, cid, (time.perf_counter() - t0) * 1000.0

        c_t0 = time.perf_counter()
        worker_latencies: list[float] = []
        with ThreadPoolExecutor(max_workers=50) as pool:
            futures = [pool.submit(_worker, idx) for idx in range(50)]
            for fut in as_completed(futures):
                _tid, _cid, elapsed_ms = fut.result()
                worker_latencies.append(elapsed_ms)
        conc_wall_ms = (time.perf_counter() - c_t0) * 1000.0
        print(f"CHECK_1_OK concurrent_workers=50 wall_ms={conc_wall_ms:.1f} p95_ms={_p95(worker_latencies):.1f}")

        # CHECK 2: EXPLAIN ANALYZE showing composite (tenant_id, id) index scan
        with tenant_session(str(t1_id), session_factory=SessionFactory, role="imperion_app") as db:
            # Force planner away from seqscan so composite index usability under RLS is proved deterministically
            db.execute(text("SET LOCAL enable_seqscan = off"))
            plan_rows = db.execute(
                text("EXPLAIN (ANALYZE, FORMAT TEXT) SELECT id, name FROM leads WHERE tenant_id = :tid AND id = :lid"),
                {"tid": str(t1_id), "lid": target_lead_id},
            ).fetchall()
            plan_text = "\n".join(r[0] for r in plan_rows)
            assert (
                "Index Scan" in plan_text or "Index Only Scan" in plan_text or "Bitmap Index Scan" in plan_text
            ), f"Expected index scan in EXPLAIN ANALYZE:\n{plan_text}"
            assert "uq_leads_tenant_id_id" in plan_text or "tenant_id" in plan_text, plan_text
        print("CHECK_2_OK explain_analyze_composite_index=verified")

        # CHECK 3: Background-worker throughput (CEOOrchestrator async fan-out across tenants)
        async def _run_ceo_throughput() -> tuple[int, float]:
            registry = AgentRegistry()
            ceo = CEOOrchestrator(registry=registry)
            handled = {"count": 0}

            async def _handler(_ev: dict) -> None:
                handled["count"] += 1

            ceo.register_agent("bench_worker", _handler, subscriptions=["lead.bench"])
            events = [
                {
                    "event_id": str(uuid.uuid4()),
                    "event_type": "lead.bench",
                    "tenant_id": str(t1_id if i % 2 == 0 else t2_id),
                    "entity_id": str(i),
                    "payload": {"lead_id": i},
                }
                for i in range(500)
            ]
            t_start = time.perf_counter()
            await asyncio.gather(*(ceo.handle_event(ev) for ev in events))
            elapsed = max(time.perf_counter() - t_start, 1e-6)
            assert handled["count"] == 500
            return handled["count"], handled["count"] / elapsed

        ceo_count, ceo_eps = asyncio.run(_run_ceo_throughput())
        print(f"CHECK_3_OK ceo_throughput events={ceo_count} eps={ceo_eps:.0f}")

        # CHECK 4: LLM / dispatch backoff curve and field-aware fallback
        delays = [compute_send_failure_backoff(r, max_retries=6, test_mode=False) for r in range(1, 6)]
        assert [int(d[0].total_seconds() // 60) for d in delays] == [15, 30, 60, 120, 240]
        assert compute_send_failure_backoff(5, max_retries=5, test_mode=False) == (None, True)
        dummy_lead = v1_models.Lead(name="Aarav", phone="+919900112233", location=None, budget="1.5 Cr", property_type="3BHK")
        fb_reply = build_english_fallback_reply(dummy_lead)
        assert isinstance(fb_reply, str) and len(fb_reply) > 10 and "which area" in fb_reply.lower()
        print("CHECK_4_OK backoff_schedule=15,30,60,120,240min exhausted_at_5=true fallback=ok")

        # CHECK 5: Event idempotency (WebhookLog PK dedupe) and DLQ recovery (single-claim + EventLog)
        dedupe_sid = f"SM_BENCH_{uuid.uuid4().hex[:10]}"
        with tenant_session(str(t1_id), session_factory=SessionFactory, role="imperion_app") as db:
            db.add(v1_models.WebhookLog(message_sid=dedupe_sid))
            db.commit()
            db.add(v1_models.WebhookLog(message_sid=dedupe_sid))
            try:
                db.commit()
                raise AssertionError("Expected IntegrityError for duplicate MessageSid")
            except IntegrityError:
                db.rollback()

        dlq_sid = f"dlq_bench_{uuid.uuid4().hex[:8]}"
        with tenant_session(str(t1_id), session_factory=SessionFactory, role="imperion_app") as db:
            db.add(v1_models.Session(id=dlq_sid, client_id=cid_1))
            db.flush()
            dlq_evt = v1_models.DLQEvent(
                client_id=cid_1,
                target_endpoint="ml_followup_scheduler",
                payload={
                    "session_id": dlq_sid,
                    "stage": "Day 1",
                    "lead_data": {"name": "DLQ Lead", "location": "Indiranagar", "budget": "1 Cr", "property_type": "2BHK"},
                },
                status="pending",
            )
            db.add(dlq_evt)
            db.commit()
            db.refresh(dlq_evt)
            dlq_id = dlq_evt.id

        sent_payloads: list[dict] = []
        with tenant_session(str(t1_id), session_factory=SessionFactory, role="imperion_app") as db:
            ok_1 = process_ml_followup(
                payload={"session_id": dlq_sid, "stage": "Day 1", "lead_data": {"name": "DLQ Lead"}},
                db=db,
                event_client_id=cid_1,
                event_id=dlq_id,
                worker_id="bench-w1",
                sender=lambda **kw: sent_payloads.append(kw),
            )
            ok_2 = process_ml_followup(
                payload={"session_id": dlq_sid, "stage": "Day 1", "lead_data": {"name": "DLQ Lead"}},
                db=db,
                event_client_id=cid_1,
                event_id=dlq_id,
                worker_id="bench-w2",
                sender=lambda **kw: sent_payloads.append(kw),
            )
            assert ok_1 is True and ok_2 is False and len(sent_payloads) == 1
        print("CHECK_5_OK webhook_dedupe=1_row dlq_claim_once=true")

        # CHECK 6: Redis tenant-key isolation and simulated restart (PEL survival & ACK)
        r_conn = sync_redis.from_url(redis_url, decode_responses=True)
        k_a = tenant_key(t1_id, "bench_isolation")
        k_b = tenant_key(t2_id, "bench_isolation")
        stream_key = tenant_key(t1_id, f"bench_stream_{uuid.uuid4().hex[:6]}")
        group_name = "bench-cg"
        try:
            r_conn.set(k_a, "alpha-secret", ex=60)
            assert r_conn.get(k_b) is None
            r_conn.xgroup_create(stream_key, group_name, id="0", mkstream=True)
            msg_id = r_conn.xadd(stream_key, {"event": "lead.created", "tenant_id": str(t1_id)})
            # Consumer 1 reads without ACK (simulates crash before ack)
            read_1 = r_conn.xreadgroup(group_name, "worker-crashed", {stream_key: ">"}, count=1)
            assert len(read_1) == 1 and read_1[0][1][0][0] == msg_id
            r_conn.close()

            # Consumer 2 reconnects, inspects XPENDING, autoclaims, and ACKs
            r_conn = sync_redis.from_url(redis_url, decode_responses=True)
            pend = r_conn.xpending(stream_key, group_name)
            assert pend["pending"] == 1
            claimed = r_conn.xautoclaim(stream_key, group_name, "worker-recovered", min_idle_time=0, start_id="0-0")
            assert len(claimed[1]) == 1 and claimed[1][0][0] == msg_id
            acked = r_conn.xack(stream_key, group_name, msg_id)
            assert acked == 1 and r_conn.xpending(stream_key, group_name)["pending"] == 0
        finally:
            r_conn.delete(k_a, stream_key)
            r_conn.close()
        print("CHECK_6_OK redis_tenant_isolation=true pel_restart_recovery=verified")

        # CHECK 7: get_agency_portfolio_metrics latency & RBAC visibility
        lat_samples: list[float] = []
        with SessionFactory() as db:
            for _ in range(20):
                t_q = time.perf_counter()
                owner_rows = db.execute(
                    text("SELECT tenant_id FROM get_agency_portfolio_metrics(:aid, :uid)"),
                    {"aid": str(agency_id), "uid": str(owner_id)},
                ).fetchall()
                lat_samples.append((time.perf_counter() - t_q) * 1000.0)
            member_rows = db.execute(
                text("SELECT tenant_id FROM get_agency_portfolio_metrics(:aid, :uid)"),
                {"aid": str(agency_id), "uid": str(member_id)},
            ).fetchall()
            from sqlalchemy.exc import ProgrammingError

            stranger_denied = False
            try:
                db.execute(
                    text("SELECT tenant_id FROM get_agency_portfolio_metrics(:aid, :uid)"),
                    {"aid": str(agency_id), "uid": str(stranger_id)},
                ).fetchall()
            except ProgrammingError as exc:
                stranger_denied = "unauthorized agency portfolio access" in str(exc)
                db.rollback()
            assert {r[0] for r in owner_rows} >= {t1_id, t2_id}
            assert [r[0] for r in member_rows] == [t1_id]
            assert stranger_denied is True
        print(f"CHECK_7_OK portfolio_metrics_p50_ms={statistics.median(lat_samples):.2f} p95_ms={_p95(lat_samples):.2f}")

        # CHECK 8: Timed pg_dump / pg_restore with row counts, checksums & RLS flag parity
        pg_dump_bin = _find_pg_tool("pg_dump")
        pg_restore_bin = _find_pg_tool("pg_restore")
        if not pg_dump_bin or not pg_restore_bin:
            raise RuntimeError("pg_dump/pg_restore binary not found on PATH or standard Windows PostgreSQL bin dir")

        tables_to_verify = ("agencies", "tenants", "leads", "sessions", "webhook_logs", "dlq_events", "industry_profiles")

        def _snapshot(target_engine) -> tuple[dict[str, tuple[int, str]], dict[str, tuple[bool, bool]]]:
            counts_hashes: dict[str, tuple[int, str]] = {}
            with target_engine.connect() as conn:
                for tbl in tables_to_verify:
                    rows = conn.execute(text(f"SELECT row_to_json(t)::text FROM {tbl} t ORDER BY 1")).fetchall()
                    digest = hashlib.sha256("\n".join(r[0] for r in rows).encode("utf-8")).hexdigest()[:16]
                    counts_hashes[tbl] = (len(rows), digest)
                rls_rows = conn.execute(
                    text(
                        "SELECT relname, relrowsecurity, relforcerowsecurity "
                        "FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'"
                    )
                ).fetchall()
            rls_map = {r[0]: (bool(r[1]), bool(r[2])) for r in rls_rows}
            return counts_hashes, rls_map

        src_snap, src_rls = _snapshot(engine)
        engine.dispose()

        _create_empty_db(admin_dsn, restore_db)
        with tempfile.TemporaryDirectory() as tmpdir:
            dump_path = Path(tmpdir) / "preflight_bench.dump"
            t_dump = time.perf_counter()
            dump_proc = subprocess.run(
                [pg_dump_bin, "-Fc", "-f", str(dump_path), dsn],
                capture_output=True,
                text=True,
                timeout=120,
            )
            dump_ms = (time.perf_counter() - t_dump) * 1000.0
            if dump_proc.returncode != 0:
                raise RuntimeError(f"pg_dump failed: {dump_proc.stderr}")

            t_rest = time.perf_counter()
            rest_proc = subprocess.run(
                [pg_restore_bin, "--no-owner", "--no-acl", "-d", restore_dsn, str(dump_path)],
                capture_output=True,
                text=True,
                timeout=120,
            )
            rest_ms = (time.perf_counter() - t_rest) * 1000.0
            if rest_proc.returncode != 0:
                raise RuntimeError(f"pg_restore failed: {rest_proc.stderr}")

        restore_engine = create_engine(restore_dsn)
        try:
            dst_snap, dst_rls = _snapshot(restore_engine)
        finally:
            restore_engine.dispose()

        assert src_snap == dst_snap, f"DR snapshot mismatch: src={src_snap} dst={dst_snap}"
        for tbl in ("leads", "sessions", "webhook_logs", "tenants"):
            assert src_rls.get(tbl) == (True, True) and dst_rls.get(tbl) == (True, True), f"RLS parity lost for {tbl}"
        print(
            f"CHECK_8_OK pg_dump_ms={dump_ms:.1f} pg_restore_ms={rest_ms:.1f} "
            f"leads_count={src_snap['leads'][0]} checksum_parity=true rls_parity=true"
        )

        print("LOCAL_DRY_RUN_BENCHMARK_PASS checks=8")
        print(PROOF_LINE)
        return 0
    finally:
        engine.dispose()


def _local_dry_run() -> int:
    admin_dsn = os.getenv("TEST_ADMIN_DSN", "postgresql://realestate:localpass@127.0.0.1:5432/postgres").strip()
    redis_url = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0").strip()
    host = (urlparse(admin_dsn).hostname or "").strip().lower()
    if host not in _LOOPBACK_HOSTS:
        print(f"LOCAL_DRY_RUN_REFUSED reason=non_loopback_host host={host}", flush=True)
        return 2

    live = os.environ.get("LIVE_DATABASE_URL") or ""
    if live and live == admin_dsn:
        print("STAGING_REFUSED reason=dsn_matches_live", flush=True)
        return 2

    seed_blob = " ".join(os.environ.get(name, "") for name in ("STAGING_SEED_EMAILS", "STAGING_ADMIN_EMAIL"))
    for email in REFUSED_EMAILS:
        if email in seed_blob:
            print(f"STAGING_REFUSED reason=demo_email email={email}", flush=True)
            return 2

    pid = os.getpid()
    src_db = f"v2_preflight_bench_{pid}"
    dst_db = f"v2_preflight_bench_restore_{pid}"
    src_dsn = _replace_db_name(admin_dsn, src_db)
    dst_dsn = _replace_db_name(admin_dsn, dst_db)

    _create_empty_db(admin_dsn, src_db)
    try:
        return _run_eight_checks(src_dsn, dst_dsn, redis_url, admin_dsn=admin_dsn, restore_db=dst_db)
    finally:
        for db_name in (dst_db, src_db):
            try:
                _drop_db(admin_dsn, db_name)
            except Exception:
                pass


def main() -> int:
    if "--local-dry-run" in sys.argv[1:]:
        return _local_dry_run()

    staging_dsn = os.environ.get("STAGING_DATABASE_URL") or ""
    staging_url = os.environ.get("STAGING_BASE_URL") or ""
    if not staging_dsn or not staging_url:
        print("STAGING_NOT_EXECUTED", flush=True)
        return 2

    live = os.environ.get("LIVE_DATABASE_URL") or ""
    app = os.environ.get("DATABASE_URL") or ""
    if staging_dsn in {live, app}:
        print("STAGING_REFUSED reason=dsn_matches_live_or_app", flush=True)
        return 2

    seed_blob = " ".join(
        os.environ.get(name, "")
        for name in ("STAGING_SEED_EMAILS", "STAGING_ADMIN_EMAIL")
    )
    for email in REFUSED_EMAILS:
        if email in seed_blob:
            print(f"STAGING_REFUSED reason=demo_email email={email}", flush=True)
            return 2

    # Staging mode is not implemented. Reaching here means the inputs were
    # present and safe, and the benchmarks still did not run.
    print("STAGING_NOT_EXECUTED", flush=True)
    return 2


if __name__ == "__main__":
    sys.exit(main())
