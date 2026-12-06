package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"mime"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

type gateway struct {
	catalog          catalog
	client           *http.Client
	credentialDir    string
	internalSecret   string
	admitter         admitter
	ledger           requestLedger
	balancer         *instanceBalancer
	metrics          *gatewayMetrics
	gatewayID        string
	defaultMaxOutput int
}

type object = map[string]json.RawMessage

const maxRequest = 8 << 20
const maxResponse = 32 << 20

func (g *gateway) id() string {
	if g.gatewayID != "" {
		return g.gatewayID
	}
	return "maas-gateway"
}

func (g *gateway) lbPolicy() string {
	if g.balancer != nil {
		return g.balancer.policy()
	}
	return "sequential"
}

func (g *gateway) maxOutputReserve() int {
	if g.defaultMaxOutput > 0 {
		return g.defaultMaxOutput
	}
	return defaultMaxOutputReserve
}

func (g *gateway) handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", g.healthz)
	mux.HandleFunc("GET /metrics", g.serveMetrics)
	mux.HandleFunc("POST /internal/v1/chat/completions", g.serve)
	return mux
}

func validTenantID(raw string) string {
	val := strings.TrimSpace(raw)
	if len(val) == 0 || len(val) > 96 {
		return ""
	}
	for i := 0; i < len(val); i++ {
		ch := val[i]
		alnum := (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') || (ch >= '0' && ch <= '9')
		if i == 0 && !alnum {
			return ""
		}
		if !alnum && ch != '.' && ch != '_' && ch != '-' {
			return ""
		}
	}
	return val
}

func (g *gateway) healthz(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]string{
		"status":     "ok",
		"gateway_id": g.id(),
		"lb_policy":  g.lbPolicy(),
	})
}

func fail(w http.ResponseWriter, status int, code string) {
	w.Header().Set("Content-Type", "application/json")
	if status == 401 {
		w.Header().Set("WWW-Authenticate", "Bearer")
	}
	w.WriteHeader(status)
	json.NewEncoder(w).Encode(map[string]any{"error": map[string]string{
		"message": strings.ReplaceAll(code, "_", " "), "type": code, "code": code,
	}})
}

type parsedChat struct {
	body           object
	alias          string
	stream         bool
	includeUsage   bool
	estimatedInput int
	reservedTokens int
}

func (g *gateway) serve(w http.ResponseWriter, r *http.Request) {
	var id [16]byte
	rand.Read(id[:])
	requestID := hex.EncodeToString(id[:])
	w.Header().Set("X-Request-ID", requestID)
	w.Header().Set("X-Maas-Gateway-ID", g.id())
	w.Header().Set("Cache-Control", "no-store")
	suppliedSecret := r.Header.Get("X-Maas-Internal-Secret")
	if g.internalSecret == "" || subtle.ConstantTimeCompare([]byte(suppliedSecret), []byte(g.internalSecret)) != 1 {
		fail(w, 401, "unauthorized_gateway_caller")
		return
	}
	tenantID := validTenantID(r.Header.Get("X-Cogent-Tenant-ID"))
	if tenantID == "" {
		fail(w, 400, "invalid_tenant")
		return
	}

	chat, err := readChat(w, r, g.maxOutputReserve())
	if err != nil {
		var limit *http.MaxBytesError
		if errors.As(err, &limit) {
			fail(w, 413, "request_too_large")
		} else {
			fail(w, 400, "invalid_request")
		}
		return
	}

	ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
	defer cancel()
	a, err := g.catalog.authorize(ctx, tenantID, chat.alias)
	if err != nil {
		fail(w, 503, "catalog_unavailable")
		return
	}
	if a.Tenant == "" {
		fail(w, 403, "tenant_not_found")
		return
	}
	if a.Status != "" && a.Status != "active" {
		fail(w, 403, "tenant_disabled")
		return
	}
	if len(a.Models) == 0 {
		fail(w, 403, "model_not_allowed")
		return
	}
	p := a.Models[0]
	if expected := r.Header.Get("X-Maas-Revision"); expected != "" && expected != strconv.FormatInt(p.Revision, 10) {
		fail(w, 409, "publication_changed")
		return
	}
	targets, err := g.catalog.targets(ctx, p)
	if err != nil {
		fail(w, 503, "route_unavailable")
		return
	}
	cancel()
	g.admitAndForward(w, r, requestID, chat, p, targets, a)
}

