"""Publish model registry entries to MaaS tenants."""

from alembic import op

revision = "20261130_0030"
down_revision = "20261113_0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE maas_publications (
            alias text PRIMARY KEY,
            model_id text NOT NULL REFERENCES registered_models(id) ON DELETE CASCADE,
            revision bigserial NOT NULL UNIQUE,
            instances jsonb NOT NULL CHECK (
                jsonb_typeof(instances) = 'array' AND jsonb_array_length(instances) > 0)
        )
    """)
    op.execute("CREATE TABLE maas_tenants (id text PRIMARY KEY)")
    op.execute("""
        CREATE TABLE maas_keys (
            id uuid PRIMARY KEY,
            tenant_id text NOT NULL REFERENCES maas_tenants(id) ON DELETE CASCADE,
            digest bytea UNIQUE NOT NULL,
            revoked_at timestamptz
        )
    """)
    op.execute("""
        CREATE TABLE maas_grants (
            tenant_id text REFERENCES maas_tenants(id) ON DELETE CASCADE,
            alias text REFERENCES maas_publications(alias) ON DELETE CASCADE,
            PRIMARY KEY (tenant_id, alias)
        )
    """)


def downgrade() -> None:
    for table in ("maas_grants", "maas_keys", "maas_tenants", "maas_publications"):
        op.drop_table(table)
