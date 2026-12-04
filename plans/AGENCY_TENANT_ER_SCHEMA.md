# Agency / Tenant ER — Track A, revisions 0001 and 0002

```text
PRE-MERGE DRAFT. Revisions 0001 (tables) and 0002 (local RLS + portfolio
function). Track B tables (industry_profiles, tenant_id on pricing_rules and
inventory_units) are not in this diagram and are not revision 0002.
Not the Checkpoint 4 artifact.
Local RLS proof is not staging evidence: staging_claim=false, render_used=false,
live_database_used=false. M-16 remains Target-only.
```

**Branch:** `feat/v2-multi-industry-staging` (cut from `836079ac5e22bea8962a5bb51f353931132854ab`)
**Migrations:** `alembic/versions/0001_agency_tenant.py`, `alembic/versions/0002_rls_portfolio.py`, `alembic/versions/0003_industry_profiles.py`
**Head:** `0003_industry_profiles` (single head; chain length 3). `0003` is the industry-profile revision and is not RLS.
**Scope:** schema plus local RLS. Not applied to Render. `SessionLocal` is unchanged and still does not set `app.current_tenant_id`.

## 1. Diagram

```mermaid
erDiagram
    agencies ||--o{ tenants : "manages (agency_id, nullable)"
    agencies ||--o{ agency_memberships : "has"
    users ||--o{ agency_memberships : "belongs to"
    users ||--o{ tenant_memberships : "belongs to"
    tenants ||--o{ tenant_memberships : "has"
    agencies ||--o{ team_member_tenant_assignments : "assigns"
    users ||--o{ team_member_tenant_assignments : "receives"
    tenants ||--o{ team_member_tenant_assignments : "scoped to"
    tenants ||--o{ onboarding_workflows : "onboards"
    onboarding_workflows ||--o{ onboarding_step_logs : "logs"
    tenants ||--o{ tenant_secrets : "owns"
    tenants ||--o{ export_jobs : "exports"
    users ||--o{ export_jobs : "requests"
    tenants ||--o{ webhook_destinations : "resolves"
    tenants ||--o{ tenant_webhook_events : "ingests"
    clients ||--o| tenants : "legacy_client_id (nullable)"

    agencies {
        uuid id PK
        text name
        text slug UK
        text status
        timestamptz created_at
    }
    tenants {
        uuid id PK
        uuid agency_id FK "nullable = standalone"
        int legacy_client_id FK "nullable"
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
        uuid agency_id PK,FK
        uuid user_id PK,FK
        uuid tenant_id PK,FK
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
        text kind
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
```

Two tenant shapes are intentional:

- agency-managed: `tenants.agency_id` points at an agency
- standalone business: `tenants.agency_id IS NULL`

`team_member_tenant_assignments` uses a composite foreign key on
`(agency_id, tenant_id)` → `tenants(agency_id, id)`, so a member cannot be
assigned a tenant that belongs to a different agency.

## 2. Decisions recorded in 0001

| Decision | Why |
|---|---|
| `users` table | `agency_memberships.user_id` and `tenant_memberships.user_id` need a real target. The five roles live here. |
| `tenant_memberships` | Section 4 requires `client_admin` / `client_user`. Without this table those roles have no membership record to authorize against. |
| `tenants.legacy_client_id` | Bridges a tenant to the existing integer V1 `clients.id` so portal lead reads and exports can be scoped without altering V1 `leads`. |
| `export_jobs` | Section 4 requires enqueue-time `actor_user_id`, `actor_role`, `tenant_id` and a re-check before serving a file. |
| `webhook_destinations`, `tenant_webhook_events` | Section 5 requires the tenant to come from a server-side destination map, never the payload. |
| Separate declarative base | `scripts/ci_bootstrap_db.py` runs `models.Base.metadata.create_all`. Track A tables must not leak into the V1 CI schema without RLS. |
| No RLS in 0001 | The 0001 comment deferred RLS until a staging database existed. That deferral was wrong for the code. 0001 itself still does not enable RLS. 0002 adds the roles and policies on a throwaway local database. That is not a staging proof and does not claim isolation is shipped. |

## 3. DDL (0001)