func readChat(w http.ResponseWriter, r *http.Request, defaultOutput int) (parsedChat, error) {
	data, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxRequest))
	if err != nil {
		return parsedChat{}, err
	}
	var body object
	var alias string
	var stream bool
	var messages []json.RawMessage
	if json.Unmarshal(data, &body) != nil || json.Unmarshal(body["model"], &alias) != nil || alias == "" ||
		json.Unmarshal(body["messages"], &messages) != nil || len(messages) == 0 {
		return parsedChat{}, errors.New("model and messages are required")
	}
	if raw, ok := body["stream"]; ok && !isJSONNull(raw) && json.Unmarshal(raw, &stream) != nil {
		return parsedChat{}, errors.New("invalid stream flag")
	}
	includeUsage := false
	if raw, ok := body["stream_options"]; ok && !isJSONNull(raw) {
		var opts object
		if json.Unmarshal(raw, &opts) != nil || opts == nil {
			return parsedChat{}, errors.New("invalid stream_options")
		}
		if incRaw, hasInc := opts["include_usage"]; hasInc && !isJSONNull(incRaw) {
			if json.Unmarshal(incRaw, &includeUsage) != nil {
				return parsedChat{}, errors.New("invalid stream_options.include_usage")
			}
		}
	}
	outputCap := defaultOutput
	hasCompletionCap := false
	if raw, ok := body["max_completion_tokens"]; ok && !isJSONNull(raw) {
		var v int
		if json.Unmarshal(raw, &v) != nil || v <= 0 {
			return parsedChat{}, errors.New("invalid max_completion_tokens")
		}
		outputCap = v
		hasCompletionCap = true
	}
	if raw, ok := body["max_tokens"]; ok && !isJSONNull(raw) {
		var v int
		if json.Unmarshal(raw, &v) != nil || v <= 0 {
			return parsedChat{}, errors.New("invalid max_tokens")
		}
		if !hasCompletionCap {
			outputCap = v
		}
	}
	choices := 1
	if raw, ok := body["n"]; ok && !isJSONNull(raw) {
		var v int
		if json.Unmarshal(raw, &v) != nil || v <= 0 || v > 128 {
			return parsedChat{}, errors.New("invalid n")
		}
		choices = v
	}
	estInput := estimateInputTokens(messages, body["tools"])
	reserved := estInput + outputCap*choices
	if reserved < 1 {
		reserved = 1
	}
	return parsedChat{
		body:           body,
		alias:          alias,
		stream:         stream,
		includeUsage:   stream && includeUsage,
		estimatedInput: estInput,
		reservedTokens: reserved,
	}, nil
}

func isJSONNull(raw json.RawMessage) bool {
	trimmed := bytes.TrimSpace(raw)
	return len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null"))
}

func headerID(r *http.Request, name string) string {
	val := strings.TrimSpace(r.Header.Get(name))
	if len(val) > 96 {
		return ""
	}
	return val
}

type upstreamFailure struct {
	status      int
	code        string
	retry       bool
	unhealthy   bool
	retryReason string
}

