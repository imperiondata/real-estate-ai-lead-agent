# Track A — Client PII, runtime leaks, ER schema

Audit plus a dummy swap for stored literals only. No migration edit, no deploy.

| | |
|---|---|
| Branch | `docs/track-a-security-audit` |
| Base | `fec189a701c1d962454d0b858796f6bd53105949` (`production/feat/v2-multi-industry-staging`) |
| Locked SHA not touched | `836079ac5e22bea8962a5bb51f353931132854ab` (`remediation/p0-security-fixes`) |
| `V2_DUAL_WRITE` | left `False` (`config.py:67`). Not edited. |
| Migrations | `0001`–`0004` read only. `0005` not started. |
| Date | 29 December 2026 |

Snippets below are redacted. No raw keys, tokens, DSNs, or full phone/email values.

Companion doc, schema only: `plans/AGENCY_TENANT_ER_SCHEMA.md`. Both land on `docs/track-a-security-audit`.

## Summary

Original counts are kept. Remediated means the working tree now has a dummy. Git history is unchanged.

| Rank | Found | Still open | Remediated in tree |
|---|---|---|---|
| Critical | 0 | 0 | 0 |
| High | 5 | 3 (H3, H4, H5) | 2 (H1, H2) |
| Medium | 8 | 6 (M1–M5, M7) | 2 (M6, M8) |
| Low | 6 | 6 | 0 |

Named checks:

| Check | Result |
|---|---|
| `redact_text` / `redact_payload` on webhook and error logs | **Fail.** Filter redacts `record.msg` only. `%s` args bypass it. |
| `progress()` and portal/agency responses | **Pass** for secrets, stack traces, SQL, and env values. One authz gap on export download (Medium). |
| Redis Streams IDs only | **Fail** on side `xadd` paths. `EventBusClient.publish` itself is clean. |
| Portal CSV formula injection + live ownership | **Gap.** Stub body, no formula sanitizer. Live membership is re-read; enqueue-time role is not. v1 lead export is a separate High. |
| Ignore / image context | **Gap.** `.env` ignored, `.env.*` and `exports/` are not. No `Dockerfile` / `.dockerignore`. |

## Critical

None in the named trees. No committed prod DSN, live token, or unauthenticated response that returns `tenant_secrets` ciphertext.

An untracked `my-project-*.json` sits in the working tree. `.gitignore` matches `my-project-*.json`. It is not in the index. Contents were not opened.

## High

### H1 — Non-synthetic mobile committed in seed

- **Type:** client/operator phone in seed fixture
- **Where:** `seed.py:39`, `seed.py:57`, `seed.py:91`, `seed.py:109`
- **Snippet:** `phone="***-***-1103"` (original; not repeated in full)
- **Status:** Remediated in tree. All four rows now use `+919999900001`.
- **Note:** Same value on the default manager and a named agent, both clients. Not a `99999` / `00000` synthetic at audit time. Emails on those rows are `@revenueos.com` (fixture domain). The mobile was the leak.

### H2 — Same class of mobile in `plans/` (and adjacent docs)

- **Type:** operator phone copied into committed notes
- **Where:** `plans/BUG_FIXES_CHANGELOG.md:525`
- **Snippet:** `` `{client_id}_{raw_phone}` (e.g. `1_+91****2356`) `` (original; not repeated in full)
- **Status:** Remediated in tree. Examples now use `+919999900002`.
- **Adjacent (same value, also swapped):** `docs/EMAIL_ESCALATION_TESTING.md:145`, `docs/BACKEND_RELIABILITY_CHECKLIST.md:22`, and the 10-digit comment at `follow_up.py:590` (now `9999900002`).

### H3 — Log redaction misses `%s` arguments

