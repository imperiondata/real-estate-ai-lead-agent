"""Industry profiles + nullable tenant_id on V1 pricing/inventory (revision 0003).

Revision ID: 0003_industry_profiles
Revises: 0002_rls_portfolio

This is **not** a schema revision for RLS and is not a database-role change.
M-16 remains Target-only. No row-level security is enabled on any table here.
``app.current_tenant_id`` is not set. No V1 table loses ``client_id``.

This revision is **not** inventing a second copy. PR #5 (Track B) adds the
``IndustryProfile`` ORM model on ``models.Base`` (table ``industry_profiles``),
a runtime ``DbProfileStore.create_schema``, and a non-Alembic ``migrate_db.py``
that already issues ``ALTER TABLE ... ADD COLUMN IF NOT EXISTS tenant_id
VARCHAR(36)`` for ``pricing_rules`` and ``inventory_units``. But PR #5 adds
**no Alembic revision**; ``alembic heads`` is ``0002_rls_portfolio`` and no
``0003`` exists in the chain. Its own docstring says the Alembic revision is
written after merge from the column list in the PR body. That revision is this
file. ``CREATE TABLE IF NOT EXISTS`` / ``ADD COLUMN IF NOT EXISTS`` make it
safe on a database where PR #5's ``migrate_db.py`` was already run; nothing is
created twice.

Column list taken from PR #5's ``IndustryProfile`` model and PR body, not a
new design:

``industry_profiles`` (not a Track-B-only re-invention; matches
``app.industry.profile_store.IndustryProfile``):
- ``id`` serial primary key
- ``industry_key`` varchar not null
- ``version`` integer not null
- ``document`` jsonb not null
- ``status`` varchar not null default ``published``
- ``created_at`` timestamptz not null default now()
- ``UNIQUE (industry_key, version)`` (``uq_industry_profiles_key_version``)

Plus **nullable** ``tenant_id VARCHAR(36)`` on V1 ``pricing_rules`` and
``inventory_units`` (+ indexes). ``client_id`` is **not** dropped. No ``FORCE
ROW LEVEL SECURITY`` / no ``ENABLE ROW LEVEL SECURITY`` on those V1 tables
(``SessionLocal`` never sets ``app.current_tenant_id``; forcing RLS would fail
the current app closed). V1 tables are otherwise unaltered. Revision ``0001``
and ``0002`` are not edited. ``0003`` is the industry-profile revision and is
not RLS.
"""

from __future__ import annotations

from alembic import op

revision = "0003_industry_profiles"
down_revision = "0002_rls_portfolio"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS industry_profiles (
            id SERIAL PRIMARY KEY,
            industry_key VARCHAR(64) NOT NULL,
            version INTEGER NOT NULL,
            document JSONB NOT NULL,
            status VARCHAR(16) NOT NULL DEFAULT 'published',
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_industry_profiles_key_version UNIQUE (industry_key, version)
        );
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_industry_profiles_industry_key ON industry_profiles (industry_key);")

    # Nullable tenant_id on V1 tables. client_id NOT dropped. No RLS. No GUC.
    op.execute("ALTER TABLE pricing_rules ADD COLUMN IF NOT EXISTS tenant_id VARCHAR(36);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_pricing_rules_tenant_id ON pricing_rules (tenant_id);")
    op.execute("ALTER TABLE inventory_units ADD COLUMN IF NOT EXISTS tenant_id VARCHAR(36);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_inventory_units_tenant_id ON inventory_units (tenant_id);")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_inventory_units_tenant_id;")
    op.execute("ALTER TABLE inventory_units DROP COLUMN IF EXISTS tenant_id;")
    op.execute("DROP INDEX IF EXISTS ix_pricing_rules_tenant_id;")
    op.execute("ALTER TABLE pricing_rules DROP COLUMN IF EXISTS tenant_id;")
    op.execute("DROP TABLE IF EXISTS industry_profiles;")
