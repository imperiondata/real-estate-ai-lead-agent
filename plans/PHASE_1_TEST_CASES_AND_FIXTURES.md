# Phase 1 Test Cases & Synthetic Fixtures

**Status:** Draft test specification + inert synthetic fixtures only. No Phase 1 implementation, migrations, or production-code changes are included.
**Author:** Aritro Bhattacharya
**Date:** 2026-12-29
**Related commit:** `fec189a` (`feat/v2-multi-industry-staging`)
**Companion documents:** `plans/PHASE_1_TEST_CASES_AND_FIXTURES.md` (this file), `tests/fixtures/phase_1/README.md`, `plans/PHASE_3_VOICE_VENDOR_COMPARISON.md`

> All fixture data is synthetic: fake phone range `+9199999XXXXX`, `@example.test` emails, `wamid.TEST-...` IDs. No real client, lead, PII, credentials, or production IDs are present.

---

## 1. Scope and conventions

| Item | Rule |
|---|---|
| Test levels | Contract/unit/API tests with fake clock and injectable dependencies; optional local Postgres/Redis integration tests. |
| Isolation | Every case uses tenant A and, where relevant, tenant B. No shared production state. |
| Secrets | Meta HMAC signatures are computed at test runtime using a clearly fake test-only secret. Never commit a real or realistic-looking secret. |
| Clock | Use a controllable clock (no `sleep(30 days)`); the 30-second Redis outage may be simulated via a fake clock/toggle. |
| Side-effect assertions | Assert HTTP status, DB rows/state, outbound-send count, idempotency key, audit log, and metric where applicable. |
| Redaction assertion | Failure logs/errors must not contain full phone numbers, message bodies, raw signatures, DB URLs, or tokens. |
| Fixtures | Files under `tests/fixtures/phase_1/`; see inventory in §11 and `manifest.json`. |
| Status | These are planned acceptance cases; they are expected to be implemented with the corresponding Phase 1 feature work. |

**Common test data**
- Tenant A and Tenant B principals/API keys generated in test setup (never real keys).
- Fake inbound number `+919999900001`; fake recipient `+919999900002`.
- Fake Meta app secret provided only by the test harness (e.g., `PHASE1_TEST_META_SECRET`) and clearly marked test-only.
- Raw webhook body bytes must be preserved for HMAC verification; tests must not re-serialize JSON before verifying.

---

## 2. HMAC authentication (Meta / webhook ingress)

**Contract:** verify `X-Hub-Signature-256` over raw request bytes before parsing, DB work, or side effects; reject missing/invalid/tampered requests with `401` and a generic body.

| Case ID | Input / precondition | Action | Expected result |
|---|---|---|---|
| **P1-HMAC-01** | `valid_text.json` + valid runtime signature | POST webhook | `200`/accepted; one inbound message processed; processing/audit uses tenant bound to credential/phone ID. |
| **P1-HMAC-02** | `valid_text.json`, no signature header | POST webhook | `401`; zero DB writes, zero LLM/outbound calls, no webhook event row. |
| **P1-HMAC-03** | `tampered_text.json` bytes + signature computed for `valid_text.json` | POST webhook | `401`; zero side effects; mismatch logged as auth failure without body/signature values. |
| **P1-HMAC-04** | `valid_text.json` + signature from wrong test secret, malformed `sha256=` value, or wrong length/encoding | POST webhook each variant | `401` for every variant; constant-time comparison path; no stack trace or secret in response/log. |
| **P1-HMAC-05** | Same valid body re-sent after replay window or with stale timestamp (if timestamp policy applies) | POST webhook | Rejected per configured replay policy (`401`/`409` as documented); if replay policy is not in scope for Phase 1, document that decision explicitly and verify duplicate handling via `P1-WAMID-01`. |

---

## 3. Spoofed `tenant_id` / cross-tenant identifiers

**Contract:** authenticated credential determines tenant. Body/payload-supplied tenant identifiers are untrusted input and must never override the authenticated tenant.