```sql
CREATE TABLE agencies (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL,
    slug text NOT NULL,
    status text NOT NULL DEFAULT 'active',
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_agencies_status CHECK (status IN ('active','suspended','archived')),
    CONSTRAINT uq_agencies_slug UNIQUE (slug)
);

CREATE TABLE tenants (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    agency_id uuid NULL REFERENCES agencies(id) ON DELETE RESTRICT,
    legacy_client_id integer NULL REFERENCES clients(id) ON DELETE SET NULL,
    industry_key text NOT NULL,
    industry_profile_version integer NOT NULL DEFAULT 1,
    status text NOT NULL DEFAULT 'active',
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_tenants_profile_version CHECK (industry_profile_version >= 1),
    CONSTRAINT ck_tenants_status CHECK (status IN ('active','suspended','archived')),
    CONSTRAINT uq_tenants_agency_id_id UNIQUE (agency_id, id),
    CONSTRAINT uq_tenants_legacy_client_id UNIQUE (legacy_client_id)
);

CREATE TABLE users (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email text NOT NULL,
    hashed_password text NOT NULL,
    role text NOT NULL,
    is_active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_users_role CHECK (role IN
        ('platform_admin','agency_owner','agency_member','client_admin','client_user')),
    CONSTRAINT uq_users_email UNIQUE (email)
);

CREATE TABLE agency_memberships (
    agency_id uuid NOT NULL REFERENCES agencies(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role text NOT NULL,
    status text NOT NULL DEFAULT 'active',
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (agency_id, user_id),
    CONSTRAINT ck_agency_memberships_role CHECK (role IN ('agency_owner','agency_member')),
    CONSTRAINT ck_agency_memberships_status CHECK (status IN ('active','invited','revoked'))
);

CREATE TABLE tenant_memberships (
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role text NOT NULL,
    status text NOT NULL DEFAULT 'active',
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, user_id),
    CONSTRAINT ck_tenant_memberships_role CHECK (role IN ('client_admin','client_user')),
    CONSTRAINT ck_tenant_memberships_status CHECK (status IN ('active','invited','revoked'))
);

CREATE TABLE team_member_tenant_assignments (
    agency_id uuid NOT NULL,
    user_id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (agency_id, user_id, tenant_id),
    CONSTRAINT fk_assignments_membership
        FOREIGN KEY (agency_id, user_id)
        REFERENCES agency_memberships(agency_id, user_id) ON DELETE CASCADE,
    CONSTRAINT fk_assignments_tenant_in_agency
        FOREIGN KEY (agency_id, tenant_id)
        REFERENCES tenants(agency_id, id) ON DELETE CASCADE
);

CREATE TABLE onboarding_workflows (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    industry_key text NOT NULL,
    industry_profile_version integer NOT NULL DEFAULT 1,
    state text NOT NULL DEFAULT 'agency_registration',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_onboarding_workflows_state CHECK (state IN (
        'agency_registration','client_configuration_form','tenant_provisioning',
        'industry_profile_assignment','user_and_role_creation','integrations',
        'knowledge_base_ingestion','ai_configuration','crm_configuration',
        'automated_testing','technical_approval','go_live','handover'))
);

CREATE TABLE onboarding_step_logs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workflow_id uuid NOT NULL REFERENCES onboarding_workflows(id) ON DELETE CASCADE,
    step text NOT NULL,
    idempotency_key text NOT NULL,
    status text NOT NULL DEFAULT 'completed',
    result jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_onboarding_step_logs_step CHECK (step IN (
        'agency_registration','client_configuration_form','tenant_provisioning',
        'industry_profile_assignment','user_and_role_creation','integrations',
        'knowledge_base_ingestion','ai_configuration','crm_configuration',
        'automated_testing','technical_approval','go_live','handover')),
    CONSTRAINT ck_onboarding_step_logs_status CHECK (status IN ('completed','failed','skipped')),
    CONSTRAINT uq_onboarding_step_logs_idempotency_key UNIQUE (idempotency_key)
);

CREATE TABLE tenant_secrets (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    kind text NOT NULL,
    ciphertext text NOT NULL,
    configured boolean NOT NULL DEFAULT true,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_tenant_secrets_kind CHECK (kind IN ('whatsapp','crm','email')),
    CONSTRAINT uq_tenant_secrets_tenant_kind UNIQUE (tenant_id, kind)
);

CREATE TABLE export_jobs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    actor_user_id uuid NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    actor_role text NOT NULL,
    status text NOT NULL DEFAULT 'queued',
    object_key text NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz NULL,
    CONSTRAINT ck_export_jobs_actor_role CHECK (actor_role IN
        ('platform_admin','agency_owner','agency_member','client_admin','client_user')),
    CONSTRAINT ck_export_jobs_status CHECK (status IN ('queued','running','ready','failed'))
);

CREATE TABLE webhook_destinations (
    phone_number_id text PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    provider text NOT NULL DEFAULT 'meta',
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE tenant_webhook_events (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    provider text NOT NULL,
    external_id text NULL,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE OR REPLACE FUNCTION forbid_pk_update()
RETURNS trigger AS $$
BEGIN
    IF NEW.id IS DISTINCT FROM OLD.id THEN
        RAISE EXCEPTION 'immutable column % cannot change', TG_ARGV[0]
            USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_agencies_id_immutable
BEFORE UPDATE ON agencies
FOR EACH ROW EXECUTE FUNCTION forbid_pk_update('agencies.id');

CREATE TRIGGER trg_tenants_id_immutable
BEFORE UPDATE ON tenants
FOR EACH ROW EXECUTE FUNCTION forbid_pk_update('tenants.id');

CREATE OR REPLACE FUNCTION forbid_tenant_agency_change()
RETURNS trigger AS $$
BEGIN
    IF NEW.agency_id IS DISTINCT FROM OLD.agency_id THEN
        RAISE EXCEPTION 'immutable column tenants.agency_id cannot change'
            USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_tenants_agency_id_immutable
BEFORE UPDATE ON tenants
FOR EACH ROW EXECUTE FUNCTION forbid_tenant_agency_change();
```