- **Type:** runtime PII bypass
- **Where:** `main.py:184-194` (`SecurePIILogFilter` assigns `redact_text` to `record.msg` only). Filter is attached to root handlers that exist at import (`main.py:197-199`).
- **Call sites that pass the phone or body as an arg, so the filter never sees it:**
  - `app/execution_engine/whatsapp_executor.py:71` — destination number and first 80 chars of body
  - `app/execution_engine/whatsapp_executor.py:89` — destination number plus exception text
  - `main.py:1155-1157` and `main.py:1183-1186` — `scoped_session_id` is `{client_id}_{raw_from}`
- **Snippet:** `logger.info("... %s: %s", to_number, (body or "")[:80])`
- f-string logs (`main.py:868`) do land in `record.msg` and are scrubbed. That does not cover the `%s` sites.

### H4 — v1 lead CSV has no formula neutralization

- **Type:** formula injection on a live export
- **Where:** `main.py:1967-1990` (`GET /api/v1/leads/export`)
- **Snippet:** `writer.writerow([lead.session_id, lead.name or "N/A", lead.phone or "N/A", ...])`
- Cells are caller-influenced (name, phone, location, intent, budget). No prefix guard for `=`, `+`, `-`, `@`, tab, or CR. JWT limits the query to `current_client.id`. That is tenant scope, not cell sanitization.

### H5 — Lifecycle publish skips claim-check and echoes the exception

- **Type:** bus PII bypass + error-text leak
- **Where:** `app/api/lifecycle.py:64-76`, `app/api/lifecycle.py:111-118`
- **Snippet:** `"payload": payload` then `detail=f"Failed to publish event: {e}"`
- Admin-gated. `body.payload` is merged and `xadd`ed as-is. It does not go through `claim_check_payload`. The 500 detail can include the Redis exception text.

## Medium

### M1 — Hardcoded local seed credentials

- **Type:** hardcoded password and API key
- **Where:** `seed.py:23-24`, `seed.py:75-76`, `seed.py:127-133`
- **Snippet:** `api_key="secret-client-key-***"` and `Password: pass***`
- Documented local fixtures, not a prod key. Still credentials in git. Values not repeated here.

### M2 — Insecure admin-key sentinel in source

- **Type:** hardcoded default compared at boot
- **Where:** `main.py:171`
- **Snippet:** `admin_key == "<redacted-default>"`
- Startup rejects that value. The literal is still in the tree.

### M3 — Portal CSV: no formula sanitizer; role not re-checked

- **Type:** export gap
- **Where:** `app/api/portal_v2.py:136-153`
- **Snippet:** `body = f"{EXPORT_MARKER},{job.id}\n"`
- Bytes are a marker plus job UUID, not lead cells, so this is not a live injection. There is no sanitizer for when real cells land.
- Live `TenantMembership` is re-read before bytes. `actor_role` is the enqueue-time value and is not compared to the live membership role (`portal_v2.py:151`). A revoked role with an active membership row can still download.

### M4 — Side-path `xadd` skips claim-check

- **Type:** bus helper bypass
- **Where:**
  - `publish_stub_event.py:29-31` — CLI JSON is written raw. Docstring example includes a name field.
  - `app/workflows/competitor_monitor.py:70-78` then `xadd` at line 38. Payload is `lead_id` plus keyword `matches` / `monitored`, not message text. Not the `{lead_id, tenant_id}` claim.
- `EventBusClient.publish` (`app/clients/event_bus_client.py:212-213`) does claim-check to `{lead_id, tenant_id}` only. That path is clean.

### M5 — Raw webhook body stored; log and public view are redacted

- **Type:** at-rest payload
- **Where:** `app/tenancy/webhooks.py:55-72`, `webhook_public_view` at `webhooks.py:80-94`
- **Snippet:** `payload=body` on insert; log line uses `redact_payload(_strip_secrets(body))`
- Public view returns `id`, `tenant_id`, `provider`, scrubbed `external_id`. It does not return `payload`. V1 `WebhookLog` (`models.py:162-169`) stores `message_sid` and `processed_at` only.
- No route in `app/` returns `event.payload`. The column itself is unredacted.

### M6 — Imperion contact committed in the frontend

