# Agency / tenant ER — revisions 0001 through 0004

```text
Schema description only. Read from alembic/versions/0001_agency_tenant.py,
0002_rls_portfolio.py, 0003_industry_profiles.py, and
0004_full_operational_rls_and_composite_fks.py.
Not applied by this document. staging_claim=false. render_used=false.
live_database_used=false. V2_DUAL_WRITE was not changed and stays False.
M-16 is not closed here.
```

**Source branch of the migrations:** `feat/v2-multi-industry-staging` at `fec189a701c1d962454d0b858796f6bd53105949`  
**This file:** rewritten on `docs/track-a-security-audit`. The previous copy was a pre-merge draft of 0001–0003 and is superseded.  
**Head named in the chain:** `0004_full_operational_rls_and_composite_fks` revises `0003_industry_profiles`.  
**FORCE RLS count:** 9 (0002) + 15 (0004) = 24. Five tables are intentionally not forced.

## 1. Diagram

```mermaid
erDiagram
    agencies ||--o{ tenants : "agency_id nullable = standalone"
    agencies ||--o{ agency_memberships : "has"
    users ||--o{ agency_memberships : "belongs to"
    users ||--o{ tenant_memberships : "belongs to"
    tenants ||--o{ tenant_memberships : "has"
    agency_memberships ||--o{ team_member_tenant_assignments : "agency_id, user_id"
    tenants ||--o{ team_member_tenant_assignments : "agency_id, id"
    tenants ||--o{ onboarding_workflows : "onboards"
    onboarding_workflows ||--o{ onboarding_step_logs : "logs"
    tenants ||--o{ tenant_secrets : "owns"
    tenants ||--o{ export_jobs : "exports"
    users ||--o{ export_jobs : "actor_user_id"
    tenants ||--o{ webhook_destinations : "resolves"
    tenants ||--o{ tenant_webhook_events : "ingests"
    clients ||--o| tenants : "legacy_client_id nullable"
    industry_profiles }o--o{ tenants : "industry_key, version (no FK)"

    tenants ||--o{ sessions : "tenant_id"
    tenants ||--o{ leads : "tenant_id"
    tenants ||--o{ messages : "tenant_id"
    tenants ||--o{ event_logs : "tenant_id"
    tenants ||--o{ follow_up_states : "tenant_id"
    tenants ||--o{ dlq_events : "tenant_id"
    tenants ||--o{ agents : "tenant_id"
    tenants ||--o{ approval_requests : "tenant_id"
    tenants ||--o{ agent_learning : "tenant_id"
    tenants ||--o{ notification_logs : "tenant_id"
    tenants ||--o{ lead_memories : "tenant_id"
    tenants ||--o{ agent_tasks : "tenant_id"
    tenants ||--o{ webhook_logs : "tenant_id"
    tenants ||--o{ pricing_rules : "tenant_id varchar"
    tenants ||--o{ inventory_units : "tenant_id varchar"

    sessions ||--o{ leads : "tenant_id, id"
    sessions ||--o{ messages : "tenant_id, id"
    sessions ||--o{ event_logs : "tenant_id, id"
    sessions ||--o{ follow_up_states : "tenant_id, id"
    leads ||--o{ notification_logs : "tenant_id, id"
    leads ||--o{ lead_memories : "tenant_id, id"
    leads ||--o{ agent_tasks : "tenant_id, id SET NULL lead_id"

    agencies {
        uuid id PK "immutable"
        text name
        text slug UK
        text status
        timestamptz created_at
    }
    tenants {
        uuid id PK "immutable"
        uuid agency_id FK "nullable, immutable, RESTRICT"
        int legacy_client_id FK "nullable, unique, SET NULL"
        text industry_key
        int industry_profile_version
        text status
        timestamptz created_at
    }
    users {
        uuid id PK
        text email UK
        text hashed_password
        text role
        bool is_active
        timestamptz created_at
    }
    agency_memberships {
        uuid agency_id PK,FK
        uuid user_id PK,FK
        text role "agency_owner|agency_member"
        text status
    }
    tenant_memberships {
        uuid tenant_id PK,FK
        uuid user_id PK,FK
        text role "client_admin|client_user"
        text status
    }
    team_member_tenant_assignments {
        uuid agency_id PK
        uuid user_id PK
        uuid tenant_id PK
    }
    onboarding_workflows {
        uuid id PK
        uuid tenant_id FK
        text industry_key
        int industry_profile_version
        text state
        timestamptz updated_at
    }
    onboarding_step_logs {
        uuid id PK
        uuid workflow_id FK
        text step
        text idempotency_key UK
        text status
        jsonb result
    }
    tenant_secrets {
        uuid id PK
        uuid tenant_id FK
        text kind "whatsapp|crm|email"
        text ciphertext
        bool configured
    }
    export_jobs {
        uuid id PK
        uuid tenant_id FK
        uuid actor_user_id FK
        text actor_role
        text status
        text object_key
    }
    webhook_destinations {
        text phone_number_id PK
        uuid tenant_id FK
        text provider
    }
    tenant_webhook_events {
        uuid id PK
        uuid tenant_id FK
        text provider
        text external_id
        jsonb payload
    }
    industry_profiles {
        int id PK
        varchar industry_key
        int version
        jsonb document
        varchar status
        timestamptz created_at
    }
    sessions {
        uuid tenant_id FK "nullable column, 0004"
        int id "UNIQUE (tenant_id, id)"
    }
    leads {
        uuid tenant_id FK
        int id
        int session_id "FK (tenant_id, session_id)"
    }
    webhook_logs {
        uuid tenant_id FK
        text message_sid PK "UNIQUE (tenant_id, message_sid)"
    }
    pricing_rules {
        varchar tenant_id "VARCHAR(36) from 0003"
        int id "UNIQUE (tenant_id, id)"
    }
    inventory_units {
        varchar tenant_id "VARCHAR(36) from 0003"
        int id "UNIQUE (tenant_id, id)"
    }
```