## 4. Revision 0002 — RLS and portfolio function

Local proof only. `staging_claim=false`. `render_used=false`. `live_database_used=false`. This revision does not close M-16. `SessionLocal` still does not set `app.current_tenant_id`. V1 tables are not altered and do not have `FORCE ROW LEVEL SECURITY`.

Roles, both `NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE`. No password is stored in git. A staging login password is not this revision's job. `CREATE ROLE` / `DROP ROLE` run outside the Alembic transaction because roles are cluster-wide and survive `DROP DATABASE`.

| Role | Purpose |
|---|---|
| `imperion_app` | Application role. Policies are `TO imperion_app`, not `TO PUBLIC`. Owns zero tables. |
| `imperion_metrics_reader` | Owner of `get_agency_portfolio_metrics`. `NOLOGIN`. `imperion_app` is not a member of this role. |

`ENABLE` and `FORCE ROW LEVEL SECURITY` on these nine tables only:

- `tenants` (policy compares `id`)
- `tenant_memberships` (policy compares `tenant_id`)
- `team_member_tenant_assignments` (policy compares `tenant_id`)
- `onboarding_workflows` (policy compares `tenant_id`)
- `onboarding_step_logs` (no `tenant_id` column; policy resolves the tenant through `onboarding_workflows.workflow_id`. `0001` is not rewritten to add a column.)
- `tenant_secrets` (policy compares `tenant_id`)
- `export_jobs` (policy compares `tenant_id`)
- `webhook_destinations` (policy compares `tenant_id`)
- `tenant_webhook_events` (policy compares `tenant_id`)

Not on `agencies`, `users`, `agency_memberships`, or any V1 table.

Predicate. The only GUC is `app.current_tenant_id`. There is no `app.current_agency_id`. Unset or empty returns no rows. A non-UUID raises `22P02`. The GUC is not defaulted and the error is not caught.

```sql
nullif(current_setting('app.current_tenant_id', true), '') IS NOT NULL
AND <col> = nullif(current_setting('app.current_tenant_id', true), '')::uuid
```

`get_agency_portfolio_metrics(p_agency_id uuid, p_user_id uuid)` returns `tenant_id`, `industry_key`, `industry_profile_version`. It is `SECURITY DEFINER`, owner `imperion_metrics_reader`, `SET search_path = public`. `EXECUTE` is revoked from `PUBLIC` and granted only to `imperion_app`.

Because that owner is `NOBYPASSRLS`, `FORCE` applies inside the function too. A second policy, `FOR SELECT TO imperion_metrics_reader USING (true)`, exists on `tenants` and `team_member_tenant_assignments` only. That is not a bypass:

- the role is `NOLOGIN`
- `imperion_app` is not a member of it
- `EXECUTE` is not granted to `PUBLIC`
- the function reads `agency_memberships` and rejects anyone who is not an active `agency_owner` or `agency_member` for that agency

Direct `SELECT` on `agency_memberships` is revoked from `imperion_app`. `GRANT SELECT` on that table goes to the function owner only. The table has no tenant GUC policy because it has no `tenant_id`.

| Caller | Result |
|---|---|
| `agency_owner` | tenants whose `agency_id` is `p_agency_id`. A standalone tenant (`agency_id IS NULL`) is not in that set. Another agency's tenants are not in that set. |
| `agency_member` | only rows in `team_member_tenant_assignments` for that agency/user pair. No assignment is an empty result, not an exception. |
| no row, revoked status, or any other role | `42501` and the message `unauthorized agency portfolio access` |

`users.role` is not consulted. A user whose column says `agency_owner` but whose membership is missing or revoked is unauthorized.

## 5. Not in these revisions