| Case ID | Input / precondition | Action | Expected result |
|---|---|---|---|
| **P1-TENANT-01** | Valid Tenant A credential; payload includes `tenant_id`/`client_id` of Tenant B | Send webhook/API request | Request is rejected (`400`/`403`) or—if payload tenant field is optional—bound to Tenant A only; **never** writes to Tenant B. Prefer explicit rejection when conflicting tenant is supplied. |
| **P1-TENANT-02** | Valid Tenant A credential; payload contains Tenant B's lead phone/email/external ID | Send message/import request | No read/update/merge on Tenant B lead; response follows tenant-scoped not-found/created-new semantics; audit shows only Tenant A. |
| **P1-TENANT-03** | Missing, malformed, revoked, or wrong-environment API key; unknown tenant identifier | Call protected endpoint | `401`/`403` without tenant existence enumeration; no fallback to body tenant; generic error. |
| **P1-TENANT-04** | Tenant B row exists; Tenant A attempts direct object access by UUID/ID | GET/PATCH/DELETE resource | `404` (preferred) or `403`; RLS/application guard blocks access; no metadata leakage from Tenant B. |

---

## 4. Duplicate `wamid` / webhook ordering

**Contract:** inbound provider message ID is idempotent per tenant/channel; a duplicate must not create a second message, LLM turn, or outbound send. Out-of-order status callbacks must not regress terminal states.

| Case ID | Input / precondition | Action | Expected result |
|---|---|---|---|
| **P1-WAMID-01** | `valid_text.json` processed first; then `duplicate_wamid.json` (same `wamid.TEST-INBOUND-0001`) | POST duplicate sequentially | Duplicate is acknowledged (`200`/ignored) without a second message row/LLM call/outbound; idempotency record points to original; metric counted. |
| **P1-WAMID-02** | Two identical `valid_text.json` deliveries launched concurrently | POST in parallel | Exactly one wins; second observes unique constraint/idempotency lock and is ignored; no race double-send; no 500. |
| **P1-WAMID-03** | Outbound `wamid.TEST-OUTBOUND-0001` seeded as replied/terminal at timestamp `1767000100`; `out_of_order_delivered.json` has older `delivered` timestamp `1767000050` | POST signed status fixture | No regression from replied/read/terminal state; no duplicate send/follow-up; stale callback audited/ignored. |
| **P1-WAMID-04** | Same `wamid` with changed body or metadata from a different tenant | POST variant | Do not overwrite original payload; reject/flag anomaly; no cross-tenant attribution. |

---

## 5. Send timeout → `uncertain_timeout`

**Contract:** when a provider request raises `ReadTimeout` after the request may have reached the provider, do **not** mark it `failed` or blindly retry. Record an explicit uncertain state for reconciliation.

| Case ID | Input / precondition | Action | Expected result |
|---|---|---|---|
| **P1-TIMEOUT-01** | Outbound provider stub raises `ReadTimeout` after accepting bytes | Dispatch send | Outbound row transitions to `uncertain_timeout` (not `sent`, not `failed`); no automatic immediate resend; reconciliation marker/attempt count recorded. |
| **P1-TIMEOUT-02** | Provider stub raises connection error **before** request write (e.g., DNS/connect error) | Dispatch send | Normal retryable failure path (not `uncertain_timeout`); bounded backoff; no duplicate if never sent. |
| **P1-TIMEOUT-03** | Row is `uncertain_timeout`; signed status webhook later reports delivered/failed | Deliver status callback | Reconcile to authoritative provider status; clear uncertainty; no new outbound message. |
| **P1-TIMEOUT-04** | Row is `uncertain_timeout`; reconciliation query still indeterminate | Run reconciliation job | Remain `uncertain_timeout`/manual-review queue; never silently mark failed and resend; operator action documented. |

---

## 6. 30-second Redis outage / outbox recovery

**Contract:** event production does not lose events when Redis is unavailable; writes go to a durable outbox in the same DB transaction as the state change. On recovery, a relay publishes idempotent, IDs-only events and drains the backlog.

