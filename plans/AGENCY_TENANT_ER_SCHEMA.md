# Agency / Tenant ER — Track A, revision 0001

```text
PRE-MERGE DRAFT. Revision 0001 only. Track B tables (industry_profiles,
tenant_id on pricing_rules and inventory_units) are not in this diagram.
Not the Checkpoint 4 artifact.
```

**Branch:** `feat/v2-multi-industry-staging` (cut from `836079ac5e22bea8962a5bb51f353931132854ab`)
**Migration:** `alembic/versions/0001_agency_tenant.py`
**Head:** `0001_agency_tenant` (single head)
**Scope:** schema only. RLS roles, policies, and `get_agency_portfolio_metrics` are not in this revision.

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
| No RLS in 0001 | RLS roles and policies need the staging database decision. They land in a later revision; this revision does not claim isolation. |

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

## 4. Not in this revision

- RLS roles (`imperion_app`, `imperion_metrics_reader`), `ENABLE`/`FORCE ROW LEVEL SECURITY`, policies, and `get_agency_portfolio_metrics`.
- `industry_profiles` and `tenant_id` on `pricing_rules` / `inventory_units` (Track B, revision `0002`).
- Application role wiring. `SessionLocal` still connects as the current V1 role.

M-16 therefore remains **`Target-only`** in `plans/V2_CONSOLIDATED_STATUS_MATRIX.md`.