`tenants.agency_id` is nullable. A null value is a standalone tenant. `uq_tenants_agency_id_id` on `(agency_id, id)` exists so `team_member_tenant_assignments` can reference `(tenants.agency_id, tenants.id)`.

`industry_profiles` has no foreign key to `tenants`. The link is the `(industry_key, version)` pair on the tenant row. 0003 does not enable RLS on `industry_profiles`.

## 2. Immutable triggers (0001)

| Trigger | Table | Function | Rule |
|---|---|---|---|
| `trg_agencies_id_immutable` | `agencies` | `forbid_pk_update('agencies.id')` | `NEW.id` must equal `OLD.id`. `55000`. |
| `trg_tenants_id_immutable` | `tenants` | `forbid_pk_update('tenants.id')` | `NEW.id` must equal `OLD.id`. `55000`. |
| `trg_tenants_agency_id_immutable` | `tenants` | `forbid_tenant_agency_change()` | `NEW.agency_id` must equal `OLD.agency_id`. `55000`. |

All three are `BEFORE UPDATE` / `FOR EACH ROW`.

## 3. Composite keys and foreign keys

### 0001 (agency graph)

| Name | Shape |
|---|---|
| `uq_tenants_agency_id_id` | `UNIQUE (agency_id, id)` on `tenants` |
| `fk_assignments_membership` | `(agency_id, user_id)` → `agency_memberships (agency_id, user_id)` `ON DELETE CASCADE` |
| `fk_assignments_tenant_in_agency` | `(agency_id, tenant_id)` → `tenants (agency_id, id)` `ON DELETE CASCADE` |

### 0004 (operational graph)

`tenant_id UUID` is added nullable on the 12 client-scoped tables and on `webhook_logs`, then backfilled from `tenants.legacy_client_id` (and, if still null, from the parent session or lead). The migration does not set `NOT NULL`.

`pricing_rules.tenant_id` and `inventory_units.tenant_id` stay `VARCHAR(36)` from 0003. 0004 does not retype them.

| Constraint | Tables | Definition |
|---|---|---|
| `fk_<table>_tenant_id` | 12 UUID client-scoped tables + `webhook_logs` | `FOREIGN KEY (tenant_id) REFERENCES tenants (id) ON DELETE CASCADE` |
| `uq_<table>_tenant_id_id` | 12 UUID client-scoped tables + `pricing_rules` + `inventory_units` | `UNIQUE (tenant_id, id)` |
| `uq_webhook_logs_tenant_id_message_sid` | `webhook_logs` | `UNIQUE (tenant_id, message_sid)`. No `id` primary key. |
| `fk_<child>_tenant_session` | `leads`, `messages`, `event_logs`, `follow_up_states` | `FOREIGN KEY (tenant_id, session_id) REFERENCES sessions (tenant_id, id) ON DELETE CASCADE` |
| `fk_<child>_tenant_lead` | `notification_logs`, `lead_memories` | `FOREIGN KEY (tenant_id, lead_id) REFERENCES leads (tenant_id, id) ON DELETE CASCADE` |
| `fk_agent_tasks_tenant_lead` | `agent_tasks` | `FOREIGN KEY (tenant_id, lead_id) REFERENCES leads (tenant_id, id) ON DELETE SET NULL (lead_id)` |