func (g *gateway) admitAndForward(
	w http.ResponseWriter,
	r *http.Request,
	requestID string,
	chat parsedChat,
	p publication,
	targets []instance,
	a access,
) {
	startedAt := time.Now()
	reqMeta := requestStart{
		RequestID:      requestID,
		TenantID:       a.Tenant,
		Alias:          p.Alias,
		ModelID:        p.ModelID,
		Provider:       p.Provider,
		UpstreamModel:  p.Model,
		Revision:       p.Revision,
		GatewayID:      g.id(),
		Stream:         chat.stream,
		RunID:          headerID(r, "X-Cogent-Run-ID"),
		SessionID:      headerID(r, "X-Cogent-Session-ID"),
		WorkspaceID:    headerID(r, "X-Cogent-Workspace-ID"),
		EstimatedInput: chat.estimatedInput,
		ReservedTokens: chat.reservedTokens,
	}

	if g.admitter != nil {
		admitCtx, admitCancel := context.WithTimeout(r.Context(), 3*time.Second)
		decision, err := g.admitter.admit(admitCtx, admissionRequest{
			Tenant:         a.Tenant,
			RequestID:      requestID,
			Limits:         a.Limits,
			ReservedTokens: chat.reservedTokens,
		})
		admitCancel()
		if err != nil {
			slog.Warn("maas redis admission failed", "request_id", requestID, "tenant", a.Tenant, "error", err)
			g.metrics.recordAdmission(a.Tenant, "error", "admission_unavailable")
			g.metrics.recordRequest(p.Alias, chat.stream, "rejected", 503, time.Since(startedAt).Seconds())
			if g.ledger != nil {
				recCtx, recCancel := context.WithTimeout(context.Background(), 2*time.Second)
				meta := reqMeta
				meta.ReservedTokens = 0
				_ = g.ledger.finishRequest(recCtx, requestFinish{
					requestStart: meta,
					Status:       "rejected",
					HTTPStatus:   503,
					ErrorCode:    "admission_unavailable",
					Rejected:     true,
				})
				recCancel()
			}
			fail(w, 503, "admission_unavailable")
			return
		}
		if !decision.Allowed {
			retrySeconds := (decision.RetryAfterMs + 999) / 1000
			if retrySeconds < 1 {
				retrySeconds = 1
			}
			w.Header().Set("Retry-After", strconv.FormatInt(retrySeconds, 10))
			w.Header().Set("X-Maas-Limit-Reason", decision.Reason)
			g.metrics.recordAdmission(a.Tenant, "rejected", decision.Reason)
			g.metrics.recordRequest(p.Alias, chat.stream, "rejected", 429, time.Since(startedAt).Seconds())
			if g.ledger != nil {
				recCtx, recCancel := context.WithTimeout(context.Background(), 2*time.Second)
				meta := reqMeta
				meta.ReservedTokens = 0
				if err := g.ledger.finishRequest(recCtx, requestFinish{
					requestStart: meta,
					Status:       "rejected",
					HTTPStatus:   429,
					ErrorCode:    decision.Reason,
					Rejected:     true,
				}); err != nil {
					slog.Warn("maas ledger rejected write failed", "request_id", requestID, "error", err)
				}
				recCancel()
			}
			fail(w, 429, decision.Reason)
			return
		}
		g.metrics.recordAdmission(a.Tenant, "allowed", "ok")
	}

	leaseCtx, stopLease := context.WithCancel(context.Background())
	if g.admitter != nil {
		ttl := g.admitter.leaseTTL()
		interval := ttl / 3
		if interval < 200*time.Millisecond {
			interval = 200 * time.Millisecond
		}
		go func() {
			ticker := time.NewTicker(interval)
			defer ticker.Stop()
			for {
				select {
				case <-leaseCtx.Done():
					return
				case <-ticker.C:
					renewCtx, renewCancel := context.WithTimeout(leaseCtx, 2*time.Second)
					if err := g.admitter.renew(renewCtx, a.Tenant, requestID); err != nil && leaseCtx.Err() == nil {
						slog.Warn("maas lease renew failed", "request_id", requestID, "tenant", a.Tenant, "error", err)
					}
					renewCancel()
				}
			}
		}()
	}

	startedLedger := false
	if g.ledger != nil {
		startCtx, startCancel := context.WithTimeout(context.Background(), 3*time.Second)
		if err := g.ledger.startRequest(startCtx, reqMeta); err != nil {
			slog.Warn("maas ledger start failed", "request_id", requestID, "error", err)
		} else {
			startedLedger = true
		}
		startCancel()
	}

	var finalizeOnce sync.Once
	finalize := func(status string, httpStatus int, errorCode string, usage *tokenUsage) {
		finalizeOnce.Do(func() {
			stopLease()
			g.metrics.recordRequest(p.Alias, chat.stream, status, httpStatus, time.Since(startedAt).Seconds())
			g.metrics.recordUsage(a.Tenant, p.Alias, usage, false)
			doneCtx, doneCancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer doneCancel()
			if g.admitter != nil {
				if err := g.admitter.settle(doneCtx, a.Tenant, requestID, usage); err != nil {
					slog.Warn("maas admission settle failed", "request_id", requestID, "tenant", a.Tenant, "error", err)
				}
			}
			if g.ledger != nil {
				if err := g.ledger.finishRequest(doneCtx, requestFinish{
					requestStart: reqMeta,
					Status:       status,
					HTTPStatus:   httpStatus,
					ErrorCode:    errorCode,
					Usage:        usage,
				}); err != nil {
					slog.Warn("maas ledger finalize failed", "request_id", requestID, "error", err)
				}
			}
		})
	}
	defer finalize("cancelled", 499, "client_cancelled", nil)

	g.forward(w, r, startedAt, reqMeta, chat, p, targets, startedLedger, finalize)
}