- **Type:** company email and mobile in source
- **Where:** `frontend/src/app/(public)/contact/page.tsx:76` and `:86`; `frontend/src/app/(public)/privacy/page.tsx:41`; `frontend/src/app/(dashboard)/settings/page.tsx:175`
- **Snippet:** `i***@gmail.com` and `+91 ****5482` (original; not repeated in full)
- **Status:** Remediated in tree. Now `contact@example.test` and `+91 9999900003` (display form of `+919999900003`).
- Contact and privacy pages are a public surface. The same inbox was also the read-only settings value. Not a secret. It was real Imperion contact data in git.

### M7 — PII in `localStorage`

- **Type:** browser storage of email and profile fields
- **Where:** `frontend/src/app/(dashboard)/Sidebar.tsx:24`; `frontend/src/app/(dashboard)/dashboard/OnboardingWalkthrough.tsx:12-23`; `frontend/src/app/(dashboard)/settings/page.tsx:109-110`
- **Snippet:** `localStorage.getItem('revenue_os_user_email')` and `settings_displayName` / `settings_company`
- JWT is not in `localStorage`. `frontend/src/lib/auth.ts:39-44` sets an HttpOnly `jwt` cookie.

### M8 — Ignore rules and a committed encryption-key default

- **Type:** ignore gap + local secret default
- **Where:** `.gitignore:4-5` (`.env`, `frontend/.env` only). No `.env.*`, no `exports/`. `*.db` / `*.sqlite` / `*.sqlite3` are ignored (`.gitignore:26-28`).
- **Where:** `docker-compose.yml:83`
- **Snippet:** `N8N_ENCRYPTION_KEY: ${N8N_ENCRYPTION_KEY:-<redacted-local-default>}` (original fallback; not repeated)
- **Status:** Fallback remediated in tree. `docker-compose.yml:83` and the comment at `.env.example:117` now use `local-dev-placeholder`. A host `N8N_ENCRYPTION_KEY` still wins. Existing local n8n volumes encrypted with the old fallback will not decrypt until the env var is set to the previous value or the volume is recreated.
- Ignore gap is still open: `.env.*` and `exports/` are not ignored. No `Dockerfile` and no `.dockerignore` at repo root, so there is no image build context copying `.env`. That absence is not itself a leak.

## Low

| ID | Type | Where | Note |
|---|---|---|---|
| L1 | Catalog prices, no personal data | `data/faq.json` | Pune locality bands and public landmarks. No email, phone, or client name. |
| L2 | Synthetic support number | `agent.py:1155`, `config.py:99` | Fallback `+91 9876543210`. Not a live mobile. |
| L3 | Claim-check bypass, no PII | `app/workflows/weekly_marketing_cron.py:35` and `:57` | Direct `xadd`. Payload is `{"source": "scheduler"}`. |
| L4 | Exception text to client | `app/api/calendar.py:135` | `detail=str(exc)` on `ProfileGuardError`. Not a stack trace. Not a secret. |
| L5 | `document.cookie` jwt read | `frontend/src/app/(dashboard)/settings/team/page.tsx:47` | HttpOnly cookie is not visible to JS. Read fails closed. |
| L6 | `console.error` of Error objects | `frontend/src/app/(dashboard)/error.tsx:14` and other `console.error` sites | No lead-field `console.log`. No `dangerouslySetInnerHTML` under `frontend/src`. |

## Clean

| Control | Proof |
|---|---|
| `progress()` does not return ciphertext, kinds, or step blobs | `app/tenancy/onboarding.py:218-235` returns `workflow_id`, `tenant_id`, `state`, `credentials_configured` bool. Integrations result is `{kind, configured}` (`onboarding.py:357`). Password is not copied into the step result (`onboarding.py:322-323`). |
| Agency routes do not return secrets or traces | `app/api/agency_v2.py:30` and `:48` return `tenant_id` plus a stub string. |
| Portal lead read is ownership-checked | `app/api/portal_v2.py:61-73`. Response is `id` and `name` for the authorized tenant only. |
| `EventBusClient.publish` stores IDs only | `app/clients/event_bus_client.py:177-194` and `:212`. Log line is event id, type, tenant, entity (`event_bus_client.py:219-225`). |
| `NEXT_PUBLIC_*` is not a secret | Only `NEXT_PUBLIC_API_URL` under `frontend/src`. |
| `add_client.py` default phone | `add_client.py:80` uses `+910000000000`. |
| Tests / evidence phones in the named trees | `99999…`, `900000000x`, `+910000000000`. Synthetic. `plans/evidence/` had no real-looking `+91` mobile. |