- Track B `industry_profiles` and `tenant_id` on `pricing_rules` / `inventory_units`. Those are not revision `0002`. They are added by revision `0003_industry_profiles`. This document does not add them to the `0002` section.
- Application database-role wiring. `SessionLocal` still connects as the current V1 role and never sets `app.current_tenant_id`. Phase 3 checks in `app/tenancy/auth.py` are application RBAC. They do not enable RLS and do not close M-16.
- Composite tenant foreign keys and `FORCE RLS` on V1 `leads`, `messages`, and `webhook_logs`. Enabling that while `SessionLocal` does not set the GUC would fail the current app closed. That remains a release blocker. It is not an M-16 closure.
- Staging execution. No `evidence/staging/STAGING_POSTGRES_RLS_PROOF`.

M-16 therefore remains **`Target-only`** in `plans/V2_CONSOLIDATED_STATUS_MATRIX.md`.

## 6. Application RBAC (not a schema revision)

`app/tenancy/auth.py`, `app/api/portal_v2.py`, and `app/api/agency_v2.py` enforce tenant access in the request. This is not revision `0003` and it is not RLS.

- `POST /api/v2/auth/login` issues a token with `v2: true` and `sub` equal to the user UUID. A v1 token presented to a v2 route is `401`. `POST /api/v1/auth/login` is unchanged.
- `X-Active-Tenant` is not proof. It is rejected when it is the only tenant source, and it is `403` when it disagrees with the path, query, or body.
- `users.role` is not the allow decision. Portal routes require an active `tenant_memberships` row. Agency routes require an active `agency_memberships` row, and an `agency_member` also needs `team_member_tenant_assignments`.
- Lead reads go through `tenants.legacy_client_id` → `leads.client_id`. A lead owned by another legacy client is `403`, not an empty `200`.
- Export download re-reads `actor_user_id`, `actor_role`, and `tenant_id`, then re-checks the live membership before returning bytes. The stored `actor_role` is not a grant.

`staging_claim=false`. `render_used=false`. `live_database_used=false`. No staging proof was run.

### 6.1 Non-database isolation helpers (Phase 4)

`app/tenancy/redis_keys.py`, `app/tenancy/webhooks.py`, and `app/tenancy/exports.py` are new helpers. They are not revision `0003`, not RLS, and not a database-role change.

- `tenant_key(tenant_id, *parts)` prefixes every new cache key with `tenant:<uuid>:`. It raises `ValueError` when the tenant is missing, empty, or not a UUID. `tenant_scope_filter(tenant_id, **filters)` returns a filter dict and fails the same way.
- Legacy Redis keys are **not** migrated. `session_lock:{scoped_session_id}` in `main.py` stays byte-for-byte unchanged, so existing locks and in-flight state survive the Phase 4 deploy.
- `resolve_webhook_tenant(...)` resolves the tenant from `webhook_destinations.phone_number_id` first, then from an already-verified tenant id. A `tenant_id` inside the provider payload is ignored. With no source it raises `WebhookTenantError` and inserts nothing.
- Webhook logs go through `app.utils.redaction`. Token, API-key, authorization, secret, and password fields are dropped before logging, never merely masked.
- The stored `tenant_webhook_events.payload` is not a response; callers use `webhook_public_view(event)`, which exposes only `id`, `tenant_id`, `provider`, and `external_id`. `external_id` is returned only after it is scrubbed: run through `redact_text`, and `null` when it equals or contains a secret value stored under a `token`, `api_key`, `apikey`, `authorization`, `secret`, or `password` key in `event.payload`.
- `export_object_key(tenant_id, job_id)` returns the logical key `exports/tenants/<uuid>/<job>.csv`. Both arguments must be UUIDs, which rejects traversal. Download still builds the bytes in memory after the Phase 3 ownership re-check.
- `app/api/portal_v2.py` stores the returned `object_key` on the export job. This is a column write, not a new revision.

`tenant_key`, `tenant_scope_filter`, and `resolve_webhook_tenant` are the contract for new callers; legacy Redis, RAG, graph, and Twilio traffic are not migrated in this pass and are not claimed as tenant-scoped.

M-16 remains **`Target-only`**. These helpers reduce cross-tenant leakage in cache keys, webhook attribution, and export paths; they do not enable row-level security.

## 7. Onboarding state machine (not a schema revision)

`app/tenancy/onboarding.py` is application code. It is not revision `0003`, not RLS, and not a database-role change. `onboarding_workflows.tenant_id` stays `NOT NULL`. `start_onboarding` creates the tenant in the same transaction; `tenant_provisioning` does not insert another one. M-16 remains **`Target-only`**.

The proof scripts `scripts/prove_staging_postgres_rls.py` and `scripts/prove_staging_e2e_agency.py` exit `STAGING_NOT_EXECUTED` and no `evidence/staging/` pass file was written.