func (g *gateway) recordAttempt(enabled bool, att attemptRecord) {
	if !enabled || g.ledger == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if err := g.ledger.recordAttempt(ctx, att); err != nil {
		slog.Warn("maas ledger attempt write failed", "request_id", att.RequestID, "attempt", att.Attempt, "error", err)
	}
}

func (g *gateway) selectCandidate(alias string, targets []instance, excluded map[string]bool) (*instanceLease, instance, int, string, string, string, bool) {
	if g.balancer != nil {
		lease, ok := g.balancer.acquire(alias, targets, excluded)
		if !ok {
			return nil, instance{}, 0, "", "", "", false
		}
		return lease, lease.target, lease.index, lease.endpoint, lease.instanceID, lease.host, true
	}
	for i, target := range targets {
		ep, id, host := instanceEndpointInfo(target.BaseURL)
		if ep == "" || excluded[ep] {
			continue
		}
		return nil, target, i + 1, ep, id, host, true
	}
	return nil, instance{}, 0, "", "", "", false
}

func (g *gateway) forward(
	w http.ResponseWriter,
	r *http.Request,
	startedAt time.Time,
	meta requestStart,
	chat parsedChat,
	p publication,
	targets []instance,
	recordAttempts bool,
	finalize func(status string, httpStatus int, errorCode string, usage *tokenUsage),
) {
	upstreamBody := make(object, len(chat.body)+1)
	for k, v := range chat.body {
		upstreamBody[k] = v
	}
	upstreamBody["model"], _ = json.Marshal(p.Model)
	if chat.stream {
		opts := make(object)
		if raw, ok := upstreamBody["stream_options"]; ok && !isJSONNull(raw) {
			_ = json.Unmarshal(raw, &opts)
		}
		opts["include_usage"] = json.RawMessage("true")
		upstreamBody["stream_options"], _ = json.Marshal(opts)
	}
	data, _ := json.Marshal(upstreamBody)

	policy := g.lbPolicy()
	excluded := make(map[string]bool, 2)
	var last *upstreamFailure
	var pendingRetryReason string

	for attempt := 1; attempt <= 2; attempt++ {
		if r.Context().Err() != nil {
			finalize("cancelled", 499, "client_cancelled", nil)
			return
		}
		lease, target, instanceIndex, endpoint, instanceID, host, ok := g.selectCandidate(p.Alias, targets, excluded)
		if !ok {
			break
		}
		excluded[endpoint] = true
		if attempt > 1 && pendingRetryReason != "" {
			g.metrics.recordRetry(p.Alias, pendingRetryReason)
		}

		isProbe := lease != nil && lease.isProbe
		w.Header().Set("X-Maas-Instance-ID", instanceID)
		w.Header().Set("X-Maas-Instance", strconv.Itoa(instanceIndex))
		w.Header().Set("X-Maas-Attempt", strconv.Itoa(attempt))
		w.Header().Set("X-Maas-Revision", strconv.FormatInt(p.Revision, 10))
		w.Header().Set("X-Maas-LB-Policy", policy)
		slog.Info("maas upstream attempt",
			"request_id", meta.RequestID, "run_id", meta.RunID, "session_id", meta.SessionID,
			"tenant", meta.TenantID, "alias", p.Alias, "revision", p.Revision,
			"gateway_id", meta.GatewayID, "lb_policy", policy, "probe", isProbe,
			"instance", instanceIndex, "instance_id", instanceID,
			"upstream_host", host, "attempt", attempt)

		att := attemptRecord{
			RequestID:     meta.RequestID,
			Attempt:       attempt,
			InstanceIndex: instanceIndex,
			InstanceID:    instanceID,
			UpstreamHost:  host,
			Status:        "in_flight",
		}
		g.recordAttempt(recordAttempts, att)

		done, retryFailure := func() (bool, *upstreamFailure) {
			defer lease.release(outcomeNeutral)
			completed := false
			outcome, failure := g.forwardOnce(
				w, r, data, p.Alias, target, chat, meta,
				func() {
					g.metrics.recordFirstContentDelta(p.Alias, instanceID, host, time.Since(startedAt).Seconds())
				},
				func(usage *tokenUsage) {
					completed = true
					att.Status = "completed"
					att.HTTPStatus = 200
					att.ErrorCode = ""
					g.recordAttempt(recordAttempts, att)
					finalize("completed", 200, "", usage)
				},
			)
			if failure == nil {
				if outcome.aborted {
					if r.Context().Err() != nil {
						lease.release(outcomeNeutral)
						g.metrics.recordUpstreamAttempt(p.Alias, instanceID, host, policy, "cancelled")
						g.metrics.recordStreamAbort(p.Alias, instanceID, host, "client_cancelled")
						att.Status = "cancelled"
						att.HTTPStatus = 499
						att.ErrorCode = "client_cancelled"
						g.recordAttempt(recordAttempts, att)
						finalize("cancelled", 499, "client_cancelled", nil)
					} else {
						lease.release(outcomeFailure)
						g.metrics.recordUpstreamAttempt(p.Alias, instanceID, host, policy, "failed")
						g.metrics.recordStreamAbort(p.Alias, instanceID, host, "incomplete_upstream_stream")
						att.Status = "failed"
						att.HTTPStatus = 200
						att.ErrorCode = "incomplete_upstream_stream"
						g.recordAttempt(recordAttempts, att)
						finalize("failed", 200, "incomplete_upstream_stream", nil)
					}
					panic(http.ErrAbortHandler)
				}
				if outcome.clientClosed && !completed {
					lease.release(outcomeNeutral)
					g.metrics.recordUpstreamAttempt(p.Alias, instanceID, host, policy, "cancelled")
					g.metrics.recordStreamAbort(p.Alias, instanceID, host, "client_cancelled")
					att.Status = "cancelled"
					att.HTTPStatus = 499
					att.ErrorCode = "client_cancelled"
					g.recordAttempt(recordAttempts, att)
					finalize("cancelled", 499, "client_cancelled", nil)
					return true, nil
				}
				lease.release(outcomeSuccess)
				g.metrics.recordUpstreamAttempt(p.Alias, instanceID, host, policy, "completed")
				return true, nil
			}
			if r.Context().Err() != nil {
				lease.release(outcomeNeutral)
				g.metrics.recordUpstreamAttempt(p.Alias, instanceID, host, policy, "cancelled")
				att.Status = "cancelled"
				att.HTTPStatus = 499
				att.ErrorCode = "client_cancelled"
				g.recordAttempt(recordAttempts, att)
				finalize("cancelled", 499, "client_cancelled", nil)
				return true, nil
			}
			if failure.unhealthy {
				lease.release(outcomeFailure)
			} else {
				lease.release(outcomeNeutral)
			}
			g.metrics.recordUpstreamAttempt(p.Alias, instanceID, host, policy, "failed")
			att.Status = "failed"
			att.HTTPStatus = failure.status
			att.ErrorCode = failure.code
			g.recordAttempt(recordAttempts, att)
			return false, failure
		}()
		if done {
			return
		}
		last = retryFailure
		if !retryFailure.retry || attempt == 2 {
			break
		}
		pendingRetryReason = retryFailure.retryReason
		if pendingRetryReason == "" {
			pendingRetryReason = retryFailure.code
		}
	}
	if last == nil {
		finalize("failed", 503, "route_unavailable", nil)
		fail(w, 503, "route_unavailable")
		return
	}
	finalize("failed", last.status, last.code, nil)
	fail(w, last.status, last.code)
}

