package main

import (
	"context"
	"database/sql"
	"time"
)

type requestStart struct {
	RequestID      string
	TenantID       string
	Alias          string
	ModelID        string
	Provider       string
	UpstreamModel  string
	Revision       int64
	GatewayID      string
	Stream         bool
	RunID          string
	SessionID      string
	WorkspaceID    string
	EstimatedInput int
	ReservedTokens int
}

type requestFinish struct {
	requestStart
	Status     string
	HTTPStatus int
	ErrorCode  string
	Usage      *tokenUsage
	Rejected   bool
}

type attemptRecord struct {
	RequestID     string
	Attempt       int
	InstanceIndex int
	InstanceID    string
	UpstreamHost  string
	Status        string
	HTTPStatus    int
	ErrorCode     string
}

type requestLedger interface {
	startRequest(ctx context.Context, req requestStart) error
	finishRequest(ctx context.Context, req requestFinish) error
	recordAttempt(ctx context.Context, att attemptRecord) error
}

type pgLedger struct {
	db *sql.DB
}

func nullableString(value string) sql.NullString {
	if value == "" {
		return sql.NullString{}
	}
	return sql.NullString{String: value, Valid: true}
}

func nullableInt(value int) sql.NullInt64 {
	if value == 0 {
		return sql.NullInt64{}
	}
	return sql.NullInt64{Int64: int64(value), Valid: true}
}

func (l *pgLedger) startRequest(ctx context.Context, req requestStart) error {
	_, err := l.db.ExecContext(ctx, `
		INSERT INTO maas_requests (
			request_id, tenant_id, alias, model_id, provider, upstream_model,
			revision, gateway_id, stream, run_id, session_id, workspace_id,
			status, usage_status, estimated_input_tokens, reserved_tokens
		) VALUES (
			$1, $2, $3, $4, $5, $6,
			$7, $8, $9, $10, $11, $12,
			'in_flight', 'pending', $13, $14
		)
		ON CONFLICT (request_id) DO NOTHING`,
		req.RequestID,
		req.TenantID,
		req.Alias,
		nullableString(req.ModelID),
		nullableString(req.Provider),
		req.UpstreamModel,
		req.Revision,
		req.GatewayID,
		req.Stream,
		nullableString(req.RunID),
		nullableString(req.SessionID),
		nullableString(req.WorkspaceID),
		req.EstimatedInput,
		req.ReservedTokens,
	)
	return err
}

func (l *pgLedger) finishRequest(ctx context.Context, req requestFinish) error {
	usageStatus := "unknown"
	var promptTokens, completionTokens, totalTokens sql.NullInt64
	if req.Rejected {
		usageStatus = "not_applicable"
	} else if req.Usage != nil {
		usageStatus = "known"
		promptTokens = sql.NullInt64{Int64: int64(req.Usage.PromptTokens), Valid: true}
		completionTokens = sql.NullInt64{Int64: int64(req.Usage.CompletionTokens), Valid: true}
		totalTokens = sql.NullInt64{Int64: int64(req.Usage.TotalTokens), Valid: true}
	}
	_, err := l.db.ExecContext(ctx, `
		INSERT INTO maas_requests (
			request_id, tenant_id, alias, model_id, provider, upstream_model,
			revision, gateway_id, stream, run_id, session_id, workspace_id,
			status, http_status, error_code, usage_status,
			estimated_input_tokens, reserved_tokens,
			prompt_tokens, completion_tokens, total_tokens, completed_at
		) VALUES (
			$1, $2, $3, $4, $5, $6,
			$7, $8, $9, $10, $11, $12,
			$13, $14, $15, $16,
			$17, $18,
			$19, $20, $21, now()
		)
		ON CONFLICT (request_id) DO UPDATE SET
			status = EXCLUDED.status,
			http_status = EXCLUDED.http_status,
			error_code = EXCLUDED.error_code,
			usage_status = EXCLUDED.usage_status,
			prompt_tokens = EXCLUDED.prompt_tokens,
			completion_tokens = EXCLUDED.completion_tokens,
			total_tokens = EXCLUDED.total_tokens,
			completed_at = COALESCE(maas_requests.completed_at, EXCLUDED.completed_at)`,
		req.RequestID,
		req.TenantID,
		req.Alias,
		nullableString(req.ModelID),
		nullableString(req.Provider),
		req.UpstreamModel,
		req.Revision,
		req.GatewayID,
		req.Stream,
		nullableString(req.RunID),
		nullableString(req.SessionID),
		nullableString(req.WorkspaceID),
		req.Status,
		nullableInt(req.HTTPStatus),
		nullableString(req.ErrorCode),
		usageStatus,
		req.EstimatedInput,
		req.ReservedTokens,
		promptTokens,
		completionTokens,
		totalTokens,
	)
	return err
}

func (l *pgLedger) recordAttempt(ctx context.Context, att attemptRecord) error {
	var completedAt sql.NullTime
	if att.Status != "in_flight" {
		completedAt = sql.NullTime{Time: time.Now().UTC(), Valid: true}
	}
	_, err := l.db.ExecContext(ctx, `
		INSERT INTO maas_request_attempts (
			request_id, attempt, instance_index, instance_id, upstream_host,
			status, http_status, error_code, completed_at
		) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
		ON CONFLICT (request_id, attempt) DO UPDATE SET
			status = EXCLUDED.status,
			http_status = COALESCE(EXCLUDED.http_status, maas_request_attempts.http_status),
			error_code = EXCLUDED.error_code,
			completed_at = COALESCE(maas_request_attempts.completed_at, EXCLUDED.completed_at)`,
		att.RequestID,
		att.Attempt,
		att.InstanceIndex,
		att.InstanceID,
		att.UpstreamHost,
		att.Status,
		nullableInt(att.HTTPStatus),
		nullableString(att.ErrorCode),
		completedAt,
	)
	return err
}
