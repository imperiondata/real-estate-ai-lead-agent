# Real Application Dual-Write Integration Proof

**Scope:** Isolated integration execution against a disposable synthetic PostgreSQL database (`v2_app_dual_write_test` on `127.0.0.1:5432`). No live database, Render environment, or staging deployment was modified.
**Evidence Tier:** Local tests + Synthetic database fixtures (CI-verified in `tests/test_v2_app_dual_write_integration.py`; **Not executed on staging**).
**Global Default Runtime State:** `config.settings.V2_DUAL_WRITE = False` (`config.py:67`).

---

## 1. Real Application Wiring & Feature Guard

- **Configuration Flag (`config.py:67`):** `Settings.V2_DUAL_WRITE: bool = False` defaults strictly to `False`.
- **Application Dual-Write Adapter (`app/migration/app_dual_write.py`):**
  - `is_dual_write_enabled()` evaluates `settings.V2_DUAL_WRITE`. When `False`, every call returns `{"status": "skipped", "reason": "dual_write_off"}` without opening or writing to `v2.*`.
  - When `True`, writes execute **V1 commit first**, then **V2 shadow upsert** (`v2.sessions`, `v2.leads`, `v2.messages`, `v2.webhook_logs`) inside `dual_write_lead_aggregate`, `dual_write_messages`, and `dual_write_webhook_log`.
  - Any shadow write exception (or explicit fault injection via `V2_DUAL_WRITE_FAIL_TABLES=leads`) is durably recorded in `dual_write_failures` (`status='open'`), recoverable by a fresh OS process via `python -m app.migration.app_dual_write --recover` (`recover_pending_failures`), with idempotent `ON CONFLICT DO NOTHING` / `ON CONFLICT (v1_...) DO UPDATE` semantics and full parity verification via `reconcile_application_state`.
- **Wired Application Call Sites:**
  - `main.py`: `process_unified_lead` (`:967-969`, `:982`), `acknowledge_notification` (`:1101-1105`), `whatsapp_webhook` (`:1155-1157`), `incoming_sms_webhook` (`:1273-1275`), `update_lead_stage` (`:1724-1728`).
  - `agent.py`: `finalize_turn` (`:223-225`), `_save_and_dual_write_message` (`:228-235`), `process_chat` lead update & message inserts (`:654-656`, `:733-741`, `:763`, `:841`, `:861`, `:952`, `:1281`, `:1295`, `:1653`).
  - `app/agents/whatsapp_agent.py`: `_post_turn_side_effects` (`:352-356`) and tool-call assistant `Message` persistence (`:455-457`).

---

## 2. Verified Scenarios (`tests/test_v2_app_dual_write_integration.py`)

Raw execution output is recorded verbatim in [`plans/evidence/APP_DUAL_WRITE_INTEGRATION.log`](APP_DUAL_WRITE_INTEGRATION.log):

1. **Scenario (a) — `V2_DUAL_WRITE=false` Default Guard (`test_default_dual_write_flag_is_false_and_writes_v1_only`):**
   - Verified `settings.V2_DUAL_WRITE is False`.
   - Executed `process_unified_lead`, `update_lead_stage`, and `dual_write_webhook_log`: `v1_leads=1` committed while `v2.sessions=0`, `v2.leads=0`, `v2.messages=0`, `v2.webhook_logs=0`.
2. **Scenario (b) — `V2_DUAL_WRITE=true` Lead Create & Update (`test_dual_write_enabled_lead_create_and_update`):**
   - Exercised `process_unified_lead` (create + budget update `85L -> 95L`) and `update_lead_stage` (`-> Contacted`).
   - Verified `v2.leads` reflected updated `budget=95L`, `funnel_stage=Contacted`, and `reconcile_application_state` returned `ok=True`.
3. **Scenario (c) — `V2_DUAL_WRITE=true` Messages & Webhook Ingestion (`test_dual_write_enabled_messages_and_webhook_ingestion`):**
   - Sent a Twilio-signed `POST /api/v1/whatsapp` turn (`MessageSid=SM_APP_DW_WH_001`) through `TestClient(main.app)`.
   - Verified `v1_wh=1`, `v2_wh=1`, `v1_msgs=2`, `v2_msgs=2`, and `reconcile_ok=true`.
4. **Scenario (d) — Partial-Write Failure, OS Process Kill, Restart Recovery & Reconciliation (`test_partial_failure_os_kill_restart_recovery_idempotent_and_reconcile`):**
   - Spawned child OS process (`python -m app.migration.app_dual_write --write-and-wait`, `pid=22740`) with injected `v2.leads` shadow failure; terminated process via `proc.terminate()`.
   - Confirmed V1 committed (`leads=1`), `v2.sessions=1`, `v2.leads=0`, and open failure row persisted in `dual_write_failures`.
   - Ran separate OS process (`--recover`, `pid=25976 != 22740`), then re-ran `--recover` for idempotent replay (`duplicate=false`, zero extra rows), confirming `dual_write_failures.status='resolved'` and `reconcile_ok=true`.
