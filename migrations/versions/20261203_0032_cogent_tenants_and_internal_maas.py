"""Promote MaaS tenants to first-class Cogent tenants and internalize MaaS auth."""

from alembic import op

revision = "20261203_0032"
down_revision = "20261202_0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE maas_tenants RENAME TO tenants")
    op.execute("""
        ALTER TABLE tenants
            ADD COLUMN display_name text NOT NULL DEFAULT '',
            ADD COLUMN status text NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'disabled')),
            ADD COLUMN is_admin boolean NOT NULL DEFAULT false,
            ADD COLUMN created_at timestamptz NOT NULL DEFAULT now(),
            ADD COLUMN updated_at timestamptz NOT NULL DEFAULT now()
    """)
    op.execute("UPDATE tenants SET display_name = id WHERE display_name = ''")
    op.execute("""
        INSERT INTO tenants (id, display_name, status, is_admin)
        VALUES ('owner', 'Local Owner', 'active', true)
        ON CONFLICT (id) DO UPDATE SET
            is_admin = true,
            display_name = CASE
                WHEN tenants.display_name = '' THEN 'Local Owner'
                ELSE tenants.display_name
            END
    """)

    op.drop_table("maas_keys")
    op.execute("""
        CREATE TABLE tenant_tokens (
            id uuid PRIMARY KEY,
            tenant_id text NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
            name text NOT NULL DEFAULT 'default',
            token_prefix text NOT NULL,
            digest bytea UNIQUE NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            last_used_at timestamptz,
            revoked_at timestamptz
        )
    """)
    op.execute("""
        CREATE INDEX idx_tenant_tokens_tenant_created
            ON tenant_tokens (tenant_id, created_at DESC)
    """)

    op.execute("""
        ALTER TABLE sessions
            ADD COLUMN tenant_id text NOT NULL DEFAULT 'owner'
    """)
    op.execute("""
        UPDATE sessions
        SET tenant_id = CASE
            WHEN user_id LIKE 'tenant:%' THEN substring(user_id FROM 8)
            WHEN user_id IS NOT NULL AND btrim(user_id) <> '' THEN btrim(user_id)
            ELSE 'owner'
        END
    """)
    op.execute("""
        CREATE INDEX idx_sessions_tenant_updated
            ON sessions (tenant_id, updated_at DESC, id DESC)
    """)

    op.execute("""
        ALTER TABLE workspaces
            ADD COLUMN tenant_id text
    """)

    op.execute("""
        ALTER TABLE agent_runs
            ADD COLUMN tenant_id text NOT NULL DEFAULT 'owner'
    """)
    op.execute("""
        CREATE INDEX idx_agent_runs_tenant_updated
            ON agent_runs (tenant_id, updated_at DESC)
    """)

    op.execute("""
        ALTER TABLE token_usage_records
            ADD COLUMN tenant_id text
    """)
    op.execute("""
        CREATE INDEX idx_token_usage_tenant_created
            ON token_usage_records (tenant_id, created_at DESC)
            WHERE tenant_id IS NOT NULL
    """)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_token_usage_tenant_created")
    op.execute("ALTER TABLE token_usage_records DROP COLUMN IF EXISTS tenant_id")

    op.execute("DROP INDEX IF EXISTS idx_agent_runs_tenant_updated")
    op.execute("ALTER TABLE agent_runs DROP COLUMN IF EXISTS tenant_id")

    op.execute("ALTER TABLE workspaces DROP COLUMN IF EXISTS tenant_id")

    op.execute("DROP INDEX IF EXISTS idx_sessions_tenant_updated")
    op.execute("ALTER TABLE sessions DROP COLUMN IF EXISTS tenant_id")

    op.execute("DROP INDEX IF EXISTS idx_tenant_tokens_tenant_created")
    op.drop_table("tenant_tokens")
    op.execute("""
        CREATE TABLE maas_keys (
            id uuid PRIMARY KEY,
            tenant_id text NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
            digest bytea UNIQUE NOT NULL,
            revoked_at timestamptz
        )
    """)

    op.execute("""
        ALTER TABLE tenants
            DROP COLUMN IF EXISTS updated_at,
            DROP COLUMN IF EXISTS created_at,
            DROP COLUMN IF EXISTS is_admin,
            DROP COLUMN IF EXISTS status,
            DROP COLUMN IF EXISTS display_name
    """)
    op.execute("ALTER TABLE tenants RENAME TO maas_tenants")