| Case ID | Input / precondition | Action | Expected result |
|---|---|---|---|
| **P1-OUTBOX-01** | Redis unavailable (simulated or stopped for a 30-second test window); inbound webhook succeeds | Send signed `valid_text.json` and commit state | API success does not fail due to Redis; outbox row committed atomically with message/lead change; event remains pending. |
| **P1-OUTBOX-02** | Outbox has N pending events; Redis restored after 30s simulated outage | Start/notify relay | All N events delivered/published once each (at-least-once with consumer dedupe); backlog drains; lag metric returns to zero. |
| **P1-OUTBOX-03** | Relay crashes/exits after publishing event but before marking row delivered | Restart relay with same outbox | Event may be re-published, but event key/idempotency prevents duplicate business effect; row eventually marked done. |
| **P1-OUTBOX-04** | Outbox contains a malformed/poison event | Run relay | Poison event moves to DLQ/quarantine after bounded attempts; other events continue in order; no infinite head-of-line block. |
| **P1-OUTBOX-05** | Redis restored; inspect published payloads | Consume stream/outbox | Payload contains only IDs/tenant/event envelope as designed—no names, phones, emails, message bodies, or secrets; consumer loads from DB and enforces tenant scope. |

---

## 7. `STOP` / DNC opt-out

**Contract:** explicit opt-out suppresses all non-transactional/follow-up outbound messaging for that contact/channel; it is processed even when a follow-up is in flight or scheduled.

| Case ID | Input / precondition | Action | Expected result |
|---|---|---|---|
| **P1-OPTOUT-01** | Active lead with scheduled follow-ups; inbound signed message `STOP` (also variants: `stop `, `Stop`, `STOPALL`, `UNSUBSCRIBE`, `CANCEL`, `END`, `QUIT`) | Process each variant | Contact/lead marked opted-out/DNC; pending follow-ups cancelled; only a compliant confirmation may be sent (if policy allows); no marketing/follow-up after opt-out. |
| **P1-OPTOUT-02** | Inbound text `"Please stop by the office tomorrow"` | Process message | Not treated as an opt-out keyword; normal conversation continues; classification documented. |
| **P1-OPTOUT-03** | Opt-out is committed while a follow-up send task is already queued/in-flight | Race follow-up dispatch against opt-out | Opt-out wins before provider call; if send already irreversibly dispatched, log/reconcile as post-opt-out exception and suppress retries; no further messages. |
| **P1-OPTOUT-04** | Same opted-out contact receives a new inbound non-STOP message later | Process message | DNC suppression remains in force for automated outbound; no automatic re-subscribe unless explicit `START` policy exists; human/transactional path documented. |
| **P1-OPTOUT-05** | Tenant A and Tenant B have records for the same synthetic phone | Trigger opt-out and check scoping | Opt-out is honored for the intended tenant/number; cross-tenant DNC scope follows written product/legal decision (see §10); no leak of another tenant's record. |

---

## 8. Unverified CSV quarantine and formula injection

**Contract:** CSV rows from unverified sources never become active leads or trigger outbound messaging; they are quarantined with a reason for review. Spreadsheet formula payloads must never execute on import or export.

| Case ID | Input / precondition | Action | Expected result |
|---|---|---|---|
| **P1-CSV-01** | `leads_clean.csv` from verified source with valid consent | Import | Rows import as leads (tenant-scoped); no quarantine rows; audit records import batch/counts. |
| **P1-CSV-02** | `leads_unverified_quarantine.csv` (mixed verification statuses) | Import | Rows with `unverified` / `unverified_no_consent` stored in quarantine with reason codes and **no active lead**, no AI call, no outbound; `verified` control row imports normally. |
| **P1-CSV-03** | Quarantined rows exist; auto-process/scheduler runs | Advance clock/run workers | Quarantine rows are never swept into active leads or messaged without explicit authorized approval action; approval path records actor and timestamp. |
| **P1-CSV-04** | `leads_formula_injection.csv` (fields beginning `=`, `+`, `-`, `@`, tab; HYPERLINK and DDE-style strings) | Import, then export/inspect | Imported/quarantined text is treated as literal data; no formula evaluation or command execution; stored values preserve or sanitize per policy; export escapes/prefixes dangerous leading characters (including phone `+`) per documented rule. |
| **P1-CSV-05** | Malformed CSV, oversized file, wrong encoding, duplicate external IDs within batch, formula in header | Import variants | Rejected/quarantined safely with bounded error details; no partial active import; no stack trace, PII, or full row echoed in logs. |