func (g *gateway) forwardOnce(
	w http.ResponseWriter,
	r *http.Request,
	data []byte,
	alias string,
	target instance,
	chat parsedChat,
	meta requestStart,
	onFirstContent func(),
	onComplete func(*tokenUsage),
) (streamOutcome, *upstreamFailure) {
	endpoint := strings.TrimRight(target.BaseURL, "/") + "/chat/completions"
	req, err := http.NewRequestWithContext(r.Context(), http.MethodPost, endpoint, bytes.NewReader(data))
	if err != nil {
		return streamOutcome{}, &upstreamFailure{status: 503, code: "invalid_route"}
	}
	if meta.RunID != "" {
		req.Header.Set("X-Cogent-Run-ID", meta.RunID)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Request-ID", meta.RequestID)
	if chat.stream {
		req.Header.Set("Accept", "text/event-stream")
	}
	if name := target.CredentialFile; name != "" {
		if g.credentialDir == "" || !filepath.IsLocal(name) || filepath.Base(name) != name || name == "." {
			return streamOutcome{}, &upstreamFailure{status: 503, code: "upstream_credential_unavailable"}
		}
		value, err := os.ReadFile(filepath.Join(g.credentialDir, name))
		token := strings.TrimSpace(string(value))
		if err != nil || token == "" || strings.ContainsAny(token, "\r\n") {
			return streamOutcome{}, &upstreamFailure{status: 503, code: "upstream_credential_unavailable"}
		}
		req.Header.Set("Authorization", "Bearer "+token)
	}
	resp, err := g.client.Do(req)
	if err != nil {
		eligible := retryableConnection(err)
		return streamOutcome{}, &upstreamFailure{
			status:      502,
			code:        "upstream_unavailable",
			retry:       eligible,
			unhealthy:   true,
			retryReason: "upstream_unavailable",
		}
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		status := resp.StatusCode
		if status < 400 || status == 401 || status == 403 {
			status = 502
		}
		unhealthy := resp.StatusCode >= 500 || resp.StatusCode < 400
		retryReason := ""
		if resp.StatusCode == 503 {
			retryReason = "upstream_503"
		}
		return streamOutcome{}, &upstreamFailure{
			status:      status,
			code:        "upstream_error",
			retry:       resp.StatusCode == 503,
			unhealthy:   unhealthy,
			retryReason: retryReason,
		}
	}
	if chat.stream {
		media, _, _ := mime.ParseMediaType(resp.Header.Get("Content-Type"))
		if media != "text/event-stream" {
			return streamOutcome{}, &upstreamFailure{status: 502, code: "invalid_upstream_stream", unhealthy: true}
		}
		return relayStreamWithHooks(w, resp.Body, alias, chat.includeUsage, onFirstContent, onComplete)
	}
	reply, err := io.ReadAll(io.LimitReader(resp.Body, maxResponse+1))
	if err != nil {
		return streamOutcome{}, &upstreamFailure{
			status:      502,
			code:        "upstream_unavailable",
			retry:       retryableConnection(err),
			unhealthy:   true,
			retryReason: "upstream_unavailable",
		}
	}
	if len(reply) > maxResponse {
		return streamOutcome{}, &upstreamFailure{status: 502, code: "invalid_upstream_response", unhealthy: true}
	}
	reply, usage, err := publicModelWithUsage(reply, alias)
	if err != nil {
		return streamOutcome{}, &upstreamFailure{status: 502, code: "invalid_upstream_response", unhealthy: true}
	}
	onComplete(usage)
	w.Header().Set("Content-Type", "application/json")
	w.Write(reply)
	return streamOutcome{usage: usage, started: true}, nil
}

func retryableConnection(err error) bool {
	var op *net.OpError
	return errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) ||
		errors.Is(err, context.DeadlineExceeded) || errors.As(err, &op)
}

func publicModel(data []byte, alias string) ([]byte, error) {
	out, _, err := publicModelWithUsage(data, alias)
	return out, err
}

func publicModelWithUsage(data []byte, alias string) ([]byte, *tokenUsage, error) {
	var message object
	if err := json.Unmarshal(data, &message); err != nil || message == nil {
		return nil, nil, errors.New("invalid upstream object")
	}
	var usage *tokenUsage
	if rawUsage, ok := message["usage"]; ok {
		if parsed, valid := parseUsage(rawUsage); valid {
			usage = parsed
		}
	}
	message["model"], _ = json.Marshal(alias)
	encoded, err := json.Marshal(message)
	return encoded, usage, err
}
