"""Add MaaS tenant quotas, idempotent metering tables, and session usage links."""

from alembic import op

revision = "20261202_0031"
down_revision = "20261130_0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE maas_tenants
            ADD COLUMN rpm_limit integer CHECK (rpm_limit IS NULL OR rpm_limit > 0),
            ADD COLUMN tpm_limit integer CHECK (tpm_limit IS NULL OR tpm_limit > 0),
            ADD COLUMN concurrency_limit integer CHECK (concurrency_limit IS NULL OR concurrency_limit > 0)
    """)
    op.execute("""
        CREATE TABLE maas_requests (
            request_id text PRIMARY KEY,
            tenant_id text NOT NULL,
            alias text NOT NULL,
            model_id text,
            provider text,
            upstream_model text NOT NULL,
            revision bigint NOT NULL,
            gateway_id text NOT NULL,
            stream boolean NOT NULL,
            run_id text,
            session_id text,
            workspace_id text,
            status text NOT NULL CHECK (status IN ('in_flight', 'completed', 'rejected', 'failed', 'cancelled')),
            http_status integer,
            error_code text,
            usage_status text NOT NULL DEFAULT 'pending' CHECK (usage_status IN ('pending', 'known', 'unknown', 'not_applicable')),
            estimated_input_tokens integer NOT NULL DEFAULT 0 CHECK (estimated_input_tokens >= 0),
            reserved_tokens integer NOT NULL DEFAULT 0 CHECK (reserved_tokens >= 0),
            prompt_tokens integer CHECK (prompt_tokens IS NULL OR prompt_tokens >= 0),
            completion_tokens integer CHECK (completion_tokens IS NULL OR completion_tokens >= 0),
            total_tokens integer CHECK (total_tokens IS NULL OR total_tokens >= 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            completed_at timestamptz
        )
    """)
    op.execute("""
        CREATE INDEX idx_maas_requests_tenant_created
            ON maas_requests (tenant_id, created_at DESC, request_id DESC)
    """)
    op.execute("""
        CREATE INDEX idx_maas_requests_run_created
            ON maas_requests (run_id, created_at ASC)
            WHERE run_id IS NOT NULL
    """)
    op.execute("""
        CREATE INDEX idx_maas_requests_session_created
            ON maas_requests (session_id, created_at ASC)
            WHERE session_id IS NOT NULL
    """)
    op.execute("""
        CREATE INDEX idx_maas_requests_unknown_usage
            ON maas_requests (tenant_id, created_at DESC)
            WHERE usage_status = 'unknown'
    """)
    op.execute("""
        CREATE TABLE maas_request_attempts (
            request_id text NOT NULL REFERENCES maas_requests(request_id) ON DELETE CASCADE,
            attempt integer NOT NULL CHECK (attempt > 0),
            instance_index integer NOT NULL CHECK (instance_index > 0),
            instance_id text NOT NULL,
            upstream_host text NOT NULL DEFAULT '',
            status text NOT NULL CHECK (status IN ('in_flight', 'completed', 'failed', 'cancelled')),
            http_status integer,
            error_code text,
            started_at timestamptz NOT NULL DEFAULT now(),
            completed_at timestamptz,
            PRIMARY KEY (request_id, attempt)
        )
    """)
    op.execute("""
        ALTER TABLE token_usage_records
            ADD COLUMN maas_request_id text
    """)
    op.execute("""
        CREATE UNIQUE INDEX idx_token_usage_maas_request_id
            ON token_usage_records (maas_request_id)
            WHERE maas_request_id IS NOT NULL
    """)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_token_usage_maas_request_id")
    op.execute("ALTER TABLE token_usage_records DROP COLUMN IF EXISTS maas_request_id")
    op.drop_table("maas_request_attempts")
    op.drop_table("maas_requests")
    op.execute("""
        ALTER TABLE maas_tenants
            DROP COLUMN IF EXISTS concurrency_limit,
            DROP COLUMN IF EXISTS tpm_limit,
            DROP COLUMN IF EXISTS rpm_limit
    """)