---

## 9. Non-response must never turn a lead `cold`

**Contract:** elapsed silence alone does not downgrade lead temperature to `cold` or apply a cold penalty. Cold requires an explicit, auditable signal defined by product policy.

| Case ID | Input / precondition | Action | Expected result |
|---|---|---|---|
| **P1-COLD-01** | New lead is `warm`/`hot`/unset; no inbound/outbound response | Advance fake clock through Day 1, Day 3, Day 7, Day 30; run scheduler/follow-up checks | Lead does **not** become `cold`; no cold penalty applied; temperature/state remains unchanged or moves only per explicit non-cold inactivity policy. |
| **P1-COLD-02** | Lead has unanswered follow-ups at Day 7/Day 30 | Run scoring/temperature jobs | No implicit `cold` transition or cold-only campaign trigger; score may reflect inactivity only per documented rule, and must not write `lead_temperature=cold`. |
| **P1-COLD-03** | Explicit disqualifying signal / verified non-interest / opt-out event | Apply signal | Expected state is explicit (e.g., disqualified or opt-out/DNC), auditable with reason/source; opt-out is not conflated with “cold” unless product defines it. |
| **P1-COLD-04** | Time advances while a `cold` status already exists from explicit signal | Run further time-based jobs | Cold status is not silently rewritten/cleared without explicit evidence; test asserts monotonic, auditable transitions. |

---

## 10. Open product decisions (must be confirmed before codifying assertions)

1. **Webhook replay policy:** Is a timestamp/replay window part of Phase 1 HMAC scope, or only raw-body HMAC + provider message ID idempotency?
2. **Conflicting tenant identifier:** prefer explicit `400`/`403` rejection vs silently binding to credential tenant; test currently allows rejection as preferred.
3. **DNC scope:** per tenant, per business phone number, or global across tenants? Keyword set and whether `START`/re-subscribe is supported?
4. **CSV schema / quarantine reason taxonomy:** exact column mapping and approval workflow for releasing quarantined rows.
5. **Cold definition:** exact allowed signals and allowed inactivity updates that do not produce `cold`; confirm no time-only downgrade is desired.
6. **`uncertain_timeout` operator flow:** alert/queue owner, max age, and reconciliation query cadence.

---

## 11. Fixture inventory

| Fixture | Purpose | Case IDs |
|---|---|---|
| `tests/fixtures/phase_1/meta_webhooks/valid_text.json` | Valid inbound message body | P1-HMAC-01, P1-WAMID-01/02, P1-OUTBOX-01 |
| `tests/fixtures/phase_1/meta_webhooks/tampered_text.json` | Body modified after signing | P1-HMAC-03 |
| `tests/fixtures/phase_1/meta_webhooks/duplicate_wamid.json` | Duplicate `wamid`, timestamp+1s | P1-WAMID-01/02 |
| `tests/fixtures/phase_1/meta_webhooks/out_of_order_delivered.json` | Older delivered callback after reply | P1-WAMID-03 |
| `tests/fixtures/phase_1/csv/leads_clean.csv` | Baseline clean import | P1-CSV-01 |
| `tests/fixtures/phase_1/csv/leads_unverified_quarantine.csv` | Mixed verification statuses | P1-CSV-02/03 |
| `tests/fixtures/phase_1/csv/leads_formula_injection.csv` | Spreadsheet formula/DDE payloads | P1-CSV-04/05 |
| `tests/fixtures/phase_1/manifest.json` | Machine-readable fixture map | all |

**Fixture validation rule:** tests must parse fixtures with a real JSON/CSV parser and verify no real PII/secret patterns are present in CI; fixtures are inert and must never be pointed at live providers.