UUID client-scoped tables: `sessions`, `leads`, `messages`, `event_logs`, `follow_up_states`, `dlq_events`, `agents`, `approval_requests`, `agent_learning`, `notification_logs`, `lead_memories`, `agent_tasks`.

0004 also installs `BEFORE INSERT` sync triggers (`sync_v1_row_tenant_id`, `sync_v1_varchar_tenant_id`, `sync_webhook_log_tenant_id`). Those fill a null `tenant_id` from `client_id` or the GUC. They are not the immutable-identity triggers in section 2.

## 4. FORCE RLS — 24 tables

Runtime role `imperion_app`: `NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOLOGIN`.  
Metrics owner `imperion_metrics_reader`: same flags. `imperion_app` is not a member of that role.

Policy name on both revisions: `p_imperion_app_isolation`, `FOR ALL TO imperion_app`, `USING` and `WITH CHECK`.

### 0002 — 9 tenant-owned tables

`tenants`, `tenant_memberships`, `team_member_tenant_assignments`, `onboarding_workflows`, `onboarding_step_logs`, `tenant_secrets`, `export_jobs`, `webhook_destinations`, `tenant_webhook_events`.

Predicate:

- `tenants`: GUC set and `id = app.current_tenant_id::uuid`
- `onboarding_step_logs`: GUC set and `workflow_id` in workflows of that tenant (the table has no `tenant_id`)
- every other table in the list: GUC set and `tenant_id = app.current_tenant_id::uuid`

Empty or missing `app.current_tenant_id` fails closed (`nullif(...) IS NOT NULL` is false).

`agency_memberships` is not in this list. 0002 `REVOKE ALL` on it from `imperion_app`.

### 0004 — 15 operational tables

`sessions`, `leads`, `messages`, `event_logs`, `follow_up_states`, `dlq_events`, `agents`, `approval_requests`, `agent_learning`, `notification_logs`, `lead_memories`, `agent_tasks`, `webhook_logs`, `pricing_rules`, `inventory_units`.

Predicate (fail closed, invalid UUID raises `22P02` on the cast):

```text
CASE WHEN nullif(current_setting('app.current_tenant_id', true), '') IS NULL
     THEN false
     ELSE tenant_id::text = (nullif(...)::uuid)::text
END
```

`tenant_id::text` is what lets the same policy cover UUID columns and the `VARCHAR(36)` columns from 0003.

### Intentionally not FORCE RLS

`agencies`, `users`, `agency_memberships`, `clients`, `industry_profiles`.

0004 grants `imperion_app` `SELECT` on `users`, `clients`, and `industry_profiles`. That grant is not a tenant policy.

## 5. `get_agency_portfolio_metrics` (0002)

```text
get_agency_portfolio_metrics(p_agency_id uuid, p_user_id uuid)
  RETURNS TABLE (tenant_id uuid, industry_key text, industry_profile_version integer)
```

| Property | Value |
|---|---|
| Language | `plpgsql` |
| Security | `SECURITY DEFINER` |
| Owner | `imperion_metrics_reader` |
| `search_path` | `public` |
| `EXECUTE` | `REVOKE ALL` from `PUBLIC`. `GRANT EXECUTE` to `imperion_app` only. |

Unauthorized caller (membership missing, not `active`, or role other than `agency_owner` / `agency_member`) raises `42501` with message `unauthorized agency portfolio access`.

- `agency_owner`: every `tenants` row with `agency_id = p_agency_id`.
- `agency_member`: tenants linked through `team_member_tenant_assignments` for that agency and user.

`FORCE RLS` still applies to the owner, because the role is `NOBYPASSRLS`. 0002 adds `p_metrics_reader_select` (`FOR SELECT TO imperion_metrics_reader USING (true)`) on `tenants` and `team_member_tenant_assignments` only. `imperion_metrics_reader` is also granted `SELECT` on `agency_memberships`, `tenants`, and `team_member_tenant_assignments`. The permissive policy is not on the other 22 forced tables.

## 6. What this file does not claim

- It does not say the migration has been applied to Render or to any staging database.
- It does not mark M-16 closed. Tier-4 live proof is still absent.
- It does not change `V2_DUAL_WRITE`.
- `SessionLocal` behavior is outside these four files. This document does not assert that every request sets `app.current_tenant_id`.