## Remediation (working tree only)

Stored literals only. Old values are not reprinted. Git history still has them.

| ID | Where | Dummy now in tree | Status |
|---|---|---|---|
| H1 | `seed.py:39`, `:57`, `:91`, `:109` | `+919999900001` | Replaced |
| H2 | `plans/BUG_FIXES_CHANGELOG.md:525` (both examples) | `+919999900002` | Replaced |
| H2 | `docs/EMAIL_ESCALATION_TESTING.md:145` | `+919999900002` | Replaced |
| H2 | `docs/BACKEND_RELIABILITY_CHECKLIST.md:22` | `1_+919999900002` | Replaced |
| H2 | `follow_up.py:590` comment, 10-digit form | `9999900002` | Replaced |
| M6 | `frontend/src/app/(public)/contact/page.tsx:76`, `privacy/page.tsx:41`, `settings/page.tsx:175` | `contact@example.test` *(audit branch only)* | Left unchanged on `feat/v2-multi-industry-staging` (see note below) |
| M6 | `frontend/src/app/(public)/contact/page.tsx:86` | `+91 9999900003` *(audit branch only)* | Left unchanged on `feat/v2-multi-industry-staging` (see note below) |
| M8 | `docker-compose.yml:83` fallback, and the matching comment in `.env.example:117` | `local-dev-placeholder` | Replaced |

> **Selective Integration Note (`feat/v2-multi-industry-staging`):** The 3 frontend public contact files (`frontend/src/app/(public)/contact/page.tsx`, `frontend/src/app/(public)/privacy/page.tsx`, and `frontend/src/app/(dashboard)/settings/page.tsx`) were intentionally left unchanged so public contact pages do not ship placeholder contact details.

## Left unchanged (on purpose)

These stay open. Dummy text does not fix them, or swapping them would break a guard or the local test contract.

| ID | Why it was not swapped |
|---|---|
| M1 | Local seed password and `secret-client-key-***` pair are the test contract. `tests/`, `scripts/ci_bootstrap_db.py`, `AGENTS.md`, and `README.md` depend on them. Not a prod secret. Not swapped. |
| M2 | `main.py:171` compares `ADMIN_API_KEY` to the insecure default and refuses to boot. Replacing that sentinel would stop rejecting it. |
| H3 | Log filter redacts `record.msg` only. `%s` args still bypass it. Needs a filter change, not a dummy string. |
| H4 | `GET /api/v1/leads/export` writes lead cells with no formula guard. |
| H5 | Lifecycle `xadd` stores the caller payload and returns exception text. |
| M3 | Portal CSV is still a stub with no formula sanitizer. Enqueue-time `actor_role` is still not compared to the live membership role. |
| M4 | `publish_stub_event.py` and `competitor_monitor.py` still `xadd` without `claim_check_payload`. |
| M5 | `tenant_webhook_events.payload` still stores the raw body. Log line and public view stay redacted. |
| M7 | `localStorage` still holds the signed-in email and settings name/company. No hardcoded secret to swap. |
| L1–L6 | Code-path or catalog notes. No stored client/operator literal to replace. |

## Out of scope

Track B owns git-history scanners, CI log secrets, `pip-audit`, `bandit`, and `npm audit`. This pass did not run them and did not edit their branch.

Literal swaps are in this branch. Code-path findings were not patched. The freeze still holds: locked branch untouched, migrations `0001`–`0004` not edited, no `0005`, `V2_DUAL_WRITE` still `False`, nothing deployed.
