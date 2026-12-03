HISTORICAL EVIDENCE (Pre-Application Wiring Baseline — Superseded by APP_DUAL_WRITE_INTEGRATION.md)

# Dual-write worker call path

**Date:** 24 November 2026
**Owner:** Aritro
**Scope:** throwaway `v2_process_restart` on `127.0.0.1` only. Not Render. Not `realestate_db`. Not a live cutover. Not the post-cutover rollback.
**Tier:** synthetic database fixtures. Not staging.

`plans/evidence/NOV4_PROCESS_RESTART.log` is the 4 November run. This note does not replace it.

## Call path

```text
scripts/run_v2_process_restart_drill.py
  -> app.migration.process_restart_drill.run_process_restart_drill
    -> python -m app.migration.process_restart_worker --case <case>
    -> terminate that PID after READY
    -> python -m app.migration.process_restart_worker --readback
    -> python -m app.migration.process_restart_worker --recover
```

The worker calls `apply_dual_write` from `app.migration.dry_run`. `DryRunStore` dies with the process. The durability proof is the committed `dual_write_failures` row and the committed lead row, read back by a second operating-system process with a different PID. Recovery upserts the missing side once. The upsert is `ON CONFLICT DO NOTHING`, so a replay does not insert a second row.

## Flag

Global `V2_DUAL_WRITE` stays false. The drill prints the observed `os.environ.get("V2_DUAL_WRITE", "false")` as `live_dual_write_flag=`. It is not a hardcoded string.

The worker still sets `store.dual_write = True` on database `v2_process_restart` only. That is how the drill exercises the dual-write code path while the live flag is false. It does not open a second DSN and it does not point `DATABASE_URL` at Render.

## Actual Application Call Path vs. Isolated Drill Harness

Codebase inspection of `config.py`, `main.py`, `agent.py`, `app/agents/`, and `app/migration/app_dual_write.py` establishes the runtime boundary as of `14878b0`:

1. **Application configuration (`config.py`) and live write path (`main.py` / `app/`):** `Settings` in root `config.py:67` declares `V2_DUAL_WRITE: bool = False`. The default is false and is the production value. `main.py`, `agent.py`, and `app/agents/whatsapp_agent.py` call `dual_write_lead_aggregate`, `dual_write_messages`, and `dual_write_webhook_log` from `app/migration/app_dual_write.py`. While the flag is false those calls return `skipped` / `dual_write_off`, so live traffic writes V1 rows and no shadow row. `plans/evidence/APP_DUAL_WRITE_INTEGRATION.md` is the authoritative call-path document.
2. **Activation guard (`app/migration/dry_run.py` & `os.environ`):**
   - Inside the pure rule module `app/migration/dry_run.py`, `DryRunStore.__init__` initializes `self.dual_write = False` and `self.read_source = "v1"`. `apply_dual_write(store, aggregate, ...)` asserts V1 immutability (`store.assert_v1_unchanged()`) and returns `{"status": "skipped", "reason": "dual_write_off"}` immediately when `store.dual_write` is false.
   - At the process environment boundary, `_observed_dual_write_flag()` (`app/migration/process_restart_drill.py:43-46`, `app/migration/post_cutover_rollback_drill.py:140-143`) reads `os.environ.get("V2_DUAL_WRITE", "false")`. `post_cutover_rollback_drill.py:420-422` refuses to run unless `flag == "false"`.
3. **Durable failure tracking (`dual_write_failures`) & reconciliation (`reconcile_table` / `reconcile_all`):**
   - `DryRunStore.failures` is strictly in-memory and lost on process death. In Postgres drills, partial/failed writes are committed independently to `dual_write_failures` (`phase`, `status`, plus `tenant_key`, `v1_lead_id`, `written`, `missing`, `error`, `retry_count` in `isolated_drill.py`) so a restarted OS process (`--readback` -> `--recover`) can detect the open phase and replay only missing tables idempotently (`ON CONFLICT DO NOTHING` / `retry_missing`).
   - Transient failures retry up to `RETRY_CAP = 5` (backoff 1, 2, 4, 8, 16 minutes); `schema_invalid` errors (`classify_failure`) reject immediately without partial inserts or retries and block read cutover (`store.read_cut_blocked`).
   - `reconcile_table` and `reconcile_all` (`app/migration/dry_run.py:333-401`) compare per-tenant counts, missing/extra primary keys, SHA-256 `row_digest` over all mapped `TABLES` columns (redacting PII while hashing `SECRET_COLUMNS`), and `orphan_ids`, explicitly refusing `rejected_selected_field_checksum`.
4. **Contrast with the isolated drill harness:** The 24 November drill workers (`app/migration/process_restart_worker.py:134` and `app/migration/post_cutover_rollback_drill.py:448`) explicitly set `store.dual_write = True` in memory against throwaway loopback databases (`v2_process_restart`, `v2_post_cutover_rollback` on `127.0.0.1`) solely to exercise `apply_dual_write` and recovery SQL. Global `V2_DUAL_WRITE` stays `"false"` throughout. That body is a `DryRunStore` harness; it is not the application call path and does not prove staging.

## Injected case

`v2_success_v1_failure` is synthetic. `fail_tables_for_case` returns `["v1_leads"]` only for that case name. The worker then upserts `decision["written"]` through `production_upsert_order`, which commits `v1_leads` before `v2.leads` when both are present.

The injected case skips the V1 write. It does not commit V2 and then fail a later V1 commit. Under the production order, V1 is written first, so V2-success/V1-failure is unreachable unless that case name injects the skip.

`rollback()` is unchanged. This note is not a post-cutover rollback drill.

## Log

`plans/evidence/DUAL_WRITE_CALL_PATH.log`

- `live_dual_write_flag=false`
- `staging_claim=false`
- `render_used=false`
- `live_database_used=false`
- `order=injected production_order=v1_then_v2`
- `duplicate=false`
